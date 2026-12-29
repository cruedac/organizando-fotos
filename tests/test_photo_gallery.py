import tempfile
import unittest
from io import BytesIO
from logging.handlers import RotatingFileHandler
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from PIL import Image
import rawpy

from app import create_app, db
from app.models.database import PhotoScan, PhotoScanSummary
from config import Config


class PhotoGalleryTestCase(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.temp_path = Path(self.temp_dir.name)
        self.root = self.temp_path / 'photos'
        self.child = self.root / 'subfolder'
        self.empty = self.root / 'empty'
        self.child.mkdir(parents=True)
        self.empty.mkdir()

        Image.new('RGB', (40, 30), 'red').save(self.root / 'root-photo.png')
        Image.new('RGB', (20, 15), 'blue').save(self.child / 'child-photo.png')
        (self.root / 'raw-photo.cr2').write_bytes(b'test RAW file')
        (self.root / 'clip.mp4').write_bytes(b'test video')
        (self.empty / 'notes.txt').write_text('not a multimedia file')

        class TestConfig(Config):
            pass

        TestConfig.SQLALCHEMY_DATABASE_URI = 'sqlite:///' + str(
            self.temp_path / 'test.db'
        ).replace('\\', '/')
        TestConfig.TESTING = True

        self.app = create_app(TestConfig)
        self.client = self.app.test_client()

        with self.app.app_context():
            summary = PhotoScanSummary(
                path=str(self.root),
                directory=str(self.root)
            )
            db.session.add(summary)
            db.session.flush()

            root_scan = PhotoScan(
                path=str(self.root),
                photos_scan_summary=summary.id
            )
            child_scan = PhotoScan(
                path=str(self.child),
                photos_scan_summary=summary.id
            )
            empty_scan = PhotoScan(
                path=str(self.empty),
                photos_scan_summary=summary.id
            )
            db.session.add_all([root_scan, child_scan, empty_scan])
            db.session.commit()
            self.summary_id = summary.id
            self.root_scan_id = root_scan.id
            self.child_scan_id = child_scan.id
            self.empty_scan_id = empty_scan.id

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

    def test_scan_summary_actions(self):
        response = self.client.get('/photos/scan-summary')
        self.assertEqual(response.status_code, 200)
        page = response.get_data(as_text=True)
        self.assertIn('data-changes="/photos/api/explorer/folders/0/changes"', page)
        self.assertIn('data-refresh', page)
        self.assertIn('data-compare', page)
        self.assertIn(f'data-url="/photos/api/scan-summary/{self.summary_id}"', page)
        self.assertIn('js/scan_summary_actions.js', page)

    def test_legacy_scanner_url_redirects_to_content_analysis(self):
        response = self.client.get('/photos/scanner')

        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.headers['Location'], '/fotos')

    def test_photos_hub_has_one_analyzer_and_preserves_summary_history(self):
        response = self.client.get('/photos/hub')

        self.assertEqual(response.status_code, 200)
        self.assertIn(b'Analizar contenido multimedia', response.data)
        self.assertIn(b'Resumen de Archivos Multimedia', response.data)
        self.assertNotIn(b'Scanner de Archivos Multimedia', response.data)

    def test_content_analysis_respects_selected_file_types(self):
        page = self.client.get('/fotos')
        self.assertEqual(page.status_code, 200)
        self.assertIn(b'id="analysisImages"', page.data)

        response = self.client.post('/scan-progress', json={
            'folder_path': str(self.root),
            'scan_subdirs': True,
            'file_types': ['videos'],
        })

        self.assertEqual(response.status_code, 200)
        body = response.get_data(as_text=True)
        self.assertIn('"image": 0', body)
        self.assertIn('"video": 1', body)

    def test_detail_links_to_gallery_and_gallery_is_limited_to_selected_folder(self):
        detail = self.client.get(
            '/photos/scan-summary/{}/detail'.format(self.summary_id)
        )
        self.assertEqual(detail.status_code, 200)
        self.assertIn(
            ('/photos/scan-summary/{}/detail/{}/files'.format(
                self.summary_id, self.root_scan_id
            )).encode(),
            detail.data
        )
        self.assertIn(
            ('/photos/scan-summary/{}/detail/{}/files'.format(
                self.summary_id, self.child_scan_id
            )).encode(),
            detail.data
        )
        self.assertNotIn(
            ('/photos/scan-summary/{}/detail/{}/files'.format(
                self.summary_id, self.empty_scan_id
            )).encode(),
            detail.data
        )
        self.assertIn(b'target="_blank"', detail.data)

        gallery = self.client.get(
            '/photos/scan-summary/{}/detail/{}/files'.format(
                self.summary_id, self.root_scan_id
            )
        )
        self.assertEqual(gallery.status_code, 200)
        self.assertIn(b'root-photo.png', gallery.data)
        self.assertNotIn(b'child-photo.png', gallery.data)
        self.assertIn(b'loading="lazy"', gallery.data)

    def test_cr2_gallery_uses_embedded_jpeg_thumbnail(self):
        self._check_raw_thumbnail('raw-photo.cr2')

    def test_crw_gallery_and_inventory(self):
        from app.services import multimedia_folder_discovery, multimedia_indexer
        from config import RAW_EXTENSIONS

        self.assertIn('.crw', RAW_EXTENSIONS)
        with self.app.app_context():
            self.assertEqual(multimedia_folder_discovery._media_extensions()['.crw'], 'image')
            self.assertEqual(multimedia_indexer._media_extensions()['.crw'], 'image')
        (self.root / 'canon.CRW').write_bytes(b'test RAW file')
        self._check_raw_thumbnail('canon.CRW')

    def _check_raw_thumbnail(self, filename):
        gallery = self.client.get(
            '/photos/scan-summary/{}/detail/{}/files'.format(
                self.summary_id, self.root_scan_id
            )
        )
        self.assertIn(filename.encode(), gallery.data)
        self.assertIn(
            ('/photos/scan-summary/{}/detail/{}/thumbnail/{}'.format(
                self.summary_id, self.root_scan_id, filename
            )).encode(),
            gallery.data
        )

        embedded_preview = BytesIO()
        Image.new('RGB', (80, 60), 'green').save(embedded_preview, format='JPEG')
        raw_image = MagicMock()
        raw_image.__enter__.return_value = raw_image
        raw_image.extract_thumb.return_value = SimpleNamespace(
            format=rawpy.ThumbFormat.JPEG,
            data=embedded_preview.getvalue()
        )

        with patch('app.routes.photos.rawpy.imread', return_value=raw_image):
            thumbnail = self.client.get(
                '/photos/scan-summary/{}/detail/{}/thumbnail/{}'.format(
                    self.summary_id, self.root_scan_id, filename
                )
            )

        self.assertEqual(thumbnail.status_code, 200)
        self.assertEqual(thumbnail.mimetype, 'image/jpeg')
        self.assertTrue(thumbnail.data.startswith(b'\xff\xd8'))
        raw_image.extract_thumb.assert_called_once()

    def test_thumbnail_is_generated_and_scan_must_belong_to_summary(self):
        thumbnail = self.client.get(
            '/photos/scan-summary/{}/detail/{}/thumbnail/root-photo.png'.format(
                self.summary_id, self.root_scan_id
            )
        )
        self.assertEqual(thumbnail.status_code, 200)
        self.assertEqual(thumbnail.mimetype, 'image/jpeg')
        self.assertTrue(thumbnail.data.startswith(b'\xff\xd8'))

        invalid_gallery = self.client.get(
            '/photos/scan-summary/{}/detail/{}/files'.format(
                self.summary_id, self.child_scan_id + 100
            )
        )
        self.assertEqual(invalid_gallery.status_code, 404)


if __name__ == '__main__':
    unittest.main()
