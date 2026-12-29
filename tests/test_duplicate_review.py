import hashlib
import os
import shutil
import tempfile
import threading
import time
import unittest
from logging.handlers import RotatingFileHandler
from pathlib import Path
from unittest.mock import patch

from PIL import Image

from app import create_app, db
from app.models.multimedia import MultimediaDuplicateReview, MultimediaFile
from app.services.duplicate_review import (
    DuplicateReviewError,
    get_duplicate_review_page,
    get_thumbnail_path,
    recommend_visual_keep,
    save_file_decision,
)
from config import Config


class DuplicateReviewTestCase(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.temp_path = Path(self.temp_dir.name)
        self.local_root = self.temp_path / 'local'
        self.nas_root = self.temp_path / 'nas_fake'
        self.local_root.mkdir()
        self.nas_root.mkdir()
        self.cache_dir = self.temp_path / 'thumbnails'

        class TestConfig(Config):
            pass

        TestConfig.SQLALCHEMY_DATABASE_URI = 'sqlite:///' + str(
            self.temp_path / 'duplicate-review.db'
        ).replace('\\', '/')
        TestConfig.MULTIMEDIA_ALLOWED_ROOTS = [
            str(self.local_root),
            str(self.nas_root),
        ]
        TestConfig.MULTIMEDIA_THUMBNAIL_CACHE_DIR = str(self.cache_dir)
        TestConfig.TESTING = True
        self.app = create_app(TestConfig)
        self.client = self.app.test_client()
        from app.services import duplicate_review
        with duplicate_review._availability_lock:
            duplicate_review._availability.clear()
            duplicate_review._availability_workers.clear()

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

    def _record(self, root, filename, content=b'same-content', **values):
        path = root / filename
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
        stat = path.stat()
        details = {
            'path': os.path.normcase(os.path.normpath(str(path))),
            'folder_path': os.path.normcase(os.path.normpath(str(path.parent))),
            'filename': filename,
            'extension': path.suffix.lower(),
            'media_type': 'image' if path.suffix.lower() in ('.jpg', '.png') else 'video',
            'size_bytes': stat.st_size,
            'mtime_ns': stat.st_mtime_ns,
            'sha256': hashlib.sha256(content).hexdigest(),
            'status': 'indexed',
        }
        details.update(values)
        with self.app.app_context():
            record = MultimediaFile(**details)
            db.session.add(record)
            db.session.commit()
            return record.id

    def _get_page(self, **params):
        return self.client.get(
            '/photos/api/inventory/duplicate-review',
            query_string=params,
        )

    def _get_group_files(self, digest, **params):
        return self.client.get(
            '/photos/api/inventory/duplicate-review/' + digest,
            query_string=params,
        )

    def _save_decision(self, digest, file_id, state):
        return self.client.put(
            '/photos/api/inventory/duplicate-review/' + digest,
            json={'file_id': file_id, 'state': state},
        )

    def _delete_step(self, step, **data):
        return self.client.post('/photos/api/inventory/duplicate-review/delete',
                                headers={'Origin': 'http://localhost'}, json=dict(step=step, **data))

    @unittest.skipUnless(os.name == 'nt', 'Windows')
    def test_delete_verified_duplicate(self):
        self._recycle_pair()
        preview = self._delete_step('preview').get_json()
        self.assertEqual(len(preview['files']), 1)
        token = preview['token']
        self.assertEqual(self._delete_step('delete', token=token, word='eliminar').status_code, 400)
        token = self._delete_step('warn', token=token).get_json()['token']
        self.assertEqual(self._delete_step('delete', token=token, word='ELIMINAR').status_code, 400)
        self.assertTrue((self.local_root / 'candidate.jpg').exists())
        result = self._delete_step('delete', token=token, word='eliminar').get_json()
        self.assertEqual(result, {'deleted': 1})
        self.assertFalse((self.local_root / 'candidate.jpg').exists())
        self.assertEqual((self.local_root / 'keep.jpg').read_bytes(), b'same-content')
        with self.app.app_context():
            self.assertEqual(MultimediaFile.query.filter_by(status='indexed').count(), 1)

    def test_delete_multiple_folders_and_filtered_scope(self):
        self._recycle_pair()
        other = self._record(self.nas_root, 'other.jpg')
        self._save_decision(hashlib.sha256(b'same-content').hexdigest(), other, 'candidate')
        files = self._delete_step('preview').get_json()['files']
        self.assertEqual(len({f['folder'] for f in files}), 2)
        response = self.client.post('/photos/api/inventory/duplicate-review/delete?max_copies=2',
                                    headers={'Origin': 'http://localhost'}, json=dict(step='preview'))
        self.assertEqual(response.status_code, 400)

    @unittest.skipUnless(os.name == 'nt', 'Windows')
    def test_delete_changed_keep(self):
        self._recycle_pair()
        token = self._delete_step('preview').get_json()['token']
        token = self._delete_step('warn', token=token).get_json()['token']
        keep = self.local_root / 'keep.jpg'
        stamp = keep.stat().st_mtime_ns
        keep.write_bytes(b'fake-content')
        os.utime(keep, ns=(stamp, stamp))
        with self.assertLogs(self.app.logger, level='ERROR'):
            result = self._delete_step('delete', token=token, word='eliminar').get_json()
        self.assertEqual(result['deleted'], 0)
        self.assertTrue((self.local_root / 'candidate.jpg').exists())

    def test_delete_stale_selection(self):
        self._recycle_pair()
        preview = self._delete_step('preview').get_json()
        file = preview['files'][0]
        self._save_decision(file['digest'], file['id'], 'undecided')
        self.assertEqual(self._delete_step('warn', token=preview['token']).status_code, 400)
        self.assertTrue((self.local_root / 'candidate.jpg').exists())

    def _recycle_pair(self):
        digest = hashlib.sha256(b'same-content').hexdigest()
        keep = self._record(self.local_root, 'keep.jpg')
        candidate = self._record(self.local_root, 'candidate.jpg')
        self._save_decision(digest, keep, 'keep')
        self._save_decision(digest, candidate, 'candidate')
        path = os.path.normcase(str(self.local_root / 'candidate.jpg'))
        return f'/photos/api/recycle-candidates/{candidate}', dict(
            json=dict(path=path, sha256=digest, confirm=True),
            headers={'Origin': 'http://localhost'},
        )

    @patch('app.services.duplicate_recycle._recycle')
    @patch('app.services.duplicate_recycle._protect_copy')
    def test_recycle_candidate(self, protect, recycle):
        from app.models.multimedia import MultimediaMetadata
        url, params = self._recycle_pair()
        path = params['json']['path']
        with self.app.app_context():
            db.session.add(MultimediaMetadata(path=path, status='processed', profile_version=1,
                                              size_bytes=12, mtime_ns=1))
            db.session.commit()
        self.assertIn(b'/photos/recycle-candidates', self.client.get('/photos/hub').data)
        page = self.client.get('/photos/recycle-candidates')
        self.assertIn(b'candidate.jpg', page.data)
        self.assertNotIn(b'keep.jpg', page.data)
        self.assertEqual(self.client.post(url, json=params['json']).status_code, 403)
        self.assertEqual(self.client.post(url, **params).status_code, 200)
        recycle.assert_called_once()
        protect.assert_called_once()
        self.assertEqual(self._get_page().get_json()['total'], 0)
        self.assertNotIn(b'candidate.jpg', self.client.get('/photos/recycle-candidates').data)
        with self.app.app_context():
            self.assertEqual(MultimediaFile.query.filter_by(path=path).one().status, 'missing')
            self.assertEqual(MultimediaMetadata.query.filter_by(path=path).one().status, 'outdated')
        self.assertEqual(self.client.post(url, **params).status_code, 409)

    @patch('app.services.duplicate_recycle._recycle', side_effect=OSError('cancelled'))
    @patch('app.services.duplicate_recycle._protect_copy')
    def test_recycle_failure_and_changed_survivor(self, protect, recycle):
        url, params = self._recycle_pair()
        with self.assertLogs(self.app.logger, level='ERROR'):
            self.assertEqual(self.client.post(url, **params).status_code, 503)
        self.assertEqual(self._get_page().get_json()['total'], 1)
        survivor = self.local_root / 'keep.jpg'
        before = survivor.stat()
        survivor.write_bytes(b'fake-content')
        os.utime(survivor, ns=(before.st_atime_ns, before.st_mtime_ns))
        self.assertEqual(self.client.post(url, **params).status_code, 409)
        recycle.assert_called_once()

    def test_exact_hash_groups_include_cross_location_copies_only(self):
        self._record(self.local_root, 'same.jpg')
        self._record(self.nas_root, 'renamed.jpg')
        self._record(self.local_root, 'same.jpg.copy', b'different')
        self._record(self.local_root, 'pending.jpg', status='pending')
        self._record(self.local_root, 'error.jpg', status='error')
        self._record(self.local_root, 'empty-hash-1.jpg', sha256='')
        self._record(self.local_root, 'empty-hash-2.jpg', sha256='')
        self._record(self.local_root, 'invalid-hash-1.jpg', sha256='not-a-hash')
        self._record(self.local_root, 'invalid-hash-2.jpg', sha256='not-a-hash')

        response = self._get_page()
        self.assertEqual(response.status_code, 200)
        body = response.get_json()
        self.assertEqual(body['summary']['group_count'], 1)
        self.assertEqual(body['groups'][0]['file_count'], 2)
        details = self._get_group_files(body['groups'][0]['sha256']).get_json()
        self.assertEqual(
            {file['filename'] for file in details['files']},
            {'same.jpg', 'renamed.jpg'},
        )
        paths = {
            file['path']
            for file in details['files']
        }
        self.assertIn(
            os.path.normcase(str(self.local_root / 'same.jpg')),
            paths,
        )

    def test_duplicate_review_page_is_reachable_from_inventory(self):
        response = self.client.get('/photos/inventory/duplicates')
        self.assertEqual(response.status_code, 200)
        self.assertIn(b'Duplicados exactos', response.data)
        self.assertIn(b'Grupos', response.data)

    def test_three_copies_report_extra_bytes_once(self):
        self._record(self.local_root, 'one.jpg', b'1234')
        self._record(self.local_root, 'two.jpg', b'1234')
        self._record(self.nas_root, 'three.jpg', b'1234')

        body = self._get_page().get_json()
        self.assertEqual(body['summary']['file_count'], 3)
        self.assertEqual(body['summary']['recoverable_bytes'], 8)
        self.assertEqual(body['groups'][0]['recoverable_bytes'], 8)
        digest = hashlib.sha256(b'1234').hexdigest()
        details = self._get_group_files(digest, page=1, per_page=1).get_json()
        self.assertEqual(details['total'], 3)
        self.assertEqual(len(details['files']), 1)

    def test_review_persists_and_group_is_counted_reviewed(self):
        first = self._record(self.local_root, 'keep.jpg')
        second = self._record(self.nas_root, 'candidate.jpg')
        digest = hashlib.sha256(b'same-content').hexdigest()

        response = self._save_decision(digest, first, 'keep')
        self.assertEqual(response.status_code, 200)
        response = self._save_decision(digest, second, 'candidate')
        self.assertEqual(response.status_code, 200)
        body = self._get_page().get_json()
        self.assertEqual(body['summary']['reviewed_groups'], 1)
        self.assertEqual(body['summary']['pending_groups'], 0)
        details = self._get_group_files(digest).get_json()
        decisions = {
            item['id']: item['decision']
            for item in details['files']
        }
        self.assertEqual(decisions, {first: 'keep', second: 'candidate'})

    def test_candidate_requires_a_keep_and_switching_keep_is_exclusive(self):
        first = self._record(self.local_root, 'one.jpg')
        second = self._record(self.local_root, 'two.jpg')
        digest = hashlib.sha256(b'same-content').hexdigest()
        with self.app.app_context():
            with self.assertRaises(DuplicateReviewError):
                save_file_decision(self.app.config, digest, first, 'candidate')
        self.assertEqual(self._save_decision(digest, first, 'keep').status_code, 200)
        self.assertEqual(self._save_decision(digest, second, 'keep').status_code, 200)
        states = self._get_group_files(digest).get_json()['files']
        self.assertEqual(
            [file['decision'] for file in states].count('keep'),
            1,
        )

    def test_review_filter_and_decisions_are_bound_to_group_members(self):
        first = self._record(self.local_root, 'one.jpg')
        second = self._record(self.local_root, 'two.jpg')
        digest = hashlib.sha256(b'same-content').hexdigest()
        self._save_decision(digest, first, 'keep')
        self._save_decision(digest, second, 'candidate')
        self.assertEqual(self._get_page(review='reviewed').get_json()['total'], 1)
        self.assertEqual(self._get_page(review='pending').get_json()['total'], 0)
        invalid = self.client.put(
            '/photos/api/inventory/duplicate-review/' + digest,
            json={'file_id': first, 'state': 'invalid'},
        )
        self.assertEqual(invalid.status_code, 400)

    def test_inventory_hash_change_invalidates_saved_review(self):
        file_id = self._record(self.local_root, 'changing.bin', b'old')
        self._record(self.local_root, 'copy.bin', b'old')
        digest = hashlib.sha256(b'old').hexdigest()
        self._save_decision(digest, file_id, 'keep')
        self._save_decision(digest, 2, 'candidate')

        source = self.local_root / 'changing.bin'
        source.write_bytes(b'changed content')
        from app.services.multimedia_indexer import _index_file
        with self.app.app_context():
            result = _index_file(
                source,
                'video',
                'test-scan',
                lambda: None,
                verification_job_id=1,
            )
            db.session.commit()
            self.assertEqual(result, 'processed')
            decision = db.session.get(MultimediaDuplicateReview, file_id)
            self.assertEqual(decision.sha256, digest)
            self.assertNotEqual(decision.sha256, db.session.get(MultimediaFile, file_id).sha256)

    def test_metadata_change_preserves_decision_when_hash_is_unchanged(self):
        file_id = self._record(self.local_root, 'touch.bin', b'same-bytes')
        self._record(self.local_root, 'copy.bin', b'same-bytes')
        digest = hashlib.sha256(b'same-bytes').hexdigest()
        self._save_decision(digest, file_id, 'keep')

        source = self.local_root / 'touch.bin'
        previous = source.stat()
        os.utime(
            source,
            ns=(previous.st_atime_ns, previous.st_mtime_ns + 2_000_000_000),
        )
        from app.services.multimedia_indexer import _index_file
        with self.app.app_context():
            _index_file(source, 'video', 'test-scan', lambda: None, verification_job_id=1)
            db.session.commit()
            self.assertEqual(db.session.get(MultimediaDuplicateReview, file_id).decision, 'keep')

    def test_scan_marks_missing_files_and_preserves_their_decisions(self):
        file_id = self._record(self.local_root, 'missing.bin', b'missing')
        self._record(self.local_root, 'copy.bin', b'missing')
        digest = hashlib.sha256(b'missing').hexdigest()
        self._save_decision(digest, file_id, 'keep')

        from app.services.multimedia_indexer import _mark_missing
        with self.app.app_context():
            _mark_missing(
                os.path.normcase(os.path.normpath(str(self.local_root))),
                'new-scan-token',
            )
            db.session.commit()
            record = db.session.get(MultimediaFile, file_id)
            self.assertEqual(record.status, 'missing')
            self.assertEqual(db.session.get(MultimediaDuplicateReview, file_id).decision, 'keep')
        self.assertEqual(self._get_page().get_json()['total'], 0)

    def test_thumbnail_cache_reuses_preview_without_touching_original(self):
        image_path = self.local_root / 'photo.jpg'
        Image.new('RGB', (40, 30), 'navy').save(image_path)
        original_bytes = image_path.read_bytes()
        file_id = self._record(
            self.local_root,
            'photo.jpg',
            original_bytes,
            media_type='image',
        )
        original_stat = image_path.stat()
        with self.app.app_context():
            record = db.session.get(MultimediaFile, file_id)
            record.size_bytes = original_stat.st_size
            record.mtime_ns = original_stat.st_mtime_ns
            db.session.commit()
        with self.app.app_context():
            first = get_thumbnail_path(self.app.config, file_id)
            second = get_thumbnail_path(self.app.config, file_id)
        self.assertEqual(first, second)
        self.assertTrue(first.is_file())
        response = self.client.get(
            '/photos/api/inventory/duplicate-review/{}/thumbnail'.format(file_id)
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.mimetype, 'image/jpeg')
        response.close()
        self.assertEqual(image_path.read_bytes(), original_bytes)
        self.assertEqual(image_path.stat().st_mtime_ns, original_stat.st_mtime_ns)

    def test_identical_copies_share_oriented_preview_and_open_separate_folders(self):
        source = self.local_root / 'large.jpg'
        exif = Image.Exif()
        exif[274] = 6
        Image.new('RGB', (3968, 2240), 'blue').save(source, exif=exif)
        content = source.read_bytes()
        first = self._record(self.local_root, 'large.jpg', content)
        second = self._record(self.nas_root, 'copy.jpg', content)
        with self.app.app_context():
            preview = get_thumbnail_path(self.app.config, first)
            with patch('app.services.duplicate_review.Image.open', side_effect=AssertionError):
                self.assertEqual(preview, get_thumbnail_path(self.app.config, second))
            with Image.open(preview) as thumbnail:
                self.assertEqual(thumbnail.height, 240)
                self.assertLess(thumbnail.width, thumbnail.height)
        url = '/photos/api/inventory/duplicate-review/{}/open-folder'
        with patch('app.routes.photos.os.startfile', create=True) as launch:
            for ident, parent in ((first, self.local_root), (second, self.nas_root)):
                response = self.client.post(url.format(ident), json={'path': 'ignored'})
                self.assertEqual(response.status_code, 200)
                self.assertEqual(Path(launch.call_args.args[0]), parent)
            self.assertEqual(self.client.post(url.format(first), json={},
                headers={'Origin': 'https://other.invalid'}).status_code, 403)
            self.assertEqual(self.client.post(url.format(first), json={},
                environ_overrides={'REMOTE_ADDR': '192.0.2.1'}).status_code, 403)
            self.assertEqual(launch.call_count, 2)

    def test_thumbnail_cache_key_changes_after_reindexing_modified_image(self):
        image_path = self.local_root / 'changing.jpg'
        Image.new('RGB', (32, 24), 'red').save(image_path)
        file_id = self._record(
            self.local_root,
            'changing.jpg',
            image_path.read_bytes(),
            media_type='image',
        )
        with self.app.app_context():
            old_preview = get_thumbnail_path(self.app.config, file_id)
        Image.new('RGB', (32, 24), 'green').save(image_path)
        from app.services.multimedia_indexer import _index_file
        with self.app.app_context():
            _index_file(image_path, 'image', 'new-scan', lambda: None, verification_job_id=1)
            db.session.commit()
            new_preview = get_thumbnail_path(self.app.config, file_id)
        self.assertNotEqual(old_preview, new_preview)
        self.assertNotEqual(old_preview.read_bytes(), new_preview.read_bytes())

    def test_corrupt_image_and_missing_original_are_reported(self):
        corrupt_id = self._record(self.local_root, 'corrupt.jpg', b'not an image')
        missing_id = self._record(self.local_root, 'missing.png', b'not an image')
        (self.local_root / 'missing.png').unlink()
        with self.app.app_context():
            with self.assertRaises(ValueError):
                get_thumbnail_path(self.app.config, corrupt_id)
            with self.assertRaises(FileNotFoundError):
                get_thumbnail_path(self.app.config, missing_id)

    def test_thumbnail_endpoint_cannot_read_a_path_outside_allowed_roots(self):
        outside = self.temp_path / 'outside.jpg'
        outside.write_bytes(b'image bytes')
        stat = outside.stat()
        with self.app.app_context():
            record = MultimediaFile(
                path=str(outside),
                folder_path=str(outside.parent),
                filename=outside.name,
                extension='.jpg',
                media_type='image',
                size_bytes=stat.st_size,
                mtime_ns=stat.st_mtime_ns,
                sha256=hashlib.sha256(outside.read_bytes()).hexdigest(),
                status='indexed',
            )
            db.session.add(record)
            db.session.commit()
            file_id = record.id
        response = self.client.get(
            '/photos/api/inventory/duplicate-review/{}/thumbnail'.format(file_id)
        )
        self.assertEqual(response.status_code, 403)

    def test_video_thumbnail_is_explicitly_unsupported(self):
        file_id = self._record(
            self.local_root,
            'video.mp4',
            b'video-data',
            media_type='video',
        )
        response = self.client.get(
            '/photos/api/inventory/duplicate-review/{}/thumbnail'.format(file_id)
        )
        self.assertEqual(response.status_code, 415)

    def test_pagination_and_location_filters_work_without_mixing_groups(self):
        self._record(self.local_root, 'a1.jpg', b'group-a')
        self._record(self.nas_root, 'a2.jpg', b'group-a')
        self._record(self.local_root, 'b1.jpg', b'group-b')
        self._record(self.nas_root, 'b2.jpg', b'group-b')
        self._record(self.local_root, 'c1.jpg', b'group-c')
        self._record(self.nas_root, 'c2.jpg', b'group-c')
        network = lambda path: 'nas_fake' in path.lower()
        with patch('app.services.duplicate_review._is_network_path', side_effect=network):
            first_page = self._get_page(page=1, per_page=1).get_json()
            second_page = self._get_page(page=2, per_page=1).get_json()
            nas_page = self._get_page(location='nas').get_json()
            local_page = self._get_page(location='local').get_json()
            nas_files = self._get_group_files(
                nas_page['groups'][0]['sha256']
            ).get_json()['files']
        self.assertEqual(first_page['total'], 3)
        self.assertEqual(len(first_page['groups']), 1)
        self.assertNotEqual(
            first_page['groups'][0]['sha256'],
            second_page['groups'][0]['sha256'],
        )
        self.assertEqual(nas_page['total'], 3)
        self.assertEqual(local_page['total'], 3)
        self.assertIn('nas', [file['location'] for file in nas_files])

    def test_copy_count_and_recoverable_size_filters(self):
        self._record(self.local_root, 'small-1.jpg', b'1234')
        self._record(self.local_root, 'small-2.jpg', b'1234')
        self._record(self.local_root, 'large-1.jpg', b'123456')
        self._record(self.local_root, 'large-2.jpg', b'123456')
        self._record(self.local_root, 'large-3.jpg', b'123456')

        two_copies = self._get_page(
            min_copies=2,
            max_copies=2,
        ).get_json()
        large_saving = self._get_page(
            min_size=12,
            max_size=12,
        ).get_json()
        invalid_range = self._get_page(
            min_copies=4,
            max_copies=3,
        )
        self.assertEqual(two_copies['total'], 1)
        self.assertEqual(two_copies['groups'][0]['file_count'], 2)
        self.assertEqual(large_saving['total'], 1)
        self.assertEqual(large_saving['groups'][0]['recoverable_bytes'], 12)
        self.assertEqual(invalid_range.status_code, 400)

    def test_unavailable_network_root_does_not_block_local_results(self):
        self._record(self.local_root, 'local-a.jpg', b'same')
        self._record(self.nas_root, 'network-copy.jpg', b'same')
        from app.services import duplicate_review
        started = time.monotonic()
        release_probe = threading.Event()

        def delayed_probe(normalized, root):
            release_probe.wait(1)

        with patch.object(
            duplicate_review,
            '_probe_root',
            side_effect=delayed_probe,
        ):
            response = self._get_page()
            release_probe.set()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()['summary']['group_count'], 1)
        self.assertLess(time.monotonic() - started, 0.5)

    def test_disconnected_location_remains_in_group_and_is_reported_unavailable(self):
        self._record(self.local_root, 'local-copy.jpg', b'same')
        nas_id = self._record(self.nas_root, 'nas-copy.jpg', b'same')
        digest = hashlib.sha256(b'same').hexdigest()
        offline = self.temp_path / 'nas_offline'
        self.nas_root.rename(offline)

        from app.services import duplicate_review
        first = self._get_group_files(digest).get_json()
        deadline = time.monotonic() + 1
        state = next(file for file in first['files'] if file['id'] == nas_id)['availability']
        while state == 'checking' and time.monotonic() < deadline:
            time.sleep(0.02)
            details = self._get_group_files(digest).get_json()
            state = next(
                file for file in details['files'] if file['id'] == nas_id
            )['availability']
        self.assertEqual(state, 'unavailable')
        self.assertEqual(first['file_count'], 2)

    def test_same_visual_fingerprint_does_not_create_sha_group(self):
        self._record(
            self.local_root,
            'visual-one.jpg',
            b'first',
            visual_phash='0' * 16,
            visual_dhash='0' * 16,
            visual_status='indexed',
        )
        self._record(
            self.local_root,
            'visual-two.jpg',
            b'second',
            visual_phash='0' * 16,
            visual_dhash='0' * 16,
            visual_status='indexed',
        )
        body = self._get_page().get_json()
        self.assertEqual(body['summary']['group_count'], 0)
        self.assertEqual(body['groups'], [])

    def test_visual_recommendation_uses_provenance_then_resolution_and_size(self):
        files = [
            {'id': 1, 'trusted_original': False, 'width': 100, 'height': 100, 'size_bytes': 200},
            {'id': 2, 'trusted_original': True, 'width': 10, 'height': 10, 'size_bytes': 20},
        ]
        self.assertEqual(
            recommend_visual_keep(files),
            {'file_id': 2, 'reason': 'trusted_original'},
        )
        files[1]['trusted_original'] = False
        self.assertEqual(
            recommend_visual_keep(files),
            {'file_id': 1, 'reason': 'higher_resolution'},
        )
        self.assertEqual(
            recommend_visual_keep([
                {'id': 3, 'width': 100, 'height': 100, 'size_bytes': 100},
                {'id': 4, 'width': 100, 'height': 100, 'size_bytes': 100},
            ]),
            {'file_id': None, 'reason': 'tie'},
        )
        self.assertEqual(
            recommend_visual_keep([
                {'id': 5, 'width': 100, 'height': 100, 'size_bytes': 100},
                {'id': 6, 'width': 100, 'height': 100, 'size_bytes': 200},
            ]),
            {'file_id': 6, 'reason': 'larger_size'},
        )
        self.assertEqual(
            recommend_visual_keep([
                {'id': 7, 'size_bytes': 100},
                {'id': 8, 'width': 100, 'height': 100, 'size_bytes': 200},
            ]),
            {'file_id': None, 'reason': 'insufficient_information'},
        )

    def test_summary_has_no_duplicate_savings_across_multiple_groups(self):
        self._record(self.local_root, 'a1.jpg', b'aaaa')
        self._record(self.local_root, 'a2.jpg', b'aaaa')
        self._record(self.local_root, 'b1.jpg', b'bbbbbb')
        self._record(self.local_root, 'b2.jpg', b'bbbbbb')
        body = self._get_page().get_json()
        self.assertEqual(body['summary']['group_count'], 2)
        self.assertEqual(body['summary']['recoverable_bytes'], 10)

    def test_migration_is_idempotent(self):
        from migrations.add_duplicate_review import upgrade
        with self.app.app_context():
            upgrade(db.engine)
            upgrade(db.engine)
            from sqlalchemy import inspect
            self.assertTrue(inspect(db.engine).has_table('multimedia_duplicate_review'))


if __name__ == '__main__':
    unittest.main()
