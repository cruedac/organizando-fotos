import os
import subprocess
import tempfile
import time
import unittest
from datetime import datetime, timedelta
from logging.handlers import RotatingFileHandler
from pathlib import Path
from unittest.mock import patch

from sqlalchemy import create_engine, inspect, text

from app import create_app, db
from app.models.database import PhotoScan, PhotoScanSummary
from app.models.multimedia import (
    MultimediaDuplicateReview,
    MultimediaDiscoveryJob,
    MultimediaDiscoveredFile,
    MultimediaFile,
    MultimediaFolder,
    MultimediaIndexJob,
    MultimediaOperationLock,
    MultimediaRoot,
)
from app.services.multimedia_automatic_sha import automatic_sha_job, recover_automatic_sha
from app.services.multimedia_folder_discovery import (
    _normalize_configured_path,
    _persist_discovered_file_batch,
    _stat_discovered_file,
    _upsert_child_folder,
    create_discovery_job,
    get_discovery_job,
    register_discovery_root,
    resume_discovery_job,
    run_discovery_job,
    _scan_folder,
    start_discovery_process,
    stop_discovery_job,
)
from app.services.multimedia_discovery_sources import (
    get_discovery_source,
    get_discovery_source_by_id,
)
from app.services.multimedia_exclusions import is_excluded_directory, is_excluded_file
from app.services.multimedia_inventory_reset import clear_multimedia_inventory
from app.services.multimedia_indexer import run_index_job
from app.services.multimedia_folder_worker import _create_worker_app
from app.services.multimedia_worker_activity import (
    get_worker_events,
    record_worker_event,
    worker_activity_directory,
)
from config import Config
from migrations.add_multimedia_folders import downgrade, upgrade
from migrations.add_multimedia_discovery_controls import (
    downgrade as downgrade_discovery_controls,
    upgrade as upgrade_discovery_controls,
)
from app.services.multimedia_worker_process import (
    WORKER_OWNER_TOKEN,
    _process_registry,
    _process_registry_lock,
)


