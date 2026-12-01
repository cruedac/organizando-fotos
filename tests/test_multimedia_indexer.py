import hashlib
import os
import tempfile
import threading
import time
import unittest
from datetime import datetime, timedelta
from logging.handlers import RotatingFileHandler
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from PIL import Image
from sqlalchemy import inspect, text

from app import create_app, db
from app.models.multimedia import (
    MultimediaFile,
    MultimediaIndexJob,
    MultimediaOperationLock,
)
from app.services.multimedia_indexer import (
    calculate_sha256,
    create_index_job,
    get_duplicate_groups,
    normalize_root,
    recover_expired_index_jobs,
    resume_index_job,
    run_index_job,
    start_index_thread,
)
from config import Config
from migrations.add_multimedia_inventory import upgrade


class MultimediaIndexerTestCase(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.temp_path = Path(self.temp_dir.name)
        self.root = self.temp_path / 'media'
        self.root.mkdir()

        class TestConfig(Config):
            pass

        TestConfig.SQLALCHEMY_DATABASE_URI = 'sqlite:///' + str(
            self.temp_path / 'inventory.db'
        ).replace('\\', '/')
        TestConfig.TESTING = True
        self.test_config = TestConfig
        self.app = create_app(TestConfig)
        self.client = self.app.test_client()

    def tearDown(self):
        recovered_app = getattr(self, 'recovered_app', None)
        if recovered_app is not None:
            with recovered_app.app_context():
                db.session.remove()
                db.engine.dispose()
        with self.app.app_context():
            db.session.remove()
            db.drop_all()
            db.engine.dispose()
        for handler in self.app.logger.handlers[:]:
            if isinstance(handler, RotatingFileHandler):
                self.app.logger.removeHandler(handler)
                handler.close()
        self.temp_dir.cleanup()

    def run_index(self, force_rehash=False):
        with self.app.app_context():
            job = create_index_job(
                self.root.resolve(),
                force_rehash=force_rehash
            )
            job_id = job.id
        run_index_job(self.app, job_id)
        with self.app.app_context():
            job = MultimediaIndexJob.query.get(job_id)
            return job_id, job.status, job.files_found, job.files_processed, job.files_skipped

    def test_only_one_inventory_job_can_be_active(self):
        other_root = self.temp_path / 'other-media'
        other_root.mkdir()
        with self.app.app_context():
            create_index_job(self.root.resolve())
            with self.assertRaises(RuntimeError):
                create_index_job(other_root.resolve())

    def test_new_file_hash_metadata_and_original_are_preserved(self):
        image_path = self.root / 'image.jpg'
        Image.new('RGB', (32, 18), 'purple').save(image_path)
        original_bytes = image_path.read_bytes()
        original_mtime = image_path.stat().st_mtime_ns
        expected_hash = hashlib.sha256(original_bytes).hexdigest()

        job_id, status, found, processed, skipped = self.run_index()

        self.assertEqual(status, 'completed')
        self.assertEqual((found, processed, skipped), (1, 1, 0))
        with self.app.app_context():
            record = MultimediaFile.query.filter_by(path=os.path.normcase(
                os.path.normpath(str(image_path))
            )).one()
            self.assertEqual(record.sha256, expected_hash)
            self.assertEqual((record.width, record.height), (32, 18))
            self.assertEqual(record.status, 'indexed')
            self.assertEqual(MultimediaIndexJob.query.get(job_id).status, 'completed')
            self.assertEqual(MultimediaOperationLock.query.count(), 0)
        self.assertEqual(image_path.read_bytes(), original_bytes)
        self.assertEqual(image_path.stat().st_mtime_ns, original_mtime)

    def test_duplicate_groups_use_hash_and_same_names_can_have_different_content(self):
        first_dir = self.root / 'first'
        second_dir = self.root / 'second'
        first_dir.mkdir()
        second_dir.mkdir()
        (first_dir / 'copy.jpg').write_bytes(b'identical bytes')
        (second_dir / 'other-name.jpg').write_bytes(b'identical bytes')
        (first_dir / 'same-name.mp4').write_bytes(b'video one')
        (second_dir / 'same-name.mp4').write_bytes(b'video two')

        self.run_index()

        with self.app.app_context():
            groups = get_duplicate_groups()
            self.assertEqual(len(groups), 1)
            self.assertEqual(groups[0]['file_count'], 2)
            self.assertEqual(
                {Path(file['path']).name for file in groups[0]['files']},
                {'copy.jpg', 'other-name.jpg'}
            )
            video_hashes = {
                file.sha256 for file in MultimediaFile.query.filter_by(
                    filename='same-name.mp4'
                ).all()
            }
            self.assertEqual(len(video_hashes), 2)

    def test_unchanged_files_reuse_existing_hash(self):
        (self.root / 'stable.jpg').write_bytes(b'stable content')
        self.run_index()

        with patch(
            'app.services.multimedia_indexer.calculate_sha256',
            side_effect=AssertionError('unchanged file must not be re-hashed')
        ):
            _, status, found, processed, skipped = self.run_index()

        self.assertEqual(status, 'completed')
        self.assertEqual((found, processed, skipped), (1, 0, 1))

    def test_force_rehash_recalculates_unchanged_files(self):
        (self.root / 'verify.mp3').write_bytes(b'verify this hash')
        self.run_index()

        with patch(
            'app.services.multimedia_indexer.calculate_sha256',
            wraps=calculate_sha256
        ) as calculate:
            _, status, found, processed, skipped = self.run_index(
                force_rehash=True
            )

        self.assertEqual(status, 'completed')
        self.assertEqual((found, processed, skipped), (1, 1, 0))
        calculate.assert_called_once()

    def test_file_changed_during_hash_is_not_registered_with_a_digest(self):
        file_path = self.root / 'changing.mp3'
        file_path.write_bytes(b'a' * (1024 * 1024))
        original_fstat = os.fstat
        calls = []

        def append_during_hash(file_descriptor):
            if len(calls) == 1:
                with file_path.open('ab') as changed_file:
                    changed_file.write(b'changed')
            calls.append(file_descriptor)
            return original_fstat(file_descriptor)

        with patch(
            'app.services.multimedia_indexer.os.fstat',
            side_effect=append_during_hash
        ):
            _, status, _, processed, _ = self.run_index()

        self.assertEqual(status, 'completed_with_errors')
        self.assertEqual(processed, 0)
        with self.app.app_context():
            record = MultimediaFile.query.one()
            self.assertEqual(record.status, 'error')
            self.assertIsNone(record.sha256)

    def test_changed_file_is_rehashed(self):
        file_path = self.root / 'changed.jpg'
        file_path.write_bytes(b'first')
        self.run_index()
        with self.app.app_context():
            original_hash = MultimediaFile.query.one().sha256

        file_path.write_bytes(b'other')
        os.utime(file_path, ns=(file_path.stat().st_atime_ns, file_path.stat().st_mtime_ns + 2_000_000))
        self.run_index()

        with self.app.app_context():
            updated = MultimediaFile.query.one()
            self.assertNotEqual(updated.sha256, original_hash)
            self.assertEqual(updated.sha256, hashlib.sha256(b'other').hexdigest())

    def test_disappeared_file_is_marked_missing_not_deleted(self):
        file_path = self.root / 'vanished.mp3'
        file_path.write_bytes(b'audio bytes')
        self.run_index()
        file_path.unlink()
        self.run_index()

        with self.app.app_context():
            record = MultimediaFile.query.one()
            self.assertEqual(record.status, 'missing')
            self.assertEqual(record.sha256, hashlib.sha256(b'audio bytes').hexdigest())

    def test_incomplete_directory_scan_does_not_mark_files_missing(self):
        file_path = self.root / 'still-present.mp3'
        file_path.write_bytes(b'audio bytes')
        self.run_index()

        def incomplete_walk(root, extension_types, on_walk_error, on_directory):
            on_directory()
            on_walk_error(PermissionError('directory is temporarily inaccessible'))
            return iter(())

        with patch(
            'app.services.multimedia_indexer._iter_files',
            side_effect=incomplete_walk
        ):
            _, status, _, _, _ = self.run_index()

        self.assertEqual(status, 'completed_with_errors')
        with self.app.app_context():
            record = MultimediaFile.query.one()
            self.assertEqual(record.status, 'indexed')

    def test_disconnected_root_does_not_mark_existing_files_missing(self):
        file_path = self.root / 'still-on-nas.mp3'
        file_path.write_bytes(b'network file')
        self.run_index()
        self.root.rename(self.temp_path / 'media-disconnected')

        _, status, _, _, _ = self.run_index()

        self.assertEqual(status, 'failed')
        with self.app.app_context():
            record = MultimediaFile.query.one()
            self.assertEqual(record.status, 'indexed')
            self.assertEqual(
                record.sha256,
                hashlib.sha256(b'network file').hexdigest()
            )

    def test_read_error_is_recorded_and_other_files_continue(self):
        (self.root / 'unreadable.jpg').write_bytes(b'image bytes')
        (self.root / 'readable.mp3').write_bytes(b'audio bytes')

        original_hash = calculate_sha256

        def fail_one_file(path, heartbeat=None):
            if path.name == 'unreadable.jpg':
                raise PermissionError('permission denied in test')
            return original_hash(path, heartbeat)

        with patch('app.services.multimedia_indexer.calculate_sha256', side_effect=fail_one_file):
            _, status, found, processed, _ = self.run_index()

        self.assertEqual(status, 'completed_with_errors')
        self.assertEqual((found, processed), (2, 1))
        with self.app.app_context():
            records = {record.filename: record for record in MultimediaFile.query.all()}
            self.assertEqual(records['unreadable.jpg'].status, 'error')
            self.assertIn('permission denied', records['unreadable.jpg'].error_message)
            self.assertEqual(records['readable.mp3'].status, 'indexed')

    def test_unreadable_image_format_is_still_hashed(self):
        raw_file = self.root / 'camera-file.cr2'
        raw_file.write_bytes(b'not a decodable RAW preview')

        self.run_index()

        with self.app.app_context():
            record = MultimediaFile.query.one()
            self.assertEqual(record.status, 'indexed')
            self.assertEqual(record.sha256, hashlib.sha256(raw_file.read_bytes()).hexdigest())
            self.assertIsNone(record.width)
            self.assertIsNone(record.height)

    def test_rawpy_without_metadata_attribute_does_not_fail_inventory(self):
        raw_file = self.root / 'camera-file.cr2'
        raw_file.write_bytes(b'RAW file bytes')

        class RawImageWithoutMetadata:
            sizes = SimpleNamespace(width=6000, height=4000)

            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc_value, traceback):
                return False

        with patch(
            'app.services.multimedia_indexer.rawpy.imread',
            return_value=RawImageWithoutMetadata(),
        ):
            _, status, found, processed, skipped = self.run_index()

        self.assertEqual(status, 'completed')
        self.assertEqual((found, processed, skipped), (1, 1, 0))
        with self.app.app_context():
            record = MultimediaFile.query.one()
            self.assertEqual(
                record.sha256,
                hashlib.sha256(raw_file.read_bytes()).hexdigest(),
            )
            self.assertEqual((record.width, record.height), (6000, 4000))

    def test_job_api_starts_and_persists_progress(self):
        (self.root / 'api.jpg').write_bytes(b'api image bytes')
        response = self.client.post(
            '/photos/api/inventory/jobs',
            json={
                'folder_path': str(self.root.resolve()),
                'force_rehash': True,
            }
        )
        self.assertEqual(response.status_code, 202)
        job_id = response.get_json()['job_id']

        deadline = time.time() + 5
        while time.time() < deadline:
            status_response = self.client.get(
                '/photos/api/inventory/jobs/{}'.format(job_id)
            )
            job = status_response.get_json()
            if job['status'] in ('completed', 'completed_with_errors', 'failed'):
                break
            time.sleep(0.02)

        self.assertEqual(status_response.status_code, 200)
        self.assertEqual(job['status'], 'completed')
        self.assertEqual(job['files_found'], 1)
        self.assertEqual(job['files_processed'], 1)
        self.assertTrue(job['force_rehash'])

    def test_inventory_api_rejects_relative_paths_and_invalid_force_flag(self):
        relative_response = self.client.post(
            '/photos/api/inventory/jobs',
            json={'folder_path': 'relative\\folder'}
        )
        invalid_flag_response = self.client.post(
            '/photos/api/inventory/jobs',
            json={
                'folder_path': str(self.root.resolve()),
                'force_rehash': 'yes',
            }
        )

        self.assertEqual(relative_response.status_code, 400)
        self.assertEqual(invalid_flag_response.status_code, 400)
        with self.app.app_context():
            self.assertEqual(MultimediaIndexJob.query.count(), 0)

    def test_interrupted_job_can_be_resumed(self):
        (self.root / 'resume.mp3').write_bytes(b'resume me')
        with self.app.app_context():
            job = create_index_job(self.root.resolve())
            job.status = 'interrupted'
            job.active_lock = None
            db.session.commit()
            job_id = job.id

        response = self.client.post(
            '/photos/api/inventory/jobs/{}/resume'.format(job_id)
        )
        self.assertEqual(response.status_code, 202)

        deadline = time.time() + 5
        while time.time() < deadline:
            status_response = self.client.get(
                '/photos/api/inventory/jobs/{}'.format(job_id)
            )
            job_data = status_response.get_json()
            if job_data['status'] in ('completed', 'completed_with_errors', 'failed'):
                break
            time.sleep(0.02)

        self.assertEqual(job_data['status'], 'completed')
        self.assertEqual(job_data['files_processed'], 1)

    def test_startup_recovers_expired_job_and_resume_reuses_saved_hashes(self):
        file_path = self.root / 'already-saved.mp3'
        file_path.write_bytes(b'persisted hash')
        job_id, status, _, _, _ = self.run_index()
        self.assertEqual(status, 'completed')
        with self.app.app_context():
            job = MultimediaIndexJob.query.get(job_id)
            job.status = 'running'
            job.active_lock = 'inventory'
            job.lease_expires_at = datetime.utcnow() - timedelta(seconds=1)
            db.session.commit()

        self.recovered_app = create_app(self.test_config)
        with self.recovered_app.app_context():
            recovered = MultimediaIndexJob.query.get(job_id)
            self.assertEqual(recovered.status, 'interrupted')
            self.assertIsNone(recovered.active_lock)

        response = self.client.post(
            '/photos/api/inventory/jobs/{}/resume'.format(job_id)
        )
        self.assertEqual(response.status_code, 202)
        deadline = time.time() + 5
        while time.time() < deadline:
            status_response = self.client.get(
                '/photos/api/inventory/jobs/{}'.format(job_id)
            )
            job_data = status_response.get_json()
            if job_data['status'] in ('completed', 'completed_with_errors', 'failed'):
                break
            time.sleep(0.02)

        self.assertEqual(job_data['status'], 'completed')
        self.assertEqual(job_data['files_processed'], 0)
        self.assertEqual(job_data['files_skipped'], 1)

    def test_force_rehash_setting_is_preserved_when_resuming(self):
        file_path = self.root / 'force-after-resume.mp3'
        file_path.write_bytes(b'force even when unchanged')
        job_id, _, _, _, _ = self.run_index()
        with self.app.app_context():
            job = MultimediaIndexJob.query.get(job_id)
            job.status = 'interrupted'
            job.active_lock = None
            job.force_rehash = True
            db.session.commit()

        response = self.client.post(
            '/photos/api/inventory/jobs/{}/resume'.format(job_id)
        )
        self.assertEqual(response.status_code, 202)
        deadline = time.time() + 5
        while time.time() < deadline:
            status_response = self.client.get(
                '/photos/api/inventory/jobs/{}'.format(job_id)
            )
            job_data = status_response.get_json()
            if job_data['status'] in ('completed', 'completed_with_errors', 'failed'):
                break
            time.sleep(0.02)

        self.assertEqual(job_data['status'], 'completed')
        self.assertEqual(job_data['files_processed'], 1)
        self.assertTrue(job_data['force_rehash'])

    def test_hash_committed_before_interruption_is_reused_after_restart(self):
        file_path = self.root / 'committed-before-restart.mp3'
        file_path.write_bytes(b'keep this calculated hash')
        with self.app.app_context():
            job = create_index_job(self.root.resolve())
            job_id = job.id

        def interrupt_after_one_file(root, extension_types, on_walk_error, on_directory):
            on_directory()
            yield file_path, 'audio'
            raise SystemExit('simulated process restart')

        with patch(
            'app.services.multimedia_indexer._iter_files',
            side_effect=interrupt_after_one_file
        ):
            with self.assertRaises(SystemExit):
                run_index_job(self.app, job_id)

        expected_hash = hashlib.sha256(file_path.read_bytes()).hexdigest()
        with self.app.app_context():
            saved_file = MultimediaFile.query.one()
            self.assertEqual(saved_file.sha256, expected_hash)
            job = MultimediaIndexJob.query.get(job_id)
            job.lease_expires_at = datetime.utcnow() - timedelta(seconds=1)
            db.session.commit()

        self.recovered_app = create_app(self.test_config)
        response = self.client.post(
            '/photos/api/inventory/jobs/{}/resume'.format(job_id)
        )
        self.assertEqual(response.status_code, 202)
        deadline = time.time() + 5
        while time.time() < deadline:
            status_response = self.client.get(
                '/photos/api/inventory/jobs/{}'.format(job_id)
            )
            job_data = status_response.get_json()
            if job_data['status'] in ('completed', 'completed_with_errors', 'failed'):
                break
            time.sleep(0.02)

        self.assertEqual(job_data['status'], 'completed')
        self.assertEqual(job_data['files_processed'], 0)
        self.assertEqual(job_data['files_skipped'], 1)

    def test_resume_reuses_hash_for_files_already_indexed(self):
        (self.root / 'resume-unchanged.mp3').write_bytes(b'already indexed')
        job_id, _, _, _, _ = self.run_index()
        with self.app.app_context():
            job = MultimediaIndexJob.query.get(job_id)
            job.status = 'interrupted'
            job.active_lock = None
            db.session.commit()

        response = self.client.post(
            '/photos/api/inventory/jobs/{}/resume'.format(job_id)
        )
        self.assertEqual(response.status_code, 202)

        deadline = time.time() + 5
        while time.time() < deadline:
            status_response = self.client.get(
                '/photos/api/inventory/jobs/{}'.format(job_id)
            )
            job_data = status_response.get_json()
            if job_data['status'] in ('completed', 'completed_with_errors', 'failed'):
                break
            time.sleep(0.02)

        self.assertEqual(job_data['status'], 'completed')
        self.assertEqual(job_data['files_processed'], 0)
        self.assertEqual(job_data['files_skipped'], 1)

    def test_symbolic_links_are_not_indexed(self):
        outside = self.temp_path / 'outside'
        outside.mkdir()
        (outside / 'private.jpg').write_bytes(b'outside the selected root')
        try:
            (self.root / 'linked-directory').symlink_to(
                outside,
                target_is_directory=True
            )
            (self.root / 'linked-file.jpg').symlink_to(outside / 'private.jpg')
        except OSError as exc:
            self.skipTest('El sistema no permite crear enlaces simbólicos: {}'.format(exc))

        self.run_index()

        with self.app.app_context():
            self.assertEqual(MultimediaFile.query.count(), 0)

        linked_root = self.temp_path / 'linked-root'
        try:
            linked_root.symlink_to(self.root, target_is_directory=True)
        except OSError as exc:
            self.skipTest('El sistema no permite crear enlaces simbólicos: {}'.format(exc))
        with self.assertRaises(ValueError):
            normalize_root(str(linked_root))

        parent_link = self.temp_path / 'linked-parent'
        try:
            parent_link.symlink_to(self.temp_path, target_is_directory=True)
        except OSError as exc:
            self.skipTest('El sistema no permite crear enlaces simbólicos: {}'.format(exc))
        with self.assertRaises(ValueError):
            normalize_root(str(parent_link / 'media'))

    def test_expired_local_worker_is_not_recovered_or_resumed_twice(self):
        started = threading.Event()
        release = threading.Event()
        finished = threading.Event()

        with self.app.app_context():
            job = create_index_job(self.root.resolve())
            job.status = 'running'
            job.lease_expires_at = datetime.utcnow() - timedelta(seconds=1)
            db.session.commit()
            job_id = job.id

        def blocked_worker(app, worker_job_id):
            started.set()
            release.wait(2)
            finished.set()

        try:
            with patch(
                'app.services.multimedia_indexer.run_index_job',
                side_effect=blocked_worker
            ):
                start_index_thread(self.app, job_id)
                self.assertTrue(started.wait(2))
                with self.app.app_context():
                    self.assertEqual(recover_expired_index_jobs(), 0)
                    job = MultimediaIndexJob.query.get(job_id)
                    self.assertEqual(job.status, 'running')
                    with self.assertRaises(RuntimeError):
                        resume_index_job(job_id)
                release.set()
                self.assertTrue(finished.wait(2))
        finally:
            release.set()

    def test_starting_same_job_twice_uses_one_worker(self):
        started = threading.Event()
        release = threading.Event()
        finished = threading.Event()

        def blocked_worker(app, job_id):
            started.set()
            release.wait(2)
            finished.set()

        try:
            with patch(
                'app.services.multimedia_indexer.run_index_job',
                side_effect=blocked_worker
            ) as worker:
                start_index_thread(self.app, 987654)
                self.assertTrue(started.wait(2))
                start_index_thread(self.app, 987654)
                release.set()
                self.assertTrue(finished.wait(2))
                self.assertEqual(worker.call_count, 1)
        finally:
            release.set()

    def test_inventory_migration_is_idempotent_and_does_not_change_scan_tables(self):
        with self.app.app_context():
            before_columns = {
                column['name']
                for column in inspect(db.engine).get_columns('photos_scan')
            }
            upgrade(db.engine)
            upgrade(db.engine)
            with db.engine.begin() as connection:
                connection.execute(text(
                    'ALTER TABLE multimedia_index_job DROP COLUMN force_rehash'
                ))
            upgrade(db.engine)
            after_columns = {
                column['name']
                for column in inspect(db.engine).get_columns('photos_scan')
            }
            inventory_columns = {
                column['name']
                for column in inspect(db.engine).get_columns('multimedia_file')
            }
            job_columns = {
                column['name']
                for column in inspect(db.engine).get_columns('multimedia_index_job')
            }

        self.assertEqual(after_columns, before_columns)
        self.assertIn('path', inventory_columns)
        self.assertIn('sha256', inventory_columns)
        self.assertIn('last_seen_token', inventory_columns)
        self.assertIn('active_lock', job_columns)
        self.assertIn('force_rehash', job_columns)


if __name__ == '__main__':
    unittest.main()
