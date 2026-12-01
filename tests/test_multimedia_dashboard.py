import os
import tempfile
import unittest
from datetime import datetime, timedelta
from logging.handlers import RotatingFileHandler
from pathlib import Path
from unittest.mock import patch

from PIL import Image

from app import create_app, db
from app.models.multimedia import MultimediaFile, MultimediaIndexJob, MultimediaVisualJob
from app.services.multimedia_indexer import create_index_job
from app.services.visual_indexer import create_visual_job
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
        TestConfig.TESTING = True
        self.app = create_app(TestConfig)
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
            'filename': filename,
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

    def test_dashboard_renders_and_visual_controls_can_be_disabled(self):
        response = self.client.get('/photos/inventory')
        self.assertEqual(response.status_code, 200)
        self.assertIn(b'Inventario multimedia', response.data)
        self.assertIn(b'photos_scan_summary', response.data)

        self.app.config['VISUAL_ANALYSIS_ENABLED'] = False
        disabled = self.client.get('/photos/inventory')
        self.assertEqual(disabled.status_code, 200)
        self.assertIn(b'An\xc3\xa1lisis visual no disponible', disabled.data)
        unavailable = self.client.post(
            '/photos/api/inventory/visual/jobs',
            json={'root_id': 0, 'relative_path': ''},
        )
        self.assertEqual(unavailable.status_code, 503)

    def test_folder_browser_is_limited_to_configured_root(self):
        (self.root / 'child').mkdir()
        outside = self.temp_path / 'outside'
        outside.mkdir()
        roots = self.client.get('/photos/api/inventory/folders').get_json()['roots']
        self.assertEqual(roots, [{'id': 0, 'name': 'allowed-media', 'available': True}])

        listing = self.client.get('/photos/api/inventory/folders/0')
        self.assertEqual(listing.status_code, 200)
        self.assertEqual(listing.get_json()['directories'][0]['name'], 'child')
        self.assertNotIn(str(self.root), listing.get_data(as_text=True))

        traversal = self.client.get(
            '/photos/api/inventory/folders/0?path=..'
        )
        self.assertEqual(traversal.status_code, 400)
        absolute_path = self.client.get(
            '/photos/api/inventory/folders/0',
            query_string={'path': str(self.temp_path)},
        )
        self.assertEqual(absolute_path.status_code, 400)
        outside_job = self.client.post(
            '/photos/api/inventory/jobs',
            json={'folder_path': str(outside)},
        )
        self.assertEqual(outside_job.status_code, 403)

    def test_inventory_start_history_and_backend_progress_are_connected(self):
        image_path = self.root / 'sample.jpg'
        Image.new('RGB', (12, 12), 'blue').save(image_path)
        with patch('app.routes.photos.start_index_thread') as start_worker:
            response = self.client.post(
                '/photos/api/inventory/jobs',
                json={
                    'root_id': 0,
                    'relative_path': '',
                    'force_rehash': True,
                },
            )
        self.assertEqual(response.status_code, 202)
        start_worker.assert_called_once()
        job_id = response.get_json()['job_id']

        history = self.client.get(
            '/photos/api/inventory/dashboard/jobs',
            query_string={'root_id': 0},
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
            query_string={'root_id': 0},
        ).get_json()['jobs'][0]
        self.assertEqual(progress['files_found'], 4)
        self.assertEqual(progress['files_processed'], 1)
        self.assertEqual(progress['percent'], 25)

    def test_interrupted_job_can_be_resumed_from_dashboard(self):
        with self.app.app_context():
            job = create_index_job(self.root.resolve())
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
                json={'root_id': 0, 'relative_path': ''},
            )
        self.assertEqual(response.status_code, 202)
        start_worker.assert_called_once()
        visual_job_id = response.get_json()['job_id']
        with self.app.app_context():
            self.assertIsNotNone(MultimediaVisualJob.query.get(visual_job_id))

        result = self.client.get(
            '/photos/api/inventory/dashboard/visual-groups',
            query_string={'root_id': 0},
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
        self._record('copy-a.jpg')
        self._record('copy-b.jpg')
        overview = self.client.get(
            '/photos/api/inventory/dashboard/overview',
            query_string={'root_id': 0},
        )
        self.assertEqual(overview.get_json()['total_files'], 2)

        files = self.client.get(
            '/photos/api/inventory/dashboard/files',
            query_string={'root_id': 0},
        )
        self.assertEqual(files.get_json()['total'], 2)
        self.assertNotIn(str(self.root), files.get_data(as_text=True))

        duplicates = self.client.get(
            '/photos/api/inventory/dashboard/duplicates',
            query_string={'root_id': 0},
        )
        self.assertEqual(len(duplicates.get_json()['groups']), 1)
        self.assertNotIn(str(self.root), duplicates.get_data(as_text=True))

    def test_visual_job_is_rejected_while_inventory_for_same_root_is_active(self):
        child = self.root / 'child'
        child.mkdir()
        with self.app.app_context():
            create_index_job(
                child.resolve(),
                operation_root=self.root.resolve(),
            )
        self._record('indexed.jpg')
        response = self.client.post(
            '/photos/api/inventory/visual/jobs',
            json={'root_id': 0, 'relative_path': ''},
        )
        self.assertEqual(response.status_code, 409)
        with self.app.app_context():
            with self.assertRaises(RuntimeError):
                create_visual_job(
                    self.root.resolve(),
                    operation_root=self.root.resolve(),
                )
            self.assertEqual(MultimediaVisualJob.query.count(), 0)