class MultimediaFolderDiscoveryTestCase(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.temp_path = Path(self.temp_dir.name)
        self.root_one = self.temp_path / 'media-one'
        self.root_two = self.temp_path / 'media-two'
        self.root_one.mkdir()
        self.root_two.mkdir()
        self.nested = self.root_one / 'nested'
        self.nested.mkdir()
        (self.root_one / 'root.jpg').write_bytes(b'root image')
        (self.root_one / 'notes.txt').write_bytes(b'not multimedia')
        (self.nested / 'nested.mp4').write_bytes(b'video')

        class TestConfig(Config):
            pass

        TestConfig.SQLALCHEMY_DATABASE_URI = 'sqlite:///' + str(
            self.temp_path / 'discovery.db'
        ).replace('\\', '/')
        TestConfig.TESTING = True
        TestConfig.MULTIMEDIA_WORKER_LOG_DIR = self.temp_path / 'worker-logs'
        TestConfig.MULTIMEDIA_ALLOWED_ROOTS = [
            str(self.root_one),
            str(self.root_two),
        ]
        self.test_log_handler = RotatingFileHandler(
            str(self.temp_path / 'app.log'),
            maxBytes=2 * 1024 * 1024,
            backupCount=1,
            encoding='utf-8',
        )
        with patch(
            'logging.handlers.RotatingFileHandler',
            return_value=self.test_log_handler,
        ):
            self.app = create_app(TestConfig)
        self.client = self.app.test_client()

    def tearDown(self):
        with self.app.app_context():
            db.session.remove()
            db.drop_all()
            db.engine.dispose()
        if self.test_log_handler in self.app.logger.handlers:
            self.app.logger.removeHandler(self.test_log_handler)
        self.test_log_handler.close()
        self.temp_dir.cleanup()

    def register_root(self, configured_id=0, location_type=None):
        with self.app.app_context():
            return register_discovery_root(
                str((self.root_one, self.root_two)[configured_id]),
                location_type=location_type,
            ).id

    def start_and_run(self, root_id):
        with self.app.app_context():
            job_id = create_discovery_job(root_id).id
        run_discovery_job(self.app, job_id)
        with self.app.app_context():
            return MultimediaDiscoveryJob.query.get(job_id)

    def request_sha_after_discovery(self, *, operation='update', automatic=True):
        root_id = self.register_root()
        payload = {'root_id': root_id, 'path': str(self.nested), 'operation': operation}
        if automatic:
            payload['sha_mode'] = 'automatic'
        with patch('app.routes.photos.start_discovery_process'):
            response = self.client.post('/photos/api/inventory/discovery/jobs', json=payload)
        self.assertEqual(response.status_code, 202)
        return response.get_json()['job']

    def test_manual_sha_is_default_and_not_dispatched(self):
        discovery = self.request_sha_after_discovery(automatic=False)
        self.assertEqual(discovery['sha_mode'], 'manual')
        run_discovery_job(self.app, discovery['id'])
        with self.app.app_context():
            recover_automatic_sha(self.app)
            self.assertEqual(MultimediaIndexJob.query.count(), 0)

    def test_stopped_automatic_discovery_retains_mode_and_waits_for_resume(self):
        discovery = self.request_sha_after_discovery()
        job_id = discovery['id']
        with self.app.app_context():
            stop_discovery_job(job_id, grace_seconds=0)
            recover_automatic_sha(self.app)
            self.assertIsNone(automatic_sha_job(job_id))
            self.assertEqual(Path(resume_discovery_job(job_id).automatic_sha_path), self.nested)
        run_discovery_job(self.app, job_id)
        with self.app.app_context(), patch('app.services.multimedia_automatic_sha.start_index_process') as start:
            recover_automatic_sha(self.app)
            start.assert_called_once_with(self.app, automatic_sha_job(job_id).id)

    def test_failed_automatic_discovery_does_not_dispatch(self):
        discovery = self.request_sha_after_discovery()
        with patch('app.services.multimedia_folder_discovery.os.scandir', side_effect=PermissionError('unavailable')):
            run_discovery_job(self.app, discovery['id'])
        with self.app.app_context():
            self.assertEqual(db.session.get(MultimediaDiscoveryJob, discovery['id']).status, 'completed_with_errors')
            recover_automatic_sha(self.app)
            self.assertIsNone(automatic_sha_job(discovery['id']))

    def test_startup_recovers_automatic_verification_without_duplicate_sha_jobs(self):
        discovery = self.request_sha_after_discovery(operation='verify')
        job_id = discovery['id']
        run_discovery_job(self.app, job_id)
        with self.app.app_context():
            self.assertIsNone(automatic_sha_job(job_id))
        startup_config = type('RestartConfig', (), dict(self.app.config))
        with patch('app.services.multimedia_automatic_sha.start_index_process') as start:
            restarted = create_app(startup_config)
            try:
                with restarted.app_context():
                    sha = automatic_sha_job(job_id)
                    start.assert_called_once_with(restarted, sha.id)
                    self.assertTrue(sha.force_rehash)
                    self.assertEqual(Path(sha.root_path), self.nested)
                    self.assertEqual(sha.discovery_generation, discovery['generation'])
                    recover_automatic_sha(restarted)
                    self.assertEqual(MultimediaIndexJob.query.count(), 1)
            finally:
                with restarted.app_context():
                    db.engine.dispose()

    def test_restart_recovers_an_already_created_sha_before_worker_start(self):
        discovery = self.request_sha_after_discovery()
        job_id = discovery['id']
        run_discovery_job(self.app, job_id)
        with self.app.app_context(), patch('app.services.multimedia_automatic_sha.start_index_process'):
            recover_automatic_sha(self.app)
            sha = automatic_sha_job(job_id)
            sha_id = sha.id
            sha.lease_expires_at = datetime.utcnow() - timedelta(seconds=1)
            db.session.commit()
        startup_config = type('RestartConfig', (), dict(self.app.config))
        with patch('app.services.multimedia_automatic_sha.start_index_process') as start:
            restarted = create_app(startup_config)
            try:
                start.assert_called_once_with(restarted, sha_id)
                with restarted.app_context():
                    self.assertEqual(MultimediaIndexJob.query.count(), 1)
                    self.assertEqual(automatic_sha_job(job_id).status, 'pending')
            finally:
                with restarted.app_context():
                    db.engine.dispose()

    def test_automatic_sha_waits_for_existing_inventory_lock(self):
        first = self.request_sha_after_discovery()
        second_root_id = self.register_root(1)
        with self.app.app_context():
            path = _normalize_configured_path(str(self.root_two))
            second_id = create_discovery_job(second_root_id, automatic_sha_path=path).id
        run_discovery_job(self.app, first['id'])
        run_discovery_job(self.app, second_id)
        with patch('app.services.multimedia_automatic_sha.start_index_process'):
            with self.app.app_context():
                recover_automatic_sha(self.app)
                first_sha_id = automatic_sha_job(first['id']).id
                self.assertIsNone(automatic_sha_job(second_id))
                self.assertIsNone(db.session.get(MultimediaDiscoveryJob, second_id).automatic_sha_error)
            run_index_job(self.app, first_sha_id)
            with self.app.app_context():
                recover_automatic_sha(self.app)
                self.assertIsNotNone(automatic_sha_job(second_id))
                self.assertEqual(MultimediaIndexJob.query.count(), 2)

    def test_automatic_sha_launch_failure_preserves_discovery_and_existing_job(self):
        discovery = self.request_sha_after_discovery()
        job_id = discovery['id']
        run_discovery_job(self.app, job_id)
        with self.app.app_context():
            with patch('app.services.multimedia_index_worker.subprocess.Popen',
                       side_effect=OSError('worker start failed')):
                recover_automatic_sha(self.app)
            root = db.session.get(MultimediaRoot, discovery['root_id'])
            job = db.session.get(MultimediaDiscoveryJob, job_id)
            self.assertEqual(root.active_generation, job.generation)
            self.assertEqual(job.status, 'completed')
            self.assertIsNone(job.automatic_sha_error)
            sha = automatic_sha_job(job_id)
            self.assertIn('worker start failed', sha.error_message)
            self.assertEqual(sha.status, 'failed')
            self.assertIsNone(sha.active_lock)
            self.assertEqual(MultimediaOperationLock.query.count(), 0)
            recover_automatic_sha(self.app)
            self.assertEqual(MultimediaIndexJob.query.count(), 1)

    def test_discovery_worker_dispatches_automatic_sha_without_browser(self):
        root_id = self.register_root()
        with self.app.app_context():
            path = _normalize_configured_path(str(self.nested))
            job_id = create_discovery_job(root_id, automatic_sha_path=path).id
            start_discovery_process(self.app, job_id)
        deadline = time.monotonic() + 30
        outcome = None
        while time.monotonic() < deadline:
            with self.app.app_context():
                sha = automatic_sha_job(job_id)
                if sha is not None and sha.status in ('completed', 'completed_with_errors', 'failed'):
                    outcome = (sha.status, sha.files_found, sha.force_rehash)
                    break
            time.sleep(0.05)
        self.assertEqual(outcome, ('completed', 1, False))

    def test_discovers_multiple_registered_roots_independently(self):
        first_id = self.register_root(0)
        second_id = self.register_root(1)

        first_job = self.start_and_run(first_id)
        second_job = self.start_and_run(second_id)

        self.assertEqual(first_job.status, 'completed')
        self.assertEqual(second_job.status, 'completed')
        with self.app.app_context():
            self.assertEqual(MultimediaRoot.query.count(), 2)
            self.assertEqual(MultimediaFolder.query.filter_by(root_id=first_id).count(), 2)
            self.assertEqual(MultimediaFolder.query.filter_by(root_id=second_id).count(), 1)

    def test_records_tree_and_direct_file_and_folder_counts(self):
        root_id = self.register_root()
        job = self.start_and_run(root_id)

        self.assertEqual(job.status, 'completed')
        with self.app.app_context():
            root_folder = MultimediaFolder.query.filter_by(
                root_id=root_id,
                relative_path='',
            ).one()
            child_folder = MultimediaFolder.query.filter_by(
                root_id=root_id,
                relative_path='nested',
            ).one()
            self.assertEqual(
                (
                    root_folder.direct_file_count,
                    root_folder.direct_media_file_count,
                    root_folder.direct_subfolder_count,
                ),
                (2, 1, 1),
            )
            self.assertEqual(
                (
                    child_folder.direct_file_count,
                    child_folder.direct_media_file_count,
                    child_folder.direct_subfolder_count,
                ),
                (1, 1, 0),
            )
            self.assertEqual(child_folder.parent_id, root_folder.id)

    def test_child_folder_writes_are_deferred_until_directory_enumeration_finishes(self):
        root_id = self.register_root()
        original_scandir = os.scandir
        scan_state = {'active': False, 'upserts': 0}

        class TrackedScandir:
            def __init__(self, path):
                self.scanner = original_scandir(path)

            def __enter__(self):
                entries = self.scanner.__enter__()
                scan_state['active'] = True
                return entries

            def __exit__(self, *args):
                try:
                    return self.scanner.__exit__(*args)
                finally:
                    scan_state['active'] = False

        def tracked_scandir(path):
            return TrackedScandir(path)

        def tracked_upsert(*args, **kwargs):
            self.assertFalse(
                scan_state['active'],
                'Folder persistence must not run while scandir is active.',
            )
            scan_state['upserts'] += 1
            return _upsert_child_folder(*args, **kwargs)

        with patch(
            'app.services.multimedia_folder_discovery.os.scandir',
            side_effect=tracked_scandir,
        ), patch(
            'app.services.multimedia_folder_discovery._upsert_child_folder',
            side_effect=tracked_upsert,
        ):
            job = self.start_and_run(root_id)

        self.assertEqual(job.status, 'completed')
        self.assertEqual(scan_state['upserts'], 1)

    def test_explorer_update_after_folder_and_file_changes(self):
        root_id = self.register_root()
        previous = self.start_and_run(root_id)
        self.nested.rename(self.root_one / 'renamed')
        (self.root_one / 'root.jpg').rename(self.root_one / 'new.jpg')
        (self.root_one / 'renamed' / 'added.jpg').write_bytes(b'new')
        with patch('app.routes.photos.start_discovery_process'):
            response = self.client.post('/photos/api/inventory/discovery/jobs', json={
                'root_id': root_id, 'path': str(self.root_one), 'operation': 'update', 'sha_mode': 'manual',
            })
        self.assertEqual(response.status_code, 202)
        data = response.get_json()
        run_discovery_job(self.app, data['job']['id'])
        job = self.client.get(data['progress_url']).get_json()['job']
        self.assertEqual(job['status'], 'completed')
        root = self.client.get('/photos/api/explorer/roots').get_json()['items'][0]
        self.assertNotEqual(root['generation'], previous.generation)
        self.assertEqual(root['generation'], job['generation'])
        children = self.client.get(f"/photos/api/explorer/folders/{root['folder_id']}/children")
        self.assertEqual([item['name'] for item in children.get_json()['items']], ['renamed'])
        with self.app.app_context():
            files = MultimediaDiscoveredFile.query.filter_by(
                root_id=root_id, discovery_generation=job['generation'],
            ).all()
            self.assertEqual({Path(f.path).name for f in files if f.media_type},
                             {'new.jpg', 'added.jpg', 'nested.mp4'})
            self.assertFalse(any('nested' in Path(f.path).parent.parts for f in files))

    def test_new_generation_keeps_active_snapshot_until_promotion(self):
        root_id = self.register_root()
        first_job = self.start_and_run(root_id)
        with self.app.app_context():
            active_ids = {
                folder.path: folder.id
                for folder in MultimediaFolder.query.filter_by(
                    root_id=root_id,
                    discovery_generation=first_job.generation,
                )
            }
            second_job = create_discovery_job(root_id)
            root = MultimediaRoot.query.get(root_id)
            self.assertEqual(root.active_generation, first_job.generation)
            self.assertEqual(root.candidate_generation, second_job.generation)
            self.assertEqual(
                get_discovery_source(root_id)['job'].generation,
                first_job.generation,
            )
            self.assertNotEqual(second_job.generation, first_job.generation)

        run_discovery_job(self.app, second_job.id)
        with self.app.app_context():
            second_job = MultimediaDiscoveryJob.query.get(second_job.id)

        self.assertEqual(second_job.status, 'completed')
        with self.app.app_context():
            refreshed_ids = {
                folder.path: folder.id
                for folder in MultimediaFolder.query.filter_by(
                    root_id=root_id,
                    discovery_generation=second_job.generation,
                )
            }
            self.assertEqual(
                MultimediaRoot.query.get(root_id).active_generation,
                second_job.generation,
            )
            self.assertEqual(set(refreshed_ids), set(active_ids))
            self.assertTrue(set(refreshed_ids.values()).isdisjoint(active_ids.values()))
            self.assertEqual(
                MultimediaFolder.query.filter_by(
                    root_id=root_id,
                    discovery_generation=first_job.generation,
                ).count(),
                len(active_ids),
            )

    def test_external_drive_disconnect_keeps_previous_active_generation(self):
        root_id = self.register_root()
        active_job = self.start_and_run(root_id)
        original_scandir = os.scandir

        def disconnected_scandir(path):
            if Path(path) == self.root_one:
                raise OSError('simulated external drive disconnect')
            return original_scandir(path)

        with patch(
            'app.services.multimedia_folder_discovery.os.scandir',
            side_effect=disconnected_scandir,
        ):
            candidate_job = self.start_and_run(root_id)

        self.assertEqual(candidate_job.status, 'completed_with_errors')
        with self.app.app_context():
            root = MultimediaRoot.query.get(root_id)
            self.assertEqual(root.active_generation, active_job.generation)
            self.assertEqual(root.candidate_generation, candidate_job.generation)
            self.assertEqual(
                get_discovery_source(root_id)['job'].generation,
                active_job.generation,
            )
            self.assertEqual(
                MultimediaDiscoveredFile.query.filter_by(
                    root_id=root_id,
                    discovery_generation=active_job.generation,
                ).count(),
                active_job.files_found,
            )

    def test_pruning_preserves_generations_referenced_by_resumable_jobs(self):
        root_id = self.register_root()
        first_job = self.start_and_run(root_id)
        with self.app.app_context():
            first_root_folder = MultimediaFolder.query.filter_by(
                root_id=root_id,
                discovery_generation=first_job.generation,
                parent_id=None,
            ).one()
            first_root_folder_id = first_root_folder.id
            db.session.add(MultimediaIndexJob(
                root_path=str(self.root_one),
                status='interrupted',
                scan_token='resumable-index-generation',
                discovery_root_id=root_id,
                discovery_generation=first_job.generation,
                discovery_folder_id=first_root_folder.id,
            ))
            db.session.commit()

        second_job = self.start_and_run(root_id)
        third_job = self.start_and_run(root_id)
        with self.app.app_context():
            candidate = create_discovery_job(root_id)
            self.assertEqual(candidate.generation, third_job.generation + 1)
            self.assertEqual(
                MultimediaFolder.query.filter_by(
                    root_id=root_id,
                    discovery_generation=first_job.generation,
                ).count(),
                2,
            )
            self.assertEqual(
                MultimediaDiscoveredFile.query.filter_by(
                    root_id=root_id,
                    discovery_generation=first_job.generation,
                ).count(),
                first_job.files_found,
            )
            self.assertEqual(
                MultimediaRoot.query.get(root_id).active_generation,
                third_job.generation,
            )
            self.assertEqual(
                get_discovery_source_by_id(
                    root_id,
                    first_job.generation,
                    first_root_folder_id,
                )['job'].generation,
                first_job.generation,
            )

    def test_pruning_removes_only_generations_outside_retention_window(self):
        root_id = self.register_root()
        first_job = self.start_and_run(root_id)
        second_job = self.start_and_run(root_id)
        third_job = self.start_and_run(root_id)

        with self.app.app_context():
            candidate = create_discovery_job(root_id)
            self.assertEqual(
                MultimediaFolder.query.filter_by(
                    root_id=root_id,
                    discovery_generation=first_job.generation,
                ).count(),
                0,
            )
            self.assertEqual(
                MultimediaDiscoveredFile.query.filter_by(
                    root_id=root_id,
                    discovery_generation=first_job.generation,
                ).count(),
                0,
            )
            for generation in (second_job.generation, third_job.generation):
                self.assertGreater(
                    MultimediaFolder.query.filter_by(
                        root_id=root_id,
                        discovery_generation=generation,
                    ).count(),
                    0,
                )
            self.assertEqual(
                MultimediaRoot.query.get(root_id).active_generation,
                third_job.generation,
            )
            self.assertEqual(
                candidate.generation,
                third_job.generation + 1,
            )

    def test_discovered_file_manifest_is_idempotent_when_resuming(self):
        root_id = self.register_root()
        active_job = self.start_and_run(root_id)
        with self.app.app_context():
            job = create_discovery_job(root_id)
            job_id = job.id

        persist_batch = (
            'app.services.multimedia_folder_discovery.'
            '_persist_discovered_file_batch'
        )
        original_persist = _persist_discovered_file_batch
        batch_calls = {'count': 0}

        def interrupt_after_first_batch(*args, **kwargs):
            batch_calls['count'] += 1
            if batch_calls['count'] == 2:
                raise RuntimeError('simulated discovery interruption')
            return original_persist(*args, **kwargs)

        with patch(
            'app.services.multimedia_folder_discovery.DISCOVERY_FILE_BATCH_SIZE',
            1,
        ), patch(persist_batch, side_effect=interrupt_after_first_batch):
            run_discovery_job(self.app, job_id)

        with self.app.app_context():
            interrupted = MultimediaDiscoveryJob.query.get(job_id)
            self.assertEqual(interrupted.status, 'failed')
            self.assertEqual(interrupted.file_manifest_version, 0)
            root = MultimediaRoot.query.get(root_id)
            self.assertEqual(root.active_generation, active_job.generation)
            self.assertEqual(root.candidate_generation, interrupted.generation)
            self.assertEqual(
                get_discovery_source(root_id)['job'].generation,
                active_job.generation,
            )
            self.assertEqual(
                MultimediaDiscoveredFile.query.filter_by(
                    root_id=root_id,
                    discovery_generation=interrupted.generation,
                ).count(),
                1,
            )
            generation = interrupted.generation
            resume_discovery_job(job_id)

        run_discovery_job(self.app, job_id)

        with self.app.app_context():
            completed = MultimediaDiscoveryJob.query.get(job_id)
            files = MultimediaDiscoveredFile.query.filter_by(
                root_id=root_id,
                discovery_generation=generation,
            ).all()
            self.assertEqual(completed.status, 'completed')
            self.assertEqual(completed.file_manifest_version, 1)
            root = MultimediaRoot.query.get(root_id)
            self.assertEqual(root.active_generation, generation)
            self.assertIsNone(root.candidate_generation)
            self.assertEqual(len(files), 3)
            self.assertEqual(
                len({file.path for file in files}),
                len(files),
            )
            self.assertIn('notes.txt', {file.filename for file in files})

    def test_incomplete_folder_attempt_preserves_prior_manifest_rows(self):
        root_id = self.register_root()
        with self.app.app_context():
            root = MultimediaRoot.query.get(root_id)
            job = create_discovery_job(root_id)
            job.status = 'running'
            folder = MultimediaFolder.query.filter_by(
                root_id=root_id,
                relative_path='',
            ).one()
            db.session.commit()
            _scan_folder(
                self.app,
                root,
                folder,
                job,
                job.scan_token,
                {'.jpg': 'image', '.mp4': 'video'},
            )
            generation = job.generation
            previous_paths = {
                file.path
                for file in MultimediaDiscoveredFile.query.filter_by(
                    root_id=root_id,
                    discovery_generation=generation,
                    folder_id=folder.id,
                ).all()
            }
            self.assertEqual(len(previous_paths), 2)
            folder.discovery_status = 'processing'
            db.session.commit()

            original_scandir = os.scandir

            class FailingScandir:
                def __init__(self, path):
                    self.scanner = original_scandir(path)
                    self.count = 0

                def __enter__(self):
                    self.entries = self.scanner.__enter__()
                    return self

                def __exit__(self, *args):
                    return self.scanner.__exit__(*args)

                def __iter__(self):
                    return self

                def __next__(self):
                    if self.count:
                        raise OSError('simulated enumeration interruption')
                    self.count += 1
                    return next(self.entries)

            def fail_during_root_enumeration(path):
                if Path(path) == self.root_one:
                    return FailingScandir(path)
                return original_scandir(path)

            with patch(
                'app.services.multimedia_folder_discovery.DISCOVERY_FILE_BATCH_SIZE',
                1,
            ), patch(
                'app.services.multimedia_folder_discovery.os.scandir',
                side_effect=fail_during_root_enumeration,
            ):
                _scan_folder(
                    self.app,
                    root,
                    folder,
                    job,
                    job.scan_token,
                    {'.jpg': 'image', '.mp4': 'video'},
                )

            current_paths = {
                file.path
                for file in MultimediaDiscoveredFile.query.filter_by(
                    root_id=root_id,
                    discovery_generation=generation,
                    folder_id=folder.id,
                ).all()
            }
            self.assertTrue(previous_paths.issubset(current_paths))
            self.assertEqual(job.file_manifest_version, 0)
            self.assertEqual(folder.discovery_status, 'unavailable')

    def test_inaccessible_folder_does_not_stop_sibling_discovery(self):
        blocked = self.root_one / 'nested'
        original_scandir = os.scandir

        def selective_scandir(path):
            if Path(path) == blocked:
                raise PermissionError('permission denied')
            return original_scandir(path)

        root_id = self.register_root()
        with patch(
            'app.services.multimedia_folder_discovery.os.scandir',
            side_effect=selective_scandir,
        ):
            job = self.start_and_run(root_id)

        self.assertEqual(job.status, 'completed_with_errors')
        with self.app.app_context():
            folder = MultimediaFolder.query.filter_by(
                root_id=root_id,
                relative_path='nested',
            ).one()
            root_folder = MultimediaFolder.query.filter_by(
                root_id=root_id,
                relative_path='',
            ).one()
            self.assertEqual(folder.discovery_status, 'unavailable')
            self.assertEqual(folder.error_count, 1)
            self.assertEqual(folder.last_error, 'permission denied')
            self.assertEqual(root_folder.discovery_status, 'completed')

    def test_unavailable_network_root_does_not_affect_local_root(self):
        unavailable = self.temp_path / 'disconnected-nas'
        configured_roots = [
            str(unavailable),
            str(self.root_two),
        ]
        with self.app.app_context():
            self.app.config['MULTIMEDIA_ALLOWED_ROOTS'] = configured_roots
            register_discovery_root(
                str(unavailable),
                label='NAS desconectado',
                location_type='network',
            )
            local_root = register_discovery_root(str(self.root_two))
            disconnected_root = MultimediaRoot.query.filter_by(
                label='NAS desconectado'
            ).one()
            disconnected_id = disconnected_root.id
            local_id = local_root.id

        unavailable_job = self.start_and_run(disconnected_id)
        local_job = self.start_and_run(local_id)

        self.assertEqual(unavailable_job.status, 'completed_with_errors')
        self.assertEqual(local_job.status, 'completed')
        with self.app.app_context():
            self.assertEqual(
                MultimediaRoot.query.get(disconnected_id).availability_status,
                'unavailable',
            )
            self.assertEqual(
                MultimediaRoot.query.get(local_id).availability_status,
                'available',
            )

    def test_interrupted_job_resumes_pending_folder(self):
        root_id = self.register_root()
        with self.app.app_context():
            job = create_discovery_job(root_id)
            job_id = job.id
            folder = MultimediaFolder.query.filter_by(
                root_id=root_id,
                relative_path='',
            ).one()
            folder.discovery_status = 'processing'
            job.status = 'interrupted'
            job.active_lock = None
            job.lease_expires_at = None
            db.session.query(MultimediaOperationLock).filter_by(
                scan_token=job.scan_token
            ).delete()
            db.session.commit()

            resumed = resume_discovery_job(job_id)
            self.assertEqual(resumed.status, 'pending')
        run_discovery_job(self.app, job_id)

        with self.app.app_context():
            self.assertEqual(
                MultimediaDiscoveryJob.query.get(job_id).status,
                'completed',
            )
            self.assertEqual(
                MultimediaFolder.query.filter_by(
                    root_id=root_id,
                    relative_path='',
                ).one().discovery_status,
                'completed',
            )

    def test_partial_run_preserves_old_folders_and_inventory_rows(self):
        root_id = self.register_root()
        self.start_and_run(root_id)
        with self.app.app_context():
            first_generation = MultimediaRoot.query.get(root_id).active_generation
            original_ids = {
                folder.path: folder.id
                for folder in MultimediaFolder.query.filter_by(
                    root_id=root_id,
                    discovery_generation=first_generation,
                )
            }
            original_counts = {
                folder.path: folder.direct_file_count
                for folder in MultimediaFolder.query.filter_by(
                    root_id=root_id,
                    discovery_generation=first_generation,
                )
            }
            db.session.add(MultimediaFile(
                path=str(self.root_one / 'root.jpg'),
                folder_path=str(self.root_one),
                filename='root.jpg',
                extension='.jpg',
                media_type='image',
                status='indexed',
            ))
            db.session.commit()
        blocked = self.root_one / 'nested'
        original_scandir = os.scandir

        def selective_scandir(path):
            if Path(path) == blocked:
                raise PermissionError('permission denied')
            return original_scandir(path)

        with patch(
            'app.services.multimedia_folder_discovery.os.scandir',
            side_effect=selective_scandir,
        ):
            job = self.start_and_run(root_id)

        self.assertEqual(job.status, 'completed_with_errors')
        with self.app.app_context():
            folders = MultimediaFolder.query.filter_by(
                root_id=root_id,
                discovery_generation=first_generation,
            ).all()
            self.assertEqual(len(folders), len(original_ids))
            self.assertEqual(
                {folder.path: folder.id for folder in folders},
                original_ids,
            )
            self.assertEqual(
                {folder.path: folder.direct_file_count for folder in folders},
                original_counts,
            )
            self.assertFalse(any(folder.discovery_status == 'missing' for folder in folders))
            self.assertEqual(
                MultimediaRoot.query.get(root_id).active_generation,
                first_generation,
            )
            self.assertEqual(
                get_discovery_source(root_id)['job'].generation,
                first_generation,
            )
            record = MultimediaFile.query.one()
            self.assertEqual(record.status, 'indexed')
            self.assertIsNone(record.sha256)

    def test_symlink_cycle_is_not_traversed(self):
        link_path = self.nested / 'cycle'
        try:
            os.symlink(self.root_one, link_path, target_is_directory=True)
        except (OSError, NotImplementedError) as exc:
            self.skipTest('No se pudo crear un enlace simbólico: {}'.format(exc))

        root_id = self.register_root()
        job = self.start_and_run(root_id)

        self.assertEqual(job.status, 'completed')
        with self.app.app_context():
            paths = [
                folder.path
                for folder in MultimediaFolder.query.filter_by(
                    root_id=root_id,
                    discovery_generation=job.generation,
                )
            ]
            self.assertFalse(any(path.endswith(os.sep + 'cycle') for path in paths))

    def test_normalizes_windows_drive_and_unc_roots_without_filesystem_access(self):
        self.assertEqual(
            _normalize_configured_path(r'Z:\Media\Photos\\'),
            r'z:\media\photos',
        )
        self.assertEqual(
            _normalize_configured_path(r'\\NAS01\Share\Photos\\'),
            r'\\nas01\share\photos',
        )

    def test_folder_browser_lists_and_validates_only_temporary_directories(self):
        response = self.client.get(
            '/photos/api/inventory/discovery/folder-browser/directories',
            query_string={'path': str(self.root_one)},
        )
        self.assertEqual(response.status_code, 200)
        body = response.get_json()
        self.assertEqual(body['path'].casefold(), str(self.root_one).casefold())
        self.assertEqual(
            [item['name'] for item in body['directories']],
            ['nested'],
        )

        invalid = self.client.get(
            '/photos/api/inventory/discovery/folder-browser/directories',
            query_string={'path': str(self.root_one / '..')},
        )
        self.assertEqual(invalid.status_code, 400)

        selected = self.client.post(
            '/photos/api/inventory/discovery/folder-browser/select',
            json={'path': str(self.root_one)},
        )
        self.assertEqual(selected.status_code, 200)
        self.assertIsNone(selected.get_json()['registered_root_id'])

        registered = self.client.post(
            '/photos/api/inventory/discovery/roots',
            json={
                'root_path': selected.get_json()['path'],
                'label': 'Fotos Familiares',
                'include_subfolders': True,
            },
        )
        self.assertEqual(registered.status_code, 201)
        root_id = registered.get_json()['id']

        selected_again = self.client.post(
            '/photos/api/inventory/discovery/folder-browser/select',
            json={'path': str(self.nested)},
        )
        self.assertEqual(selected_again.status_code, 200)
        self.assertEqual(
            selected_again.get_json()['registered_root_id'],
            root_id,
        )
        self.assertEqual(
            selected_again.get_json()['relative_path'].replace('\\', '/'),
            'nested',
        )

        duplicate = self.client.post(
            '/photos/api/inventory/discovery/roots',
            json={
                'root_path': str(self.root_one),
                'label': 'Álbum Familiar',
                'include_subfolders': True,
            },
        )
        self.assertEqual(duplicate.status_code, 201)
        self.assertEqual(duplicate.get_json()['id'], root_id)
        self.assertEqual(duplicate.get_json()['label'], 'Álbum Familiar')
        with self.app.app_context():
            self.assertEqual(MultimediaRoot.query.count(), 1)

    def test_nonrecursive_and_recursive_discovery_and_resume_setting(self):
        with self.app.app_context():
            root = register_discovery_root(
                str(self.root_one),
                include_subfolders=False,
            )
            root_id = root.id
        non_recursive_job = self.start_and_run(root_id)
        self.assertFalse(non_recursive_job.include_subfolders)
        with self.app.app_context():
            self.assertEqual(
                MultimediaFolder.query.filter_by(
                    root_id=root_id,
                    discovery_generation=non_recursive_job.generation,
                ).count(),
                1,
            )
            root_folder = MultimediaFolder.query.filter_by(
                root_id=root_id,
                discovery_generation=non_recursive_job.generation,
                relative_path='',
            ).one()
            self.assertEqual(root_folder.direct_subfolder_count, 1)
            register_discovery_root(
                str(self.root_one),
                include_subfolders=True,
            )

        recursive_job = self.start_and_run(root_id)
        self.assertTrue(recursive_job.include_subfolders)
        with self.app.app_context():
            self.assertEqual(
                MultimediaFolder.query.filter_by(
                    root_id=root_id,
                    discovery_generation=recursive_job.generation,
                ).count(),
                2,
            )
            previous_job = MultimediaDiscoveryJob.query.get(
                non_recursive_job.id
            )
            self.assertFalse(previous_job.include_subfolders)

    def test_system_directory_and_file_exclusions_are_case_insensitive(self):
        names = [
            '$RECYCLE.BIN',
            'RECYCLER',
            'System Volume Information',
            'Recovery',
            '$WinREAgent',
            'Config.Msi',
        ]
        for name in names:
            (self.root_one / name).mkdir()
        (self.root_one / '.personal-hidden').mkdir()
        excluded_files = [
            'pagefile.sys',
            'SWAPFILE.SYS',
            'Hiberfil.sys',
            'DumpStack.log',
            'dumpstack.LOG.tmp',
            'DUMPSTACK.LOG.dmp',
        ]
        for name in excluded_files:
            (self.root_one / name).write_bytes(b'protected system file')
        (self.root_one / 'personal.jpg').write_bytes(b'photo')
        (self.root_one / '.personal-hidden.txt').write_bytes(b'hidden personal file')

        root_id = self.register_root()
        original_stat = _stat_discovered_file

        def stat_except_notes(entry):
            if entry.name == 'notes.txt':
                raise OSError('simulated stat failure')
            return original_stat(entry)

        with patch(
            'app.services.multimedia_folder_discovery._stat_discovered_file',
            side_effect=stat_except_notes,
        ):
            job = self.start_and_run(root_id)

        self.assertEqual(job.status, 'completed_with_errors')
        self.assertEqual(job.file_manifest_version, 0)
        with self.app.app_context():
            folder = MultimediaFolder.query.filter_by(
                root_id=root_id,
                discovery_generation=job.generation,
                relative_path='',
            ).one()
            discovered = {
                item.name
                for item in MultimediaFolder.query.filter_by(
                    root_id=root_id,
                    discovery_generation=job.generation,
                )
            }
            self.assertEqual(folder.direct_file_count, 4)
            self.assertEqual(folder.direct_media_file_count, 2)
            self.assertEqual(folder.direct_subfolder_count, 2)
            self.assertIn('.personal-hidden', discovered)
            self.assertFalse(any(
                name.casefold() in {Path(path).name.casefold() for path in discovered}
                for name in names
            ))
            manifest = MultimediaDiscoveredFile.query.filter_by(
                root_id=root_id,
                discovery_generation=job.generation,
            ).all()
            by_name = {item.filename: item for item in manifest}
            self.assertEqual(
                set(by_name),
                {
                    'root.jpg',
                    'notes.txt',
                    'personal.jpg',
                    '.personal-hidden.txt',
                    'nested.mp4',
                },
            )
            root_stat = (self.root_one / 'root.jpg').stat()
            self.assertEqual(by_name['root.jpg'].size_bytes, root_stat.st_size)
            self.assertEqual(by_name['root.jpg'].mtime_ns, root_stat.st_mtime_ns)
            self.assertIsNone(by_name['notes.txt'].size_bytes)
            self.assertIsNone(by_name['notes.txt'].mtime_ns)
            self.assertIn(
                'simulated stat failure',
                by_name['notes.txt'].stat_error,
            )
            self.assertFalse(set(excluded_files) & set(by_name))
        self.assertTrue(is_excluded_directory('rEcYcLeR'))
        self.assertTrue(is_excluded_directory('sYsTeM vOlUmE iNfOrMaTiOn'))
        self.assertTrue(is_excluded_file('DumpStack.LOG.TMP'))
        self.assertFalse(is_excluded_directory('.hidden-personal'))

    def test_stop_confirms_worker_death_and_preserves_folder_checkpoint(self):
        root_id = self.register_root()
        with self.app.app_context():
            job = create_discovery_job(root_id)
            folder = MultimediaFolder.query.filter_by(
                root_id=root_id,
                relative_path='',
            ).one()
            folder.discovery_status = 'processing'
            folder.direct_file_count = 7
            job.status = 'running'
            job.worker_pid = 987654
            job.worker_process_started_at = 123456
            db.session.commit()
            job_id = job.id

        with self.app.app_context():
            with patch(
                'app.services.multimedia_folder_discovery.process_is_running',
                side_effect=[True, False],
            ), patch(
                'app.services.multimedia_folder_discovery.wait_for_process_exit',
                return_value=False,
            ), patch(
                'app.services.multimedia_folder_discovery.terminate_process',
                return_value=True,
            ) as terminate:
                stopped = stop_discovery_job(job_id, grace_seconds=0)
                stopped_status = stopped.status

        terminate.assert_called_once_with(987654, 123456, timeout=5)
        self.assertEqual(stopped_status, 'stopped')
        with self.app.app_context():
            folder = MultimediaFolder.query.filter_by(
                root_id=root_id,
                relative_path='',
            ).one()
            self.assertEqual(folder.discovery_status, 'pending')
            self.assertEqual(folder.direct_file_count, 7)
            self.assertEqual(MultimediaOperationLock.query.count(), 0)

    def test_stopped_job_resumes_with_stable_folder_ids_and_prior_errors(self):
        root_id = self.register_root()
        self.start_and_run(root_id)
        with self.app.app_context():
            root = MultimediaRoot.query.get(root_id)
            job = create_discovery_job(root_id)
            parent = MultimediaFolder.query.filter_by(
                root_id=root_id,
                discovery_generation=job.generation,
                relative_path='',
            ).one()
            _upsert_child_folder(
                root,
                parent,
                self.nested,
                job.generation,
                job,
            )
            db.session.flush()
            folder = MultimediaFolder.query.filter_by(
                root_id=root_id,
                discovery_generation=job.generation,
                relative_path='nested',
            ).one()
            folder.discovery_status = 'unavailable'
            folder.error_count = 1
            folder.last_error = 'previous error'
            job.status = 'stopped'
            job.active_lock = None
            db.session.query(MultimediaOperationLock).filter_by(
                scan_token=job.scan_token
            ).delete()
            db.session.commit()
            folder_id = folder.id
            job_id = job.id
            resumed = resume_discovery_job(job_id)
            self.assertEqual(resumed.folders_with_errors, 1)
            refreshed_folder = MultimediaFolder.query.get(folder_id)
            self.assertEqual(refreshed_folder.discovery_status, 'pending')
            self.assertEqual(refreshed_folder.last_error, 'previous error')

    def test_stale_lease_with_live_worker_is_reported_blocked_not_recovered(self):
        from datetime import datetime, timedelta

        root_id = self.register_root()
        with self.app.app_context():
            job = create_discovery_job(root_id)
            job.status = 'running'
            job.worker_pid = 987654
            job.worker_process_started_at = 123456
            job.worker_parent_pid = os.getpid()
            job.worker_parent_started_at = 777
            job.worker_owner_token = WORKER_OWNER_TOKEN
            job.lease_expires_at = datetime.utcnow() - timedelta(minutes=10)
            db.session.commit()
            job_id = job.id

            with patch(
                'app.services.multimedia_folder_discovery.process_is_running',
                return_value=True,
            ):
                serialized = get_discovery_job(job_id)

            self.assertEqual(serialized['status'], 'blocked')
            self.assertTrue(serialized['stoppable'])
            self.assertFalse(serialized['resumable'])
            self.assertEqual(
                MultimediaDiscoveryJob.query.get(job_id).status,
                'running',
            )

    def test_reset_clears_inventory_tables_but_preserves_legacy_tables(self):
        root_id = self.register_root()
        self.start_and_run(root_id)
        with self.app.app_context():
            record = MultimediaFile(
                path=str(self.root_one / 'kept.jpg'),
                folder_path=str(self.root_one),
                filename='kept.jpg',
                extension='.jpg',
                media_type='image',
                sha256='a' * 64,
                status='indexed',
            )
            db.session.add(record)
            db.session.flush()
            db.session.add(MultimediaDuplicateReview(
                file_id=record.id,
                sha256=record.sha256,
                decision='keep',
            ))
            db.session.add(PhotoScan(path='legacy-photo-scan'))
            db.session.add(PhotoScanSummary(
                path='legacy-summary',
                directory='legacy-summary',
            ))
            db.session.commit()

            legacy_scan_count = PhotoScan.query.count()
            legacy_summary_count = PhotoScanSummary.query.count()
            response = self.client.post(
                '/photos/api/inventory/reset',
                json={'confirmation': 'not the confirmation'},
            )
            self.assertEqual(response.status_code, 400)

            result = clear_multimedia_inventory()
            self.assertCountEqual(result['cleared_tables'], [
                'multimedia_metadata_checkpoint',
                'multimedia_metadata',
                'multimedia_metadata_job',
                'multimedia_duplicate_review',
                'multimedia_visual_job',
                'multimedia_index_job',
                'multimedia_discovery_job',
                'multimedia_operation_lock',
                'multimedia_discovered_file',
                'multimedia_folder',
                'multimedia_root',
                'multimedia_file',
            ])
            self.assertEqual(MultimediaDuplicateReview.query.count(), 0)
            self.assertEqual(MultimediaDiscoveredFile.query.count(), 0)
            self.assertEqual(MultimediaFile.query.count(), 0)
            self.assertEqual(MultimediaFolder.query.count(), 0)
            self.assertEqual(MultimediaRoot.query.count(), 0)
            self.assertEqual(MultimediaDiscoveryJob.query.count(), 0)
            self.assertEqual(PhotoScan.query.count(), legacy_scan_count)
            self.assertEqual(PhotoScanSummary.query.count(), legacy_summary_count)
            inspector = inspect(db.engine)
            self.assertTrue(inspector.has_table('multimedia_file'))
            self.assertTrue(inspector.has_table('photos_scan'))
            self.assertTrue(inspector.has_table('photos_scan_summary'))

    def test_reset_refuses_active_legacy_worker_without_recovering_its_job(self):
        root_id = self.register_root()
        with self.app.app_context():
            root = MultimediaRoot.query.get(root_id)
            job = MultimediaIndexJob(
                root_path=root.root_path,
                active_lock='inventory',
                status='running',
                scan_token='active-index-token',
            )
            db.session.add(job)
            db.session.flush()
            db.session.add(MultimediaOperationLock(
                root_path=root.root_path,
                job_type='inventory',
                job_id=job.id,
                scan_token=job.scan_token,
            ))
            db.session.commit()
            job_id = job.id

            with self.assertRaisesRegex(RuntimeError, 'operación multimedia activa'):
                clear_multimedia_inventory()

            self.assertEqual(
                MultimediaIndexJob.query.get(job_id).status,
                'running',
            )
            self.assertEqual(MultimediaOperationLock.query.count(), 1)

    def test_discovery_never_calls_indexing_visual_or_thumbnail_services(self):
        root_id = self.register_root()
        open_path = Path.open

        def guard_media_open(path, *args, **kwargs):
            if self.root_one in path.parents:
                raise AssertionError('discovery must not open original files')
            return open_path(path, *args, **kwargs)

        with patch(
            'app.services.multimedia_indexer.calculate_sha256',
            side_effect=AssertionError('discovery must not hash'),
        ) as calculate_hash, patch(
            'app.services.multimedia_metadata._extract_paths',
            side_effect=AssertionError('discovery must not read metadata'),
        ) as extract_metadata, patch(
            'app.services.media_metadata.read_image_metadata',
            side_effect=AssertionError('discovery must not read EXIF'),
        ) as read_metadata, patch(
            'app.services.visual_hashing.compute_visual_hashes',
            side_effect=AssertionError('discovery must not analyze images'),
        ) as visual_hash, patch(
            'app.services.duplicate_review.get_thumbnail_path',
            side_effect=AssertionError('discovery must not make thumbnails'),
        ) as thumbnail:
            with patch.object(Path, 'open', guard_media_open):
                job = self.start_and_run(root_id)

        self.assertEqual(job.status, 'completed')
        calculate_hash.assert_not_called()
        extract_metadata.assert_not_called()
        read_metadata.assert_not_called()
        visual_hash.assert_not_called()
        thumbnail.assert_not_called()

    def test_root_and_progress_endpoints_register_start_and_resume(self):
        response = self.client.get('/photos/api/inventory/discovery/roots')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.get_json()['roots']), 0)

        response = self.client.post(
            '/photos/api/inventory/discovery/roots',
            json={
                'root_path': str(self.root_one),
                'location_type': 'local',
                'include_subfolders': True,
            },
        )
        self.assertEqual(response.status_code, 201)
        root_id = response.get_json()['id']

        response = self.client.get('/photos/api/inventory/discovery/roots')
        self.assertEqual(len(response.get_json()['roots']), 1)

        with patch('app.routes.photos.start_discovery_process'):
            response = self.client.post(
                '/photos/api/inventory/discovery/jobs',
                json={'root_id': root_id},
            )
        self.assertEqual(response.status_code, 202)
        job_id = response.get_json()['job']['id']
        progress = self.client.get(
            '/photos/api/inventory/discovery/jobs/{}'.format(job_id)
        )
        self.assertEqual(progress.status_code, 200)
        self.assertEqual(progress.get_json()['job']['status'], 'pending')
        roots = self.client.get(
            '/photos/api/inventory/discovery/roots'
        ).get_json()['roots']
        self.assertEqual(roots[0]['jobs'][0]['files_found'], 0)

        with self.app.app_context():
            job = MultimediaDiscoveryJob.query.get(job_id)
            job.status = 'interrupted'
            job.active_lock = None
            job.lease_expires_at = None
            db.session.query(MultimediaOperationLock).filter_by(
                scan_token=job.scan_token
            ).delete()
            db.session.commit()
        with patch('app.routes.photos.start_discovery_process'):
            response = self.client.post(
                '/photos/api/inventory/discovery/jobs/{}/resume'.format(job_id)
            )
        self.assertEqual(response.status_code, 202)

    def test_root_endpoint_includes_files_found_for_latest_discovery(self):
        root_id = self.register_root()
        job = self.start_and_run(root_id)

        self.assertEqual(job.status, 'completed')
        response = self.client.get('/photos/api/inventory/discovery/roots')

        self.assertEqual(response.status_code, 200)
        root = response.get_json()['roots'][0]
        self.assertEqual(root['jobs'][0]['id'], job.id)
        self.assertEqual(root['jobs'][0]['files_found'], 3)

    def test_worker_subprocess_starts_and_completes_from_module_entrypoint(self):
        root_id = self.register_root()
        with self.app.app_context():
            job = create_discovery_job(root_id)
            job_id = job.id
            start_discovery_process(self.app, job_id)
        with _process_registry_lock:
            worker_pid = next(iter(_process_registry))

        deadline = time.monotonic() + 40
        terminal_statuses = (
            'completed',
            'completed_with_errors',
            'failed',
            'interrupted',
            'stopped',
        )
        status = None
        error_message = None
        while time.monotonic() < deadline:
            with self.app.app_context():
                db.session.expire_all()
                job = MultimediaDiscoveryJob.query.get(job_id)
                status = job.status
                error_message = job.error_message
            if status in terminal_statuses:
                break
            time.sleep(0.1)

        self.assertIn(
            status,
            ('completed', 'completed_with_errors'),
            'Worker finalizó como {}: {}'.format(status, error_message),
        )
        monitor_deadline = time.monotonic() + 5
        while time.monotonic() < monitor_deadline:
            with _process_registry_lock:
                if worker_pid not in _process_registry:
                    break
            time.sleep(0.05)
        with _process_registry_lock:
            self.assertNotIn(worker_pid, _process_registry)
        with self.app.app_context():
            folder = MultimediaFolder.query.filter_by(
                root_id=root_id,
                relative_path='',
            ).one()
            self.assertEqual(folder.discovery_status, 'completed')
            self.assertIn('folder_started', [
                event['event'] for event in get_worker_events('discovery', job_id)
            ])

    def test_activity_isolated_by_database_and_discovery_creation(self):
        worker = _create_worker_app(
            'sqlite:///' + (self.temp_path / 'other.sqlite').as_posix()
        )
        worker.config['MULTIMEDIA_WORKER_LOG_DIR'] = str(worker_activity_directory(self.app))
        with worker.app_context():
            record_worker_event('discovery', 1, 'other_database', 'folder_error')
            db.engine.dispose()
        with self.app.app_context():
            record_worker_event('discovery', 1, 'previous_job', 'folder_error')
            created_at = datetime.utcnow()
            record_worker_event('discovery', 1, 'current_job', 'preparing')
            self.assertEqual(
                [event['event'] for event in get_worker_events('discovery', 1)],
                ['previous_job', 'current_job'],
            )
            self.assertEqual(
                [event['event'] for event in get_worker_events('discovery', 1, since=created_at)],
                ['current_job'],
            )

    def test_unexpected_worker_failure_persists_traceback_and_process_context(self):
        root_id = self.register_root()
        # Use a valid SQLite database without application tables to reach the worker query.
        import sqlite3
        conn = sqlite3.connect(self.temp_path / 'worker-without-schema.db')
        conn.execute('CREATE TABLE placeholder (id INTEGER)')
        conn.close()
        missing_schema_uri = 'sqlite:///' + str(
            self.temp_path / 'worker-without-schema.db'
        ).replace('\\', '/')
        popen = subprocess.Popen

        def start_worker_without_schema(*args, **kwargs):
            kwargs['env']['MULTIMEDIA_DISCOVERY_DATABASE_URI'] = missing_schema_uri
            return popen(*args, **kwargs)

        with self.app.app_context():
            job = create_discovery_job(root_id)
            job_id = job.id
            with patch('app.services.multimedia_folder_discovery.subprocess.Popen',
                       side_effect=start_worker_without_schema):
                start_discovery_process(self.app, job_id)

        with _process_registry_lock:
            worker_pid = next(iter(_process_registry))
        deadline = time.monotonic() + 15
        error_message = None
        status = None
        while time.monotonic() < deadline:
            with self.app.app_context():
                db.session.expire_all()
                job = MultimediaDiscoveryJob.query.get(job_id)
                status = job.status
                error_message = job.error_message
            if status in ('interrupted', 'failed', 'stopped'):
                break
            time.sleep(0.1)

        self.assertEqual(status, 'interrupted')
        self.assertIn('Traceback (most recent call last)', error_message)
        self.assertIn('OperationalError', error_message)
        self.assertIn('Código de salida: 1', error_message)
        self.assertIn('Trabajo: {}'.format(job_id), error_message)
        self.assertIn('PID: {}'.format(worker_pid), error_message)
        self.assertIn('Última operación iniciada:', error_message)
        self.assertIn('Última carpeta procesada correctamente:', error_message)

        monitor_deadline = time.monotonic() + 5
        while time.monotonic() < monitor_deadline:
            with _process_registry_lock:
                if worker_pid not in _process_registry:
                    break
            time.sleep(0.05)
        with _process_registry_lock:
            self.assertNotIn(worker_pid, _process_registry)

    def test_migration_is_additive_and_downgrade_only_removes_new_tables(self):
        migration_path = self.temp_path / 'migration.db'
        engine = create_engine('sqlite:///' + str(migration_path).replace('\\', '/'))
        with engine.begin() as connection:
            connection.execute(text(
                'CREATE TABLE multimedia_file (id INTEGER PRIMARY KEY, path TEXT)'
            ))
            connection.execute(text(
                "INSERT INTO multimedia_file (path) VALUES ('keep-this-row')"
            ))
            connection.execute(text('CREATE TABLE photos_scan (id INTEGER PRIMARY KEY)'))
            connection.execute(text('CREATE TABLE photos_scan_summary (id INTEGER PRIMARY KEY)'))
            for table_name in (
                'dynamic_table',
                'file_type',
                'file_types',
                'movies',
                'movies_old',
                'table_field',
                'tipo_soporte',
                'tipologia',
            ):
                connection.execute(text(
                    'CREATE TABLE "{}" (id INTEGER PRIMARY KEY)'.format(table_name)
                ))
            connection.execute(text('INSERT INTO photos_scan DEFAULT VALUES'))
            connection.execute(text('INSERT INTO photos_scan_summary DEFAULT VALUES'))

        upgrade(engine)
        upgrade(engine)
        upgrade_discovery_controls(engine)
        upgrade_discovery_controls(engine)
        inspector = inspect(engine)
        self.assertTrue(inspector.has_table('multimedia_root'))
        self.assertTrue(inspector.has_table('multimedia_folder'))
        self.assertTrue(inspector.has_table('multimedia_discovery_job'))
        self.assertTrue({
            'worker_pid',
            'worker_process_started_at',
            'worker_parent_pid',
            'worker_parent_started_at',
            'worker_owner_token',
            'cancel_requested_at',
            'last_completed_folder_path',
        }.issubset({
            column['name']
            for column in inspector.get_columns('multimedia_discovery_job')
        }))
        with self.assertRaises(RuntimeError):
            downgrade_discovery_controls(engine)
        with engine.connect() as connection:
            self.assertEqual(connection.execute(
                text('SELECT COUNT(*) FROM multimedia_file')
            ).scalar(), 1)
            self.assertEqual(connection.execute(
                text('SELECT COUNT(*) FROM multimedia_root')
            ).scalar(), 0)
            self.assertEqual(connection.execute(
                text('SELECT COUNT(*) FROM photos_scan')
            ).scalar(), 1)
            self.assertEqual(connection.execute(
                text('SELECT COUNT(*) FROM photos_scan_summary')
            ).scalar(), 1)
            self.assertTrue(all(
                inspect(engine).has_table(table_name)
                for table_name in (
                    'dynamic_table',
                    'file_type',
                    'file_types',
                    'movies',
                    'movies_old',
                    'table_field',
                    'tipo_soporte',
                    'tipologia',
                )
            ))

        downgrade(engine)
        inspector = inspect(engine)
        self.assertFalse(inspector.has_table('multimedia_root'))
        self.assertFalse(inspector.has_table('multimedia_folder'))
        self.assertFalse(inspector.has_table('multimedia_discovery_job'))
        self.assertTrue(inspector.has_table('multimedia_file'))
        self.assertTrue(inspector.has_table('photos_scan'))
        self.assertTrue(inspector.has_table('photos_scan_summary'))
        self.assertTrue(inspector.has_table('movies'))
        engine.dispose()


if __name__ == '__main__':
    unittest.main()
