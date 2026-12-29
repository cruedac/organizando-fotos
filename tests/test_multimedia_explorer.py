import json
import os
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

from flask import Flask
from sqlalchemy import event

from app import db
from app.models.multimedia import (
    MultimediaDiscoveredFile, MultimediaDiscoveryJob, MultimediaDuplicateReview,
    MultimediaFile, MultimediaFolder, MultimediaMetadata, MultimediaRoot,
)
from app.routes.photos import bp
from app.services.multimedia_metadata import PROFILE_VERSION


class MultimediaExplorerTests(unittest.TestCase):
    HEAD = '/photos/api/explorer'
    DIGEST = 'a' * 64

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.app = Flask(__name__)
        self.app.config.update(
            TESTING=True, SECRET_KEY='explorer-tests', VISUAL_HASH_VERSION=1,
            SQLALCHEMY_DATABASE_URI='sqlite:///' + (Path(temp.name) / 'explorer.db').as_posix(),
        )
        db.init_app(self.app)
        self.app.register_blueprint(bp)
        self.client = self.app.test_client()
        with self.app.app_context():
            db.create_all()
            self.engine = db.engine
            root, base = self.root('offline', '/offline', 1)
            self.root_id, self.base_id = root.id, base.id
            child = self.folder(root, base, '/offline/sub')
            self.child_id = child.id
            self.folder(root, base, '/offline/other-sub')
            self.folder(root, child, '/offline/sub/deep')
            image = self.entry(base, 'same.jpg')
            other_image = self.entry(child, 'same.jpg')
            self.image_id, self.other_image_id = image.id, other_image.id
            self.other_id = self.entry(base, 'note%_.txt', kind=None, size=1).id
            self.pending_id = self.entry(child, 'pending.mp4', kind='video', size=3).id
            self.indexed(image, with_metadata=True)
            self.indexed(other_image)
            root.candidate_generation = 2
            _, candidate = self.root_generation(root, '/offline', 2, status='running')
            self.candidate_file_id = self.entry(candidate, 'candidate.jpg').id
            self.candidate_folder_id = candidate.id
            self.root('without-active', '/unavailable', None)
            db.session.commit()
        self.addCleanup(self.engine.dispose)

    def root_generation(self, root, path, generation, status):
        job = MultimediaDiscoveryJob(
            root_id=root.id, generation=generation, scan_token=f'{root.id}-{generation}',
            status=status, file_manifest_version=1, folders_total=1, folders_processed=1,
            finished_at=datetime(2026, 12, generation),
        )
        base = MultimediaFolder(
            root_id=root.id, discovery_generation=generation,
            path=path, name=path.rsplit('/', 1)[-1], discovery_status='completed',
        )
        db.session.add_all((job, base))
        db.session.flush()
        return job, base

    def root(self, label, path, generation):
        root = MultimediaRoot(
            root_path=path, label=label, active_generation=generation, availability_status='offline',
        )
        db.session.add(root)
        db.session.flush()
        base = self.root_generation(root, path, generation, 'completed')[1] if generation else None
        return root, base

    def folder(self, root, parent, path):
        row = MultimediaFolder(
            root_id=root.id, discovery_generation=parent.discovery_generation,
            parent_id=parent.id, path=path, relative_path=path.removeprefix(root.root_path + '/'),
            name=path.rsplit('/', 1)[-1], discovery_status='completed',
        )
        parent.direct_subfolder_count += 1
        db.session.add(row)
        db.session.flush()
        return row

    def entry(self, folder, name, kind='image', size=20):
        row = MultimediaDiscoveredFile(
            root_id=folder.root_id, discovery_generation=folder.discovery_generation, folder_id=folder.id,
            path=f'{folder.path}/{name}', relative_path=f'{folder.relative_path}/{name}'.lstrip('/'),
            filename=name, extension=Path(name).suffix, size_bytes=size, mtime_ns=1_000_000_000,
            media_type=kind, attempt_token='fixture',
        )
        folder.direct_file_count += 1
        folder.direct_media_file_count += kind is not None
        db.session.add(row)
        db.session.flush()
        return row

    def test_scan_inventory_matches_promoted_paths_and_counts_direct_files(self):
        from app.models.database import PhotoScan, PhotoScanSummary

        with self.app.app_context():
            summary = PhotoScanSummary(path='/offline/', directory='/offline')
            windows = PhotoScanSummary(path='F:/Fotos/Álbum/', directory='F:/Fotos/Álbum/')
            self.root('windows', r'f:\fotos\álbum', 1)
            parent = PhotoScanSummary(path='F:/Fotos', directory='F:/Fotos')
            sibling = PhotoScanSummary(path='F:/Foto', directory='F:/Foto')
            db.session.add_all([summary, windows, parent, sibling])
            db.session.flush()
            scans = [PhotoScan(path=path, photos_scan_summary=summary.id)
                     for path in ('/offline', '/offline/sub', '/offline/sub/deep', '/offline/sub2')]
            db.session.add_all(scans)
            db.session.commit()
            ident, windows_id = summary.id, windows.id
            parent_id, sibling_id = parent.id, sibling.id
            keys = [str(scan.id) for scan in scans]
        summaries = self.get('/scan-inventory')
        self.assertEqual(summaries[str(windows_id)]['files'], 0)
        self.assertTrue(summaries[str(parent_id)]['partial'])
        self.assertIsNone(summaries[str(sibling_id)])
        total = summaries[str(ident)]
        self.assertEqual(self.get('/scan-inventory', only_id=ident), {str(ident): total})
        self.assertEqual(total['folder_id'], self.base_id)
        self.assertEqual(total['root_id'], self.root_id)
        self.assertNotIn('folder_id', summaries[str(parent_id)])
        self.assertEqual((total['files'], total['media'], total['sha'], total['exif']), (4, 3, 2, 1))
        self.assertEqual((total['images'], total['visual']), (2, 2))
        rows = self.get('/scan-inventory', summary_id=ident)
        self.assertEqual(rows[keys[0]]['files'], 2)
        self.assertEqual(rows[keys[1]]['sha'], 1)
        self.assertEqual(rows[keys[2]]['files'], 0)
        self.assertIsNone(rows[keys[3]])

    def test_duplicate_reference_keeps_external_copies_and_filters_unrelated_groups(self):
        from app.models.database import PhotoScan, PhotoScanSummary

        base = os.path.normcase(os.path.abspath('duplicate-reference'))
        selected = os.path.join(base, 'album')
        with self.app.app_context():
            root, parent = self.root('scoped', base, 1)
            child = self.folder(root, parent, selected)
            sibling = self.folder(root, parent, selected + '2')
            nested = self.folder(root, child, os.path.join(selected, 'nested'))
            _, external = self.root('external', base + '-other', 1)
            for folder, name, digest in (
                (nested, 'reference.jpg', 'b'), (external, 'external.jpg', 'b'),
                (sibling, 'other.jpg', 'c'), (parent, 'another.jpg', 'c'),
            ):
                entry = self.entry(folder, name)
                entry.path = os.path.join(folder.path, name)
                indexed = self.indexed(entry)
                indexed.sha256 = digest * 64
                indexed.folder_path = folder.path
            summary = PhotoScanSummary(path=selected, directory=selected)
            db.session.add(summary)
            db.session.flush()
            scan = PhotoScan(path=selected, photos_scan_summary=summary.id)
            db.session.add(scan)
            db.session.commit()
            refs = [f'summary-{summary.id}', f'scan-{scan.id}', f'folder-{child.id}']
        url = '/photos/api/inventory/duplicate-review'
        for ref in refs:
            response = self.client.get(url, query_string={'reference': ref})
            self.assertEqual(response.status_code, 200)
            data = response.get_json()
            self.assertEqual(data['coverage']['sha'], 1)
            self.assertEqual(data['summary']['group_count'], 1)
            self.assertEqual([g['sha256'] for g in data['groups']], ['b' * 64])
        group = self.client.get(url + '/' + 'b' * 64, query_string={'reference': refs[0]}).get_json()
        self.assertEqual([f['in_reference'] for f in group['files']], [True, False])
        second = self.client.get(url + '/' + 'b' * 64, query_string={
            'reference': refs[1], 'per_page': 1, 'page': 2,
        }).get_json()
        self.assertEqual([f['filename'] for f in second['files']], ['external.jpg'])
        self.assertEqual(self.client.get(url, query_string={'reference': 'invalid'}).status_code, 400)
        params = {'reference': refs[0]}
        action = {'target': 'reference'}
        self.assertEqual(self.client.put(url, json=action).status_code, 400)
        filtered = self.client.put(url, query_string={**params, 'min_copies': 3}, json=action)
        self.assertEqual(filtered.get_json()['marked'], 0)
        saved = self.client.put(url, query_string=params, json=action)
        self.assertEqual(saved.get_json(), {'marked': 1, 'kept': 1, 'skipped': 0})
        reverse = self.client.put(url, query_string=params, json={'target': 'other'})
        self.assertEqual(reverse.get_json()['skipped'], 1)
        group = self.client.get(url + '/' + 'b' * 64, query_string=params).get_json()
        self.assertEqual([f['decision'] for f in group['files']], ['candidate', 'keep'])
        with self.app.app_context():
            MultimediaFile.query.filter_by(filename='external.jpg').one().mtime_ns += 1
            db.session.commit()
        self.assertEqual(self.client.get(url, query_string={'reference': refs[0]}).get_json()['total'], 0)

    def test_mark_other_locations_across_pages(self):
        base = os.path.normcase(os.path.abspath('duplicate-selection'))
        with self.app.app_context():
            root, parent = self.root('selection', base, 1)
            child = self.folder(root, parent, os.path.join(base, 'album'))
            for digest, folders in [('e', [child, parent, parent]), ('b', [child, parent]),
                                    ('c', [child, child, parent]), ('d', [child, child])]:
                for index, folder in enumerate(folders):
                    name = f'{digest}{index}.jpg'
                    entry = self.entry(folder, name)
                    entry.path = os.path.join(folder.path, name)
                    indexed = self.indexed(entry)
                    indexed.sha256 = digest * 64
                    indexed.folder_path = folder.path
            db.session.commit()
            params = {'reference': f'folder-{child.id}', 'per_page': 1}
        url = '/photos/api/inventory/duplicate-review'
        saved = self.client.put(url, query_string=params, json={'target': 'other'})
        self.assertEqual(saved.get_json(), {'marked': 3, 'kept': 2, 'skipped': 2})
        with self.app.app_context():
            self.assertEqual(MultimediaDuplicateReview.query.filter(
                MultimediaDuplicateReview.sha256 != self.DIGEST
            ).count(), 5)

    def test_gallery_serves_only_current_images_and_preserves_original(self):
        from io import BytesIO
        from PIL import Image

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'photo.jpg'
            Image.new('RGB', (1200, 800), 'navy').save(path)
            original = path.read_bytes()
            with self.app.app_context():
                root, folder = self.root('gallery', directory, 1)
                entry = self.entry(folder, path.name, size=len(original))
                entry.path = str(path)
                entry.mtime_ns = path.stat().st_mtime_ns
                self.entry(folder, 'clip.mp4', kind='video')
                db.session.commit()
                scope = dict(root_id=root.id, generation=1)
                items = self.get('/files', folder_id=folder.id, type='image', **scope)['items']
                self.assertEqual([item['name'] for item in items], [path.name])
                url = self.HEAD + f'/files/{entry.id}/'
            preview = self.client.get(url + 'thumbnail', query_string=scope)
            self.assertEqual(preview.status_code, 200)
            with Image.open(BytesIO(preview.data)) as thumb:
                self.assertEqual(thumb.width, 320)
            preview.close()
            with self.client.get(url + 'original', query_string=scope) as response:
                self.assertEqual(response.data, original)
            self.assertEqual(self.client.get(url + 'original', query_string=dict(scope, generation=2)).status_code, 409)
            path.write_bytes(b'changed')
            self.assertEqual(self.client.get(url + 'thumbnail', query_string=scope).status_code, 404)
            self.assertEqual(self.client.get(url + 'original', query_string=scope).status_code, 404)

    def test_gallery_renders_tiff_at_original_resolution(self):
        from PIL import Image
        from app.services.multimedia_explorer import render_original

        with tempfile.TemporaryDirectory() as directory, self.app.app_context():
            path = Path(directory) / 'photo.tiff'
            Image.new('RGB', (800, 600), 'navy').save(path)
            with Image.open(render_original(path)) as rendered:
                self.assertEqual(rendered.size, (800, 600))
                self.assertEqual(rendered.format, 'PNG')

    def test_inventory_changes(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            (path / 'new').mkdir()
            (path / 'new' / 'old.jpg').write_bytes(b'photo')
            (path / 'changed.jpg').write_bytes(b'changed')
            (path / 'same.jpg').write_bytes(b'same')
            with self.app.app_context():
                root, base = self.root('changes', directory, 1)
                self.folder(root, base, str(path / 'gone'))
                self.entry(base, 'missing.jpg')
                self.entry(base, 'changed.jpg')
                same = self.entry(base, 'same.jpg', size=4)
                same.mtime_ns = (path / 'same.jpg').stat().st_mtime_ns
                url = f'{self.HEAD}/folders/{base.id}/changes'
                db.session.commit()
            def read_changes(query=''):
                return json.loads(self.client.get(url + query).data.splitlines()[-1])

            changes = read_changes()['changes']
            self.assertEqual(changes['modified']['paths'], ['changed.jpg'])
            self.assertEqual(changes['new_files']['paths'], [os.path.join('new', 'old.jpg')])
            self.assertEqual(changes['new_folders']['paths'], ['new'])
            self.assertEqual(changes['missing_files']['paths'], ['missing.jpg'])
            self.assertEqual(changes['missing_folders']['paths'], ['gone'])
            self.assertEqual(read_changes('?descendants=0')['changes']['new_files']['count'], 0)
        self.assertIn('error', read_changes())

    def indexed(self, entry, with_metadata=False):
        row = MultimediaFile(
            path=entry.path, folder_path=Path(entry.path).parent.as_posix(), filename=entry.filename,
            extension=entry.extension, media_type=entry.media_type, size_bytes=entry.size_bytes,
            mtime_ns=entry.mtime_ns, sha256=self.DIGEST, visual_status='indexed',
            visual_signature=f'{entry.size_bytes}:{entry.mtime_ns}:None:1:2',
            visual_algorithm_version=1, visual_phash='0' * 16, visual_dhash='1' * 16,
        )
        db.session.add(row)
        db.session.flush()
        if with_metadata:
            db.session.add_all((
                MultimediaMetadata(
                    path=entry.path, origin='embedded', status='processed',
                    profile_version=PROFILE_VERSION, size_bytes=entry.size_bytes, mtime_ns=entry.mtime_ns,
                    sha256=self.DIGEST, width=320, height=240, latitude=0, longitude=0,
                    captured_at=datetime(2020, 1, 2), camera_make='Example',
                    payload={'warning_count': 1},
                ),
                MultimediaDuplicateReview(file_id=row.id, sha256=self.DIGEST, decision='keep'),
            ))

        return row

    def get(self, endpoint, expected=200, **query):
        response = self.client.get(self.HEAD + endpoint, query_string=query)
        self.assertEqual(response.status_code, expected, response.get_data(as_text=True))
        return response.get_json()

    def test_explorer_screen_is_linked_from_the_main_menu(self):
        from app.routes import main, maintenance, videos, racing

        self.app.template_folder = str(Path(__file__).resolve().parents[1] / 'app' / 'templates')
        for routes in (main, maintenance, videos, racing):
            self.app.register_blueprint(routes.bp)
        response = self.client.get('/photos/explorer')
        self.assertEqual(response.status_code, 200)
        page = response.get_data(as_text=True)
        self.assertIn('href="/photos/explorer" aria-current="page">Explorador multimedia', page)
        self.assertIn('data-roots-url="/photos/api/explorer/roots"', page)
        self.assertIn('id="explorer-breadcrumbs"', page)
        self.assertIn('js/multimedia_explorer.js', page)
        self.assertIn('id="explorer-update"', page)
        self.assertIn('data-url="/photos/api/inventory/discovery/jobs"', page)
        self.assertIn('data-detail="/photos/inventory/discovery/jobs/0"', page)
        self.assertIn('id="explorer-update-sha"', page)

    def test_inventory_progress(self):
        import json

        response = self.client.get(f'{self.HEAD}/folders/{self.base_id}/summary?inventory=1&stream=1')
        updates = [json.loads(line) for line in response.response]
        self.assertEqual(updates[0], dict(folders=4, files=4, media=3, processed=0))
        self.assertEqual(updates[-2]['processed'], 4)
        self.assertEqual(updates[-1]['accumulated']['files'], 4)

    def test_inventory_split_folder(self):
        from app.services.multimedia_explorer import folder_scope, inventory_coverage

        with self.app.app_context():
            folder, snapshot = folder_scope(self.base_id, self.root_id, 1)
            totals = inventory_coverage(folder, snapshot, page_size=1)['accumulated']
        self.assertEqual((totals['files'], totals['types']['image']), (4, 2))
        self.assertEqual(totals['coverage']['sha']['pending'], 1)
        self.assertEqual(totals['visual_applicable'], 2)
        self.assertEqual(totals['metadata_warnings'], 1)

    def test_offline_tree_coverage_and_no_filesystem(self):
        with patch.object(os, 'scandir', side_effect=AssertionError('scandir')), patch.object(
            os, 'walk', side_effect=AssertionError('walk'),
        ), patch.object(Path, 'stat', side_effect=AssertionError('stat')), patch.object(
            Path, 'open', side_effect=AssertionError('open'),
        ):
            roots = self.get('/roots')['items']
            subtree = self.get(f'/folders/{self.base_id}/children', limit=1)
            next_child = self.get(f'/folders/{self.base_id}/children', cursor=subtree['next_cursor'])
            summary = self.get(f'/folders/{self.base_id}/summary')
            inventory = self.get(f'/folders/{self.base_id}/summary', inventory=1)['accumulated']
            resolved = self.get('/folders/resolve', root_id=roots[0]['root_id'],
                                generation=roots[0]['generation'], relative_path='sub')
            self.assertEqual(resolved['id'], self.child_id)
            direct_inventory = self.get(f'/folders/{self.base_id}/summary', inventory=1, descendants=0)['accumulated']
            direct_images = self.get(f'/folders/{self.base_id}/summary', inventory='images', descendants=0)
            listing = self.get('/files', folder_id=self.base_id, descendants=1)['items']
        self.assertEqual([root['consultable'] for root in roots], [True, False])
        self.assertEqual(roots[0]['availability_status'], 'offline')
        self.assertEqual([subtree['items'][0]['name'], next_child['items'][0]['name']], ['other-sub', 'sub'])
        self.assertTrue(next_child['items'][0]['has_children'])
        self.assertEqual(summary['direct']['files'], 2)
        self.assertEqual(summary['accumulated']['files'], 4)
        self.assertEqual((summary['direct']['subfolders'], summary['accumulated']['subfolders']), (2, 3))
        self.assertEqual(summary['accumulated']['size_bytes'], 44)
        self.assertEqual(summary['accumulated']['coverage']['sha']['current'], 2)
        self.assertEqual(summary['accumulated']['coverage']['metadata']['pending'], 2)
        self.assertEqual(inventory['files'], 4)
        self.assertEqual((direct_inventory['files'], direct_inventory['subfolders']), (2, 0))
        self.assertEqual(direct_images['images'], 1)
        self.assertEqual(inventory['coverage']['sha']['current'], 2)
        self.assertEqual(inventory['coverage']['metadata']['pending'], 2)
        self.assertEqual(inventory['coverage']['visual']['current'], 2)
        self.assertEqual(inventory['coverage']['visual']['not_applicable'], 2)
        self.assertEqual(inventory['metadata_warnings'], 1)
        self.assertEqual(summary['direct']['types']['other'], 1)
        self.assertEqual({row['id'] for row in listing}, {
            self.image_id, self.other_image_id, self.other_id, self.pending_id,
        })
        self.assertTrue(all('payload' not in row for row in listing))
        self.assertEqual(self.get('/files', q='%_')['items'][0]['id'], self.other_id)
        self.assertEqual(self.get(f'/folders/{self.child_id}/summary')['breadcrumbs'][0]['id'], self.base_id)

    def test_detail_and_incompatible_observations(self):
        detail = self.get(f'/files/{self.image_id}')
        self.assertEqual(detail['sha']['digest'], self.DIGEST)
        self.assertEqual(detail['visual']['phash'], '0' * 16)
        self.assertEqual(detail['metadata']['camera_make'], 'Example')
        self.assertEqual(detail['metadata']['payload']['warning_count'], 1)
        self.assertEqual(detail['metadata']['warning_count'], 1)
        self.assertTrue(detail['has_gps'])
        self.assertEqual(detail['duplicates']['file_count'], 2)
        self.assertEqual(detail['duplicates']['decision'], 'keep')
        with self.app.app_context():
            MultimediaMetadata.query.one().sha256 = 'b' * 64
            MultimediaFile.query.filter_by(path='/offline/same.jpg').one().visual_signature = 'stale'
            db.session.commit()
        detail = self.get(f'/files/{self.image_id}')
        self.assertEqual(detail['metadata_state'], 'outdated')
        self.assertEqual(detail['visual_state'], 'outdated')
        self.assertIsNone(detail['metadata'])
        self.assertIsNone(detail['width'])
        self.assertFalse(detail['has_gps'])
        with self.app.app_context():
            metadata = MultimediaMetadata.query.one()
            metadata.sha256 = None
            metadata.status = 'no_metadata'
            db.session.commit()
        self.assertEqual(self.get('/files', metadata='no_metadata')['items'][0]['id'], self.image_id)

    def test_global_deduplication_conflicts_and_bounded_sql(self):
        with self.app.app_context():
            root, folder = self.root('overlap', '/offline/sub', 2)
            winner = self.entry(folder, 'same.jpg')
            winner_id = winner.id
            self.entry(folder, 'pending.mp4', kind='video', size=7)
            for number in range(25):
                self.entry(folder, f'item{number}.txt', kind=None)
            db.session.commit()
        steps = []
        def capture(_conn, _cursor, statement, *_args):
            steps.append(statement)
        event.listen(self.engine, 'before_cursor_execute', capture)
        try:
            self.get('/files', limit=1)
            small = len(steps)
            steps.clear()
            listing = self.get('/files', limit=50)['items']
            self.assertEqual(len(steps), small)
            self.assertLessEqual(small, 3)
            # The location column extracts a scalar in SQLite. Never fetch the whole JSON.
            for statement in steps:
                self.assertNotIn('payload', statement.replace('json_extract(multimedia_metadata.payload, ?)', ''))
        finally:
            event.remove(self.engine, 'before_cursor_execute', capture)
        by_path = {row['path']: row for row in listing}
        self.assertEqual(len(by_path), len(listing))
        self.assertEqual(by_path['/offline/sub/same.jpg']['id'], winner_id)
        self.assertTrue(by_path['/offline/sub/pending.mp4']['conflict'])
        self.assertEqual(self.get(f'/files/{self.image_id}')['duplicates']['file_count'], 2)
        with self.app.app_context():
            db.session.get(MultimediaDiscoveredFile, winner_id).size_bytes = 99
            db.session.commit()
        self.assertEqual(self.get(f'/files/{self.image_id}')['duplicates']['file_count'], 1)

    def test_cursor_order_and_scope_validation(self):
        first = self.get('/files', type='image', limit=1)
        scoped = self.get('/files', folder_id=self.base_id, limit=1)
        self.assertEqual(first['items'][0]['id'], self.image_id)
        second = self.get('/files', type='image', limit=1, cursor=first['next_cursor'])
        self.assertEqual(second['items'][0]['id'], self.other_image_id)
        self.get('/files', expected=400, sort='sha256 desc')
        self.get('/files', expected=400, cursor='bad-token')
        self.get('/files', expected=400, limit=101)
        self.get(f'/files/{2**63}', expected=404)
        self.get(f'/files/{self.image_id}', expected=404, folder_id=self.child_id)
        self.get(f'/files/{self.image_id}', expected=404, root_id=self.root_id + 1)
        self.get(f'/files/{self.candidate_file_id}', expected=409)
        self.get(f'/folders/{self.candidate_folder_id}/children', expected=409)
        with self.app.app_context():
            root = db.session.get(MultimediaRoot, self.root_id)
            root.active_generation = 2
            MultimediaDiscoveryJob.query.filter_by(root_id=root.id, generation=2).one().status = 'completed'
            db.session.delete(db.session.get(MultimediaFolder, self.base_id))
            db.session.commit()
        self.get('/files', expected=409, type='image', cursor=first['next_cursor'])
        self.get('/files', expected=409, folder_id=self.base_id, cursor=scoped['next_cursor'])
        self.get(f'/folders/{self.base_id}/summary', expected=409, root_id=self.root_id, generation=1)
