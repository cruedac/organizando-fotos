import os
import tempfile
import threading
import unittest
from datetime import datetime, timedelta
from logging.handlers import RotatingFileHandler
from pathlib import Path
from unittest.mock import patch

from PIL import Image

from app import create_app, db
from app.models.database import FileType
from app.models.multimedia import (
    MultimediaDiscoveryJob,
    MultimediaDiscoveredFile,
    MultimediaFile,
    MultimediaFolder,
    MultimediaIndexJob,
    MultimediaOperationLock,
    MultimediaRoot,
    MultimediaVisualJob,
)
from app.services.multimedia_folder_discovery import register_discovery_root
from app.services.multimedia_indexer import (
    create_index_job,
    recover_expired_index_jobs,
    start_index_thread,
)
from app.services.multimedia_discovery_sources import get_discovery_source
from app.services.visual_indexer import create_visual_job
from app.services.multimedia_dashboard import _job_result
from app.services.multimedia_worker_activity import record_worker_event
from config import Config


class MultimediaDashboardTestCase(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.temp_path = Path(self.temp_dir.name)
        self.root = self.temp_path / 'allowed-media'
        self.root.mkdir()

        class TestConfig(Config):
            pass

        TestConfig.SQLALCHEMY_DATABASE_URI = 'sqlite:///' + str(
            self.temp_path / 'dashboard.db'
        ).replace('\\', '/')
        TestConfig.MULTIMEDIA_ALLOWED_ROOTS = [str(self.root)]
        TestConfig.MULTIMEDIA_WORKER_LOG_DIR = str(
            self.temp_path / 'worker-logs'
        )
        TestConfig.TESTING = True
        self.app = create_app(TestConfig)
        with self.app.app_context():
            self.root_id = register_discovery_root(str(self.root)).id
        self.client = self.app.test_client()

    def tearDown(self):
        with self.app.app_context():
            db.session.remove()
            db.drop_all()
            db.engine.dispose()
        for handler in self.app.logger.handlers[:]:
            if isinstance(handler, RotatingFileHandler):
                self.app.logger.removeHandler(handler)
                handler.close()
        self.temp_dir.cleanup()

    def _record(self, filename, **values):
        path = self.root / filename
        details = {
            'path': os.path.normcase(os.path.normpath(str(path))),
            'folder_path': os.path.normcase(os.path.normpath(str(path.parent))),
            'filename': path.name,
            'extension': path.suffix.lower(),
            'media_type': 'image',
            'size_bytes': 123,
            'sha256': 'a' * 64,
            'status': 'indexed',
        }
        details.update(values)
        with self.app.app_context():
            record = MultimediaFile(**details)
            db.session.add(record)
            db.session.commit()
            return record.id

    def _complete_discovery(self, include_subfolders=True):
        child = self.root / 'child'
        child.mkdir(exist_ok=True)
        with self.app.app_context():
            root = MultimediaRoot.query.get(self.root_id)
            root.discovery_generation = 1
            root.active_generation = 1
            root.availability_status = 'available'
            folders = [self.root]
            if include_subfolders:
                folders.append(child)
            discovery = MultimediaDiscoveryJob(
                root_id=root.id,
                generation=1,
                scan_token='completed-discovery-{}'.format(self.root_id),
                status='completed',
                include_subfolders=include_subfolders,
                folders_total=len(folders),
                folders_processed=len(folders),
                file_manifest_version=1,
                files_found=sum(
                    sum(1 for entry in path.iterdir() if entry.is_file())
                    for path in folders
                ),
            )
            db.session.add(discovery)
            db.session.flush()
            root_folder = MultimediaFolder(
                root_id=root.id,
                parent_id=None,
                path=os.path.normcase(os.path.normpath(str(self.root))),
                relative_path='',
                name=root.label,
                discovery_status='completed',
                discovery_generation=1,
                direct_file_count=sum(
                    1 for entry in self.root.iterdir() if entry.is_file()
                ),
                direct_media_file_count=sum(
                    1 for entry in self.root.iterdir()
                    if entry.is_file() and entry.suffix.lower() in ('.jpg', '.png')
                ),
                direct_subfolder_count=sum(
                    1 for entry in self.root.iterdir() if entry.is_dir()
                ),
            )
            db.session.add(root_folder)
            db.session.flush()
            discovered_folders = [(root_folder, self.root)]
            if include_subfolders:
                child_folder = MultimediaFolder(
                    root_id=root.id,
                    parent_id=root_folder.id,
                    path=os.path.normcase(os.path.normpath(str(child))),
                    relative_path='child',
                    name='child',
                    discovery_status='completed',
                    discovery_generation=1,
                    direct_file_count=sum(
                        1 for entry in child.iterdir() if entry.is_file()
                    ),
                    direct_media_file_count=sum(
                        1 for entry in child.iterdir()
                        if entry.is_file() and entry.suffix.lower() in ('.jpg', '.png')
                    ),
                )
                db.session.add(child_folder)
                db.session.flush()
                discovered_folders.append((child_folder, child))

            media_types = {
                row.extension.lower(): row.type.lower()
                for row in FileType.query.all()
            }
            for folder, physical_path in discovered_folders:
                for entry in physical_path.iterdir():
                    if not entry.is_file():
                        continue
                    stat_result = entry.stat()
                    extension = entry.suffix.lower()
                    db.session.add(MultimediaDiscoveredFile(
                        root_id=root.id,
                        discovery_generation=1,
                        folder_id=folder.id,
                        path=os.path.normcase(os.path.normpath(str(entry))),
                        relative_path=os.path.relpath(
                            entry,
                            self.root,
                        ).replace(os.sep, '/'),
                        filename=entry.name,
                        extension=extension,
                        size_bytes=stat_result.st_size,
                        mtime_ns=stat_result.st_mtime_ns,
                        media_type=media_types.get(extension),
                        attempt_token='test-discovery-{}'.format(root.id),
                    ))
            db.session.commit()
            return discovery.id

    def test_dashboard_renders_and_visual_controls_can_be_disabled(self):
        response = self.client.get('/photos/inventory')
        self.assertEqual(response.status_code, 200)
        self.assertIn(b'Inventario multimedia', response.data)
        self.assertIn(b'photos_scan_summary', response.data)
        self.assertIn(b'Carpeta descubierta para analizar', response.data)
        self.assertIn(
            b'Primero debe completarse correctamente el descubrimiento',
            response.data,
        )

        self.app.config['VISUAL_ANALYSIS_ENABLED'] = False
        disabled = self.client.get('/photos/inventory')
        self.assertEqual(disabled.status_code, 200)
        self.assertIn(b'An\xc3\xa1lisis visual no disponible', disabled.data)
        unavailable = self.client.post(
            '/photos/api/inventory/visual/jobs',
            json={'root_id': self.root_id, 'relative_path': ''},
        )
        self.assertEqual(unavailable.status_code, 503)

    def test_folder_browser_navigates_unregistered_directories(self):
        (self.root / 'child').mkdir()
        outside = self.temp_path / 'outside'
        outside.mkdir()
        roots = self.client.get('/photos/api/inventory/folders').get_json()['roots']
        self.assertEqual(roots, [{
            'id': self.root_id,
            'name': 'allowed-media',
            'path': os.path.normcase(os.path.normpath(str(self.root))),
            'available': True,
        }])

        listing = self.client.get(
            '/photos/api/inventory/discovery/folder-browser/directories',
            query_string={'path': str(self.root)},
        )
        self.assertEqual(listing.status_code, 200)
        self.assertEqual(listing.get_json()['directories'][0]['name'], 'child')

        outside_selection = self.client.post(
            '/photos/api/inventory/discovery/folder-browser/select',
            json={'path': str(outside)},
        )
        self.assertEqual(outside_selection.status_code, 200)
        self.assertIsNone(
            outside_selection.get_json()['registered_root_id']
        )

        traversal = self.client.get(
            '/photos/api/inventory/discovery/folder-browser/directories',
            query_string={'path': str(self.root / '..')},
        )
        self.assertEqual(traversal.status_code, 400)
        outside_job = self.client.post(
            '/photos/api/inventory/jobs',
            json={'folder_path': str(outside)},
        )
        self.assertEqual(outside_job.status_code, 400)

    def test_inventory_start_history_and_backend_progress_are_connected(self):
        image_path = self.root / 'sample.jpg'
        Image.new('RGB', (12, 12), 'blue').save(image_path)
        self._complete_discovery(include_subfolders=False)
        with patch('app.routes.photos.start_index_thread') as start_worker:
            response = self.client.post(
                '/photos/api/inventory/jobs',
                json={
                    'root_id': self.root_id,
                    'relative_path': '',
                    'force_rehash': True,
                },
            )
        self.assertEqual(response.status_code, 202)
        start_worker.assert_called_once()
        job_id = response.get_json()['job_id']

        history = self.client.get(
            '/photos/api/inventory/dashboard/jobs',
            query_string={'root_id': self.root_id},
        ).get_json()['jobs']
        self.assertEqual(len(history), 1)
        self.assertEqual(history[0]['id'], job_id)
        self.assertTrue(history[0]['force_rehash'])
        self.assertNotIn('root_path', history[0])

        with self.app.app_context():
            job = MultimediaIndexJob.query.get(job_id)
            job.files_found = 4
            job.files_processed = 1
            db.session.commit()
        progress = self.client.get(
            '/photos/api/inventory/dashboard/jobs',
            query_string={'root_id': self.root_id},
        ).get_json()['jobs'][0]
        self.assertEqual(progress['files_found'], 4)
        self.assertEqual(progress['files_processed'], 1)
        self.assertEqual(progress['percent'], 25)

    def test_analysis_rejects_an_incomplete_discovery(self):
        with self.app.app_context():
            root = MultimediaRoot.query.get(self.root_id)
            root.discovery_generation = 1
            db.session.add(MultimediaDiscoveryJob(
                root_id=root.id,
                generation=1,
                scan_token='incomplete-discovery',
                status='interrupted',
                folders_total=1,
                folders_processed=0,
            ))
            db.session.add(MultimediaFolder(
                root_id=root.id,
                parent_id=None,
                path=os.path.normcase(os.path.normpath(str(self.root))),
                relative_path='',
                name=root.label,
                discovery_status='processing',
                discovery_generation=1,
            ))
            db.session.commit()

        source_list = self.client.get(
            '/photos/api/inventory/discovery/analysis-sources'
        )
        self.assertEqual(source_list.status_code, 200)
        self.assertEqual(source_list.get_json()['sources'], [])
        response = self.client.post(
            '/photos/api/inventory/jobs',
            json={'root_id': self.root_id, 'relative_path': ''},
        )
        self.assertEqual(response.status_code, 409)
        self.assertIn('descubrimiento', response.get_json()['error'])
        visual_response = self.client.post(
            '/photos/api/inventory/visual/jobs',
            json={'root_id': self.root_id, 'relative_path': ''},
        )
        self.assertEqual(visual_response.status_code, 409)
        with self.app.app_context():
            self.assertEqual(MultimediaIndexJob.query.count(), 0)
            self.assertEqual(MultimediaVisualJob.query.count(), 0)

    def test_worker_monitoring_distinguishes_running_and_stalled(self):
        now = datetime.utcnow()
        with self.app.app_context():
            job = MultimediaIndexJob(
                root_path=os.path.normcase(os.path.normpath(str(self.root))),
                scan_token='monitor-state-job',
                status='running',
                files_found=20,
                files_processed=8,
                files_skipped=2,
                current_item=str(self.root / 'current.jpg'),
                phase='indexing_file',
                heartbeat_at=now,
                checkpoint_at=now,
                updated_at=now,
                created_at=now,
            )
            db.session.add(job)
            db.session.commit()
            job_id = job.id
            with patch(
                'app.services.multimedia_indexer.is_index_worker_active',
                return_value=True,
            ):
                running = _job_result(job, 'inventory', job.root_path)
            job.checkpoint_at = now - timedelta(minutes=20)
            job.heartbeat_at = now
            db.session.commit()
            with patch(
                'app.services.multimedia_indexer.is_index_worker_active',
                return_value=True,
            ):
                stalled = _job_result(job, 'inventory', job.root_path)

        self.assertEqual(running['status'], 'running')
        self.assertEqual(running['phase'], 'indexing_file')
        self.assertEqual(running['current_item'], str(self.root / 'current.jpg'))
        self.assertEqual(stalled['status'], 'stalled')
        self.assertTrue(stalled['worker_alive'])
        self.assertTrue(stalled['no_progress_observed'])
        self.assertFalse(stalled['resumable'])

    def test_worker_termination_is_detected_and_checkpoint_is_preserved(self):
        now = datetime.utcnow()
        with self.app.app_context():
            job = MultimediaIndexJob(
                root_path=os.path.normcase(os.path.normpath(str(self.root))),
                scan_token='terminated-monitor-job',
                status='running',
                files_found=14,
                files_processed=11,
                files_skipped=2,
                files_with_errors=1,
                last_path=str(self.root / 'last-completed.jpg'),
                current_item=str(self.root / 'interrupted.jpg'),
                phase='indexing_file',
                checkpoint_at=now,
                updated_at=now,
                created_at=now,
            )
            db.session.add(job)
            db.session.commit()
            job_id = job.id
            with patch(
                'app.services.multimedia_indexer._active_worker_ids',
                set(),
            ):
                recovered = recover_expired_index_jobs()
            persisted = MultimediaIndexJob.query.get(job_id)
            payload = _job_result(persisted, 'inventory', persisted.root_path)

        self.assertEqual(recovered, 1)
        self.assertEqual(persisted.status, 'interrupted')
        self.assertEqual(payload['status'], 'worker_lost')
        self.assertEqual(payload['files_processed'], 11)
        self.assertEqual(payload['files_skipped'], 2)
        self.assertEqual(payload['current_item'], str(self.root / 'interrupted.jpg'))
        self.assertTrue(payload['resumable'])

    def test_worker_activity_endpoint_returns_disk_log_without_job_query(self):
        with self.app.app_context():
            record_worker_event(
                'inventory',
                999,
                'checkpoint',
                'indexing_file',
                item='temporary-file.jpg',
            )
        with self.app.app_context():
            with patch.object(
                MultimediaIndexJob,
                'query',
                side_effect=AssertionError(
                    'Activity fallback must not query SQLite.'
                ),
            ):
                response = self.client.get(
                    '/photos/api/inventory/worker-activity/inventory/999'
                )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()['events'][-1]['event'], 'checkpoint')
        self.assertEqual(
            response.get_json()['events'][-1]['item'],
            'temporary-file.jpg',
        )

    def test_selecting_completed_discovery_exposes_active_analysis_source(self):
        job_id = self._complete_discovery()
        roots = self.client.get(
            '/photos/api/inventory/discovery/roots'
        ).get_json()['roots']
        self.assertEqual(roots[0]['jobs'][0]['id'], job_id)

        sources = self.client.get(
            '/photos/api/inventory/discovery/analysis-sources'
        ).get_json()['sources']
        active_source = next(
            source for source in sources
            if source['root_id'] == self.root_id and source['relative_path'] == ''
        )
        self.assertGreater(active_source['folder_id'], 0)
        self.assertEqual(active_source['status'], 'completed')
        self.assertEqual(active_source['path'], os.path.normcase(
            os.path.normpath(str(self.root))
        ))

    def test_discovery_detail_opens_the_requested_job_not_the_latest(self):
        with self.app.app_context():
            older_job = MultimediaDiscoveryJob(
                root_id=self.root_id,
                generation=0,
                scan_token='older-failed-discovery',
                status='failed',
                folders_total=1,
                folders_with_errors=1,
                error_message='Worker failed',
                started_at=datetime(2026, 1, 2, 3, 4, 5),
                finished_at=datetime(2026, 1, 2, 3, 5, 6),
            )
            db.session.add(older_job)
            db.session.commit()
            db.session.add(MultimediaFolder(
                root_id=self.root_id,
                parent_id=None,
                path=os.path.normcase(os.path.normpath(
                    str(self.root / 'restricted')
                )),
                relative_path='restricted',
                name='restricted',
                discovery_status='unavailable',
                discovery_generation=0,
                last_error='Access denied',
            ))
            db.session.commit()
            older_job_id = older_job.id
        latest_job_id = self._complete_discovery()

        roots = self.client.get(
            '/photos/api/inventory/discovery/roots'
        ).get_json()['roots']
        self.assertEqual(
            [job['id'] for job in roots[0]['jobs']],
            [latest_job_id, older_job_id],
        )
        response = self.client.get(
            '/photos/inventory/discovery/jobs/{}'.format(older_job_id)
        )
        self.assertEqual(response.status_code, 200)
        self.assertIn(
            ('Detalle del descubrimiento #{}'.format(older_job_id)).encode(),
            response.data,
        )
        self.assertIn(b'Error', response.data)
        self.assertIn(b'Worker failed', response.data)
        self.assertIn(b'restricted', response.data)
        self.assertIn(b'Access denied', response.data)
        self.assertIn(b'2026-01-02T03:04:05', response.data)
        self.assertIn(b'2026-01-02T03:05:06', response.data)
        self.assertNotIn(
            ('Detalle del descubrimiento #{}'.format(latest_job_id)).encode(),
            response.data,
        )

        missing = self.client.get('/photos/inventory/discovery/jobs/999999')
        self.assertEqual(missing.status_code, 404)

    def test_completed_discovery_selects_source_and_scopes_both_analyses(self):
        self._complete_discovery()
        self._record('child/discovered.jpg')

        sources = self.client.get(
            '/photos/api/inventory/discovery/analysis-sources'
        ).get_json()['sources']
        self.assertEqual(len(sources), 2)
        child_source = next(item for item in sources if item['relative_path'] == 'child')
        self.assertEqual(child_source['status'], 'completed')
        self.assertEqual(child_source['folders_processed'], 1)
        self.assertEqual(child_source['path'], os.path.normcase(
            os.path.normpath(str(self.root / 'child'))
        ))

        with patch('app.routes.photos.start_index_thread') as start_worker:
            response = self.client.post(
                '/photos/api/inventory/jobs',
                json={
                    'root_id': self.root_id,
                    'relative_path': child_source['relative_path'],
                },
            )
        self.assertEqual(response.status_code, 202)
        start_worker.assert_called_once()
        inventory_job_id = response.get_json()['job_id']
        with self.app.app_context():
            job = MultimediaIndexJob.query.get(inventory_job_id)
            self.assertEqual(job.root_path, child_source['path'])
            self.assertEqual(job.discovery_root_id, self.root_id)
            self.assertEqual(job.discovery_generation, child_source['generation'])
            self.assertEqual(job.discovery_folder_id, child_source['folder_id'])
            job.status = 'completed'
            job.active_lock = None
            MultimediaOperationLock.query.filter_by(
                scan_token=job.scan_token
            ).delete()
            db.session.commit()

        with patch('app.routes.photos.start_visual_thread') as start_visual:
            visual_response = self.client.post(
                '/photos/api/inventory/visual/jobs',
                json={
                    'root_id': self.root_id,
                    'relative_path': child_source['relative_path'],
                },
            )
        self.assertEqual(visual_response.status_code, 202)
        start_visual.assert_called_once()

    def test_analysis_source_scope_excludes_undiscovered_directories(self):
        (self.root / 'direct.jpg').write_bytes(b'direct')
        child = self.root / 'child'
        child.mkdir()
        (child / 'discovered.jpg').write_bytes(b'discovered')
        self._complete_discovery()
        unrecorded = self.root / 'not-discovered'
        unrecorded.mkdir()
        (unrecorded / 'outside-scope.jpg').write_bytes(b'outside')
        self._record('direct.jpg')
        self._record('child/discovered.jpg')
        self._record('not-discovered/outside-scope.jpg')
        with self.app.app_context():
            source = get_discovery_source(self.root_id)
            manifest_files = MultimediaDiscoveredFile.query.filter_by(
                root_id=self.root_id,
                discovery_generation=source['job'].generation,
            ).filter(
                MultimediaDiscoveredFile.folder_id.in_(
                    [folder.id for folder in source['folders']]
                )
            ).all()
        self.assertEqual(
            {file.filename for file in manifest_files},
            {'direct.jpg', 'discovered.jpg'},
        )
        overview = self.client.get(
            '/photos/api/inventory/dashboard/overview',
            query_string={'root_id': self.root_id, 'path': ''},
        )
        self.assertEqual(overview.status_code, 200)
        self.assertEqual(overview.get_json()['total_files'], 2)

    def test_nonrecursive_discovery_source_contains_only_selected_folder(self):
        (self.root / 'direct.jpg').write_bytes(b'direct')
        (self.root / 'child').mkdir()
        (self.root / 'child' / 'nested.jpg').write_bytes(b'nested')
        self._complete_discovery(include_subfolders=False)
        with self.app.app_context():
            source = get_discovery_source(self.root_id)
            manifest_files = MultimediaDiscoveredFile.query.filter_by(
                root_id=self.root_id,
                discovery_generation=source['job'].generation,
            ).filter(
                MultimediaDiscoveredFile.folder_id.in_(
                    [folder.id for folder in source['folders']]
                )
            ).all()
        self.assertEqual(
            source['paths'],
            [os.path.normcase(os.path.normpath(str(self.root)))],
        )
        self.assertEqual(
            [file.filename for file in manifest_files],
            ['direct.jpg'],
        )

    def test_interrupted_job_can_be_resumed_from_dashboard(self):
        self._complete_discovery(include_subfolders=False)
        with self.app.app_context():
            job = create_index_job(
                self.root.resolve(),
                discovery_root_id=self.root_id,
                discovery_generation=1,
                discovery_folder_id=MultimediaFolder.query.filter_by(
                    root_id=self.root_id,
                    discovery_generation=1,
                ).one().id,
            )
            job.status = 'interrupted'
            job.active_lock = None
            job.lease_expires_at = datetime.utcnow() - timedelta(seconds=1)
            job_id = job.id
            db.session.commit()

        with patch('app.routes.photos.start_index_thread') as start_worker:
            response = self.client.post(
                '/photos/api/inventory/dashboard/jobs/inventory/{}/resume'.format(job_id)
            )
        self.assertEqual(response.status_code, 202)
        start_worker.assert_called_once()
        with self.app.app_context():
            self.assertEqual(
                MultimediaIndexJob.query.get(job_id).status,
                'pending',
            )

    def test_visual_analysis_and_similarity_reuse_phase_two_services(self):
        self._complete_discovery(include_subfolders=False)
        image_path = self.root / 'visual.png'
        Image.new('RGB', (16, 16), 'green').save(image_path)
        first_id = self._record(
            'visual.png',
            visual_phash='0000000000000000',
            visual_dhash='0000000000000000',
            visual_algorithm_version=1,
            visual_status='indexed',
        )
        second_id = self._record(
            'copy.png',
            visual_phash='0000000000000000',
            visual_dhash='0000000000000000',
            visual_algorithm_version=1,
            visual_status='indexed',
        )

        with patch('app.routes.photos.start_visual_thread') as start_worker:
            response = self.client.post(
                '/photos/api/inventory/visual/jobs',
                json={'root_id': self.root_id, 'relative_path': ''},
            )
        self.assertEqual(response.status_code, 202)
        start_worker.assert_called_once()
        visual_job_id = response.get_json()['job_id']
        with self.app.app_context():
            self.assertIsNotNone(MultimediaVisualJob.query.get(visual_job_id))

        result = self.client.get(
            '/photos/api/inventory/dashboard/visual-groups',
            query_string={'root_id': self.root_id},
        )
        self.assertEqual(result.status_code, 200)
        group = result.get_json()['groups'][0]
        self.assertEqual(group['kind'], 'visual_duplicate')
        self.assertEqual(group['max_phash_distance'], 0)
        self.assertEqual(group['max_dhash_distance'], 0)
        self.assertEqual(
            {item['id'] for item in group['files']},
            {first_id, second_id},
        )

    def test_summary_files_and_duplicates_do_not_expose_absolute_paths(self):
        self._complete_discovery(include_subfolders=False)
        self._record('copy-a.jpg')
        self._record('copy-b.jpg')
        overview = self.client.get(
            '/photos/api/inventory/dashboard/overview',
            query_string={'root_id': self.root_id},
        )
        self.assertEqual(overview.get_json()['total_files'], 2)

        files = self.client.get(
            '/photos/api/inventory/dashboard/files',
            query_string={'root_id': self.root_id},
        )
        self.assertEqual(files.get_json()['total'], 2)
        self.assertNotIn(str(self.root), files.get_data(as_text=True))

        duplicates = self.client.get(
            '/photos/api/inventory/dashboard/duplicates',
            query_string={'root_id': self.root_id},
        )
        self.assertEqual(len(duplicates.get_json()['groups']), 1)
        self.assertNotIn(str(self.root), duplicates.get_data(as_text=True))

    def test_visual_job_is_rejected_while_inventory_for_same_root_is_active(self):
        self._complete_discovery()
        child = self.root / 'child'
        child.mkdir(exist_ok=True)
        with self.app.app_context():
            source = get_discovery_source(self.root_id, 'child')
            job = create_index_job(
                child.resolve(),
                operation_root=self.root.resolve(),
                discovery_root_id=source['root'].id,
                discovery_generation=source['job'].generation,
                discovery_folder_id=source['folder'].id,
            )
            job_id = job.id
        self._record('indexed.jpg')
        started = threading.Event()
        release = threading.Event()
        finished = threading.Event()

        def blocked_indexer(app, index_job_id):
            started.set()
            release.wait(2)
            finished.set()

        try:
            with patch(
                'app.services.multimedia_indexer.run_index_job',
                side_effect=blocked_indexer,
            ):
                start_index_thread(self.app, job_id)
                self.assertTrue(started.wait(2))
                response = self.client.post(
                    '/photos/api/inventory/visual/jobs',
                    json={'root_id': self.root_id, 'relative_path': ''},
                )
                self.assertEqual(response.status_code, 409)
                with self.app.app_context():
                    with self.assertRaises(RuntimeError):
                        create_visual_job(
                            self.root.resolve(),
                            operation_root=self.root.resolve(),
                        )
                    self.assertEqual(MultimediaVisualJob.query.count(), 0)
        finally:
            release.set()
            self.assertTrue(finished.wait(2))
