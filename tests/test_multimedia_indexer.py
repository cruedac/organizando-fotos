import hashlib
import os
import tempfile
import time
import unittest
from datetime import datetime, timedelta
from logging.handlers import RotatingFileHandler
from pathlib import Path
from unittest.mock import patch

from PIL import Image
from sqlalchemy import inspect, text

from app import create_app, db
from app.models.multimedia import (
    MultimediaDuplicateReview,
    MultimediaDiscoveryJob,
    MultimediaDiscoveredFile,
    MultimediaFile,
    MultimediaFolder,
    MultimediaIndexJob,
    MultimediaMetadata,
    MultimediaOperationLock,
    MultimediaRoot,
)
from app.services.multimedia_folder_discovery import (
    create_discovery_job,
    register_discovery_root,
    resume_discovery_job,
    run_discovery_job,
    stop_discovery_job,
)
from app.services.multimedia_discovery_sources import inventory_selection
from app.services.multimedia_indexer import (
    DiscoveryManifestError,
    calculate_sha256,
    create_index_job,
    get_duplicate_groups,
    _sha_entries,
    normalize_root,
    recover_expired_index_jobs,
    resume_index_job,
    run_index_job,
)
from app.services.multimedia_index_worker import start_index_process
from app.services.multimedia_operation_lock import release_operation_lock
from app.services.multimedia_worker_process import process_start_identity
from config import Config
from migrations.add_multimedia_inventory import upgrade
from migrations.add_multimedia_verification import upgrade as upgrade_verification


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
        with self.app.app_context():
            self.discovery_root_id = register_discovery_root(
                str(self.root),
                include_subfolders=True,
            ).id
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

    def discover(self, include_subfolders=None):
        with self.app.app_context():
            root = MultimediaRoot.query.get(self.discovery_root_id)
            if (
                include_subfolders is not None
                and root.include_subfolders != include_subfolders
            ):
                root.include_subfolders = include_subfolders
                db.session.commit()
            discovery = create_discovery_job(root.id)
            discovery_id = discovery.id
        run_discovery_job(self.app, discovery_id)
        with self.app.app_context():
            discovery = MultimediaDiscoveryJob.query.get(discovery_id)
            self.assertEqual(discovery.status, 'completed')
            self.assertEqual(discovery.file_manifest_version, 1)
            root_folder = MultimediaFolder.query.filter_by(
                root_id=discovery.root_id,
                discovery_generation=discovery.generation,
                parent_id=None,
            ).one()
            return {
                'root_id': discovery.root_id,
                'generation': discovery.generation,
                'folder_id': root_folder.id,
            }

    def create_job_from_source(self, source, force_rehash=False, root=None):
        with self.app.app_context():
            job = create_index_job(
                root or self.root.resolve(),
                force_rehash=force_rehash,
                discovery_root_id=source['root_id'],
                discovery_generation=source['generation'],
                discovery_folder_id=source['folder_id'],
            )
            return job.id

    def run_index_from_source(self, source, force_rehash=False, root=None):
        job_id = self.create_job_from_source(
            source,
            force_rehash=force_rehash,
            root=root,
        )
        run_index_job(self.app, job_id)
        with self.app.app_context():
            job = MultimediaIndexJob.query.get(job_id)
            return job_id, job.status, job.files_found, job.files_processed, job.files_skipped

    def run_index(self, force_rehash=False, include_subfolders=None):
        source = self.discover(include_subfolders=include_subfolders)
        return self.run_index_from_source(source, force_rehash=force_rehash)

    def test_inventory_selection_and_reuse_use_the_persistent_manifest(self):
        child = self.root / 'album'
        child.mkdir()
        (child / 'track.mp3').write_bytes(b'album')
        source = self.discover()
        with patch('os.scandir', side_effect=AssertionError('unexpected enumeration')):
            response = self.client.post(
                '/photos/api/inventory/discovery/folder-browser/select',
                json={'path': str(child / '..' / 'album')},
            )
            self.assertEqual(response.status_code, 200)
            selection = response.get_json()
            self.assertEqual(selection['active']['pending'], 1)
            self.assertEqual(selection['active']['generation'], source['generation'])
            scoped_source = dict(source, folder_id=selection['active']['folder_id'])
            self.assertEqual(self.run_index_from_source(scoped_source, root=child)[2:], (1, 1, 0))
            with self.app.app_context():
                self.assertEqual(inventory_selection(str(child))['active']['valid_sha256'], 1)
                self.assertIsNone(inventory_selection(str(self.temp_path))['active'])
                self.assertIsNone(inventory_selection(str(self.temp_path / 'media-old'))['active'])

    def test_nonrecursive_manifest_does_not_cover_children(self):
        child = self.root / 'album'
        child.mkdir()
        self.discover(include_subfolders=False)
        with self.app.app_context():
            self.assertFalse(inventory_selection(str(self.root))['active']['include_subfolders'])
            selection = inventory_selection(str(child))
            self.assertEqual(selection['registered_root_id'], self.discovery_root_id)
            self.assertIsNone(selection['active'])

    def test_reusing_an_older_manifest_does_not_mark_newer_inventory_missing(self):
        child = self.root / 'album'
        child.mkdir()
        original_root_id = self.discovery_root_id
        older_source = self.discover()
        (child / 'new.mp3').write_bytes(b'added after discovery')
        with self.app.app_context():
            self.discovery_root_id = register_discovery_root(str(child)).id
        newer_source = self.discover()
        self.assertEqual(self.run_index_from_source(newer_source, root=child)[2:], (1, 1, 0))
        self.discovery_root_id = original_root_id
        self.assertEqual(self.run_index_from_source(older_source)[2:], (0, 0, 0))
        with self.app.app_context():
            self.assertEqual(MultimediaFile.query.filter_by(filename='new.mp3').one().status, 'indexed')

    def test_subfolder_update_promotes_full_root_and_reuses_unchanged_hashes(self):
        child = self.root / 'album'
        child.mkdir()
        (child / 'old.mp3').write_bytes(b'old')
        (child / 'changed.mp3').write_bytes(b'old content')
        (self.root / 'keep.mp3').write_bytes(b'keep')
        self.run_index()
        (child / 'old.mp3').unlink()
        (child / 'changed.mp3').write_bytes(b'new and longer content')
        (child / 'new.mp3').write_bytes(b'new')
        with patch('app.routes.photos.start_discovery_process'):
            response = self.client.post('/photos/api/inventory/discovery/jobs', json={
                'root_id': self.discovery_root_id, 'path': str(child), 'operation': 'update',
            })
        self.assertEqual(response.status_code, 202)
        candidate = response.get_json()['job']
        with self.app.app_context():
            selection = inventory_selection(str(self.root))
            self.assertNotEqual(selection['active']['generation'], candidate['generation'])
            self.assertEqual(selection['candidate']['id'], candidate['id'])
        run_discovery_job(self.app, candidate['id'])
        with self.app.app_context():
            active = inventory_selection(str(self.root))['active']
            self.assertEqual(active['generation'], candidate['generation'])
            self.assertEqual((active['media_files'], active['valid_sha256'], active['pending']), (3, 1, 2))
            self.assertEqual(MultimediaFile.query.filter_by(filename='old.mp3').one().status, 'missing')
        source = dict(root_id=self.discovery_root_id, generation=active['generation'], folder_id=active['folder_id'])
        self.assertEqual(self.run_index_from_source(source)[2:], (3, 2, 1))

    def test_verification_persists_scope_and_skips_hash_checkpoint_after_resume(self):
        child = self.root / 'album'
        child.mkdir()
        (child / 'first.mp3').write_bytes(b'first')
        (child / 'second.mp3').write_bytes(b'second')
        self.run_index()
        with patch('app.routes.photos.start_discovery_process'):
            response = self.client.post('/photos/api/inventory/discovery/jobs', json={
                'root_id': self.discovery_root_id, 'path': str(child), 'operation': 'verify',
            })
        self.assertEqual(response.status_code, 202)
        discovery = response.get_json()['job']
        with self.app.app_context():
            stop_discovery_job(discovery['id'])
            selection = inventory_selection(str(child))
            self.assertTrue(selection['candidate']['resumable'])
            self.assertNotEqual(selection['active']['generation'], discovery['generation'])
            resumed = resume_discovery_job(discovery['id'])
            self.assertEqual(Path(resumed.verification_path), child)
        run_discovery_job(self.app, discovery['id'])
        completed = self.client.get('/photos/api/inventory/discovery/jobs/{}'.format(discovery['id']))
        verified = completed.get_json()['job']
        self.assertEqual(Path(verified['verification_path']), child)
        source = dict(
            root_id=self.discovery_root_id, generation=verified['generation'],
            folder_id=verified['verification_folder_id'],
        )
        job_id = self.create_job_from_source(source, force_rehash=True, root=child)
        def interrupt_after_one(*args, **kwargs):
            yield next(_sha_entries(*args, **kwargs))
            raise RuntimeError('interrupted after checkpoint')

        target = 'app.services.multimedia_indexer.calculate_sha256'
        with patch('app.services.multimedia_indexer._sha_entries', side_effect=interrupt_after_one):
            with patch(target, wraps=calculate_sha256) as first_attempt:
                run_index_job(self.app, job_id)
            self.assertEqual(first_attempt.call_count, 1)
        with self.app.app_context():
            job = db.session.get(MultimediaIndexJob, job_id)
            self.assertEqual(job.status, 'failed')
        self.assertEqual(self.run_index_from_source(source, root=child)[2:], (2, 0, 2))
        with self.app.app_context():
            self.assertTrue(resume_index_job(job_id).force_rehash)
        with patch(target, wraps=calculate_sha256) as second_attempt:
            run_index_job(self.app, job_id)
        self.assertEqual(second_attempt.call_count, 1)
        with self.app.app_context():
            job = db.session.get(MultimediaIndexJob, job_id)
            self.assertEqual((job.status, job.files_processed, job.files_skipped), ('completed', 2, 0))

    def test_verification_migration_updates_existing_tables_idempotently(self):
        with self.app.app_context():
            with db.engine.begin() as connection:
                connection.exec_driver_sql(
                    'ALTER TABLE multimedia_discovery_job DROP COLUMN verification_path'
                )
                connection.exec_driver_sql(
                    'ALTER TABLE multimedia_file DROP COLUMN last_verified_job_id'
                )
            upgrade_verification(db.engine)
            upgrade_verification(db.engine)
            schema = inspect(db.engine)
            for table, field in (
                ('multimedia_discovery_job', 'verification_path'),
                ('multimedia_file', 'last_verified_job_id'),
            ):
                columns = {column['name']: column for column in schema.get_columns(table)}
                self.assertTrue(columns[field]['nullable'])

    def test_only_one_inventory_job_can_be_active(self):
        source = self.discover()
        self.create_job_from_source(source)
        with self.assertRaises(RuntimeError):
            self.create_job_from_source(source)

    def test_jpeg_is_hashed_without_image_parsers_and_preserves_original(self):
        image_path = self.root / 'image.jpg'
        Image.new('RGB', (32, 18), 'purple').save(image_path)
        original_bytes = image_path.read_bytes()
        original_mtime = image_path.stat().st_mtime_ns
        expected_hash = hashlib.sha256(original_bytes).hexdigest()

        with patch('PIL.Image.open', side_effect=AssertionError('Pillow invoked')), patch(
            'rawpy.imread', side_effect=AssertionError('rawpy invoked'),
        ):
            job_id, status, found, processed, skipped = self.run_index()

        self.assertEqual(status, 'completed')
        self.assertEqual((found, processed, skipped), (1, 1, 0))
        with self.app.app_context():
            record = MultimediaFile.query.filter_by(path=os.path.normcase(
                os.path.normpath(str(image_path))
            )).one()
            self.assertEqual(record.sha256, expected_hash)
            self.assertEqual(record.status, 'indexed')
            self.assertEqual(MultimediaIndexJob.query.get(job_id).status, 'completed')
            self.assertEqual(MultimediaOperationLock.query.count(), 0)
        self.assertEqual(image_path.read_bytes(), original_bytes)
        self.assertEqual(image_path.stat().st_mtime_ns, original_mtime)

    def test_hashing_uses_only_the_completed_manifest(self):
        discovered_path = self.root / 'discovered.mp3'
        discovered_path.write_bytes(b'discovered content')
        source = self.discover()
        added_later = self.root / 'added-after-discovery.mp3'
        added_later.write_bytes(b'not in this inventory job')
        job_id = self.create_job_from_source(source)

        with patch(
            'app.services.multimedia_indexer.os.walk',
            side_effect=AssertionError('SHA-256 must not call os.walk'),
        ), patch(
            'app.services.multimedia_indexer.os.scandir',
            side_effect=AssertionError('SHA-256 must not enumerate directories'),
        ):
            run_index_job(self.app, job_id)

        with self.app.app_context():
            job = MultimediaIndexJob.query.get(job_id)
            self.assertEqual(job.status, 'completed')
            self.assertEqual(job.files_found, 1)
            self.assertEqual(
                {record.filename for record in MultimediaFile.query.all()},
                {'discovered.mp3'},
            )

    def test_manifest_version_and_completeness_are_required(self):
        (self.root / 'manifested.mp3').write_bytes(b'manifested content')
        source = self.discover()
        with self.app.app_context():
            discovery = MultimediaDiscoveryJob.query.filter_by(
                root_id=source['root_id'],
                generation=source['generation'],
            ).one()
            discovery.file_manifest_version = 0
            db.session.commit()

        with self.assertRaisesRegex(DiscoveryManifestError, 'Completa correctamente el descubrimiento'):
            self.create_job_from_source(source)

        with self.app.app_context():
            discovery = MultimediaDiscoveryJob.query.filter_by(
                root_id=source['root_id'],
                generation=source['generation'],
            ).one()
            discovery.file_manifest_version = 1
            MultimediaDiscoveredFile.query.filter_by(
                root_id=source['root_id'],
                discovery_generation=source['generation'],
            ).delete()
            db.session.commit()

        with self.assertRaisesRegex(DiscoveryManifestError, 'manifiesto activo no coincide'):
            self.create_job_from_source(source)

    def test_selected_nonrecursive_scope_excludes_undiscovered_subfolders(self):
        (self.root / 'direct.mp3').write_bytes(b'direct content')
        child = self.root / 'child'
        child.mkdir()
        (child / 'nested.mp3').write_bytes(b'nested content')

        _, status, found, processed, skipped = self.run_index(
            include_subfolders=False
        )

        self.assertEqual(status, 'completed')
        self.assertEqual((found, processed, skipped), (1, 1, 0))
        with self.app.app_context():
            self.assertEqual(
                {record.filename for record in MultimediaFile.query.all()},
                {'direct.mp3'},
            )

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

    def test_incremental_generation_hashes_only_new_file(self):
        from app.services.multimedia_dashboard import list_scoped_inventory_jobs

        for name in ('one.jpg', 'two.jpg'):
            (self.root / name).write_bytes(name.encode())
        self.run_index()
        (self.root / 'new.jpg').write_bytes(b'new')
        with patch('app.services.multimedia_indexer.calculate_sha256', wraps=calculate_sha256) as digest:
            job_id, *result = self.run_index()
            self.assertEqual(result, ['completed', 3, 1, 2])
        self.assertEqual([call.args[0].name for call in digest.call_args_list], ['new.jpg'])
        with self.app.app_context():
            self.assertEqual(MultimediaFile.query.filter_by(status='indexed').count(), 3)
            job = db.session.get(MultimediaIndexJob, job_id)
            folder = db.session.get(MultimediaFolder, job.discovery_folder_id)
            jobs = list_scoped_inventory_jobs(folder, job.discovery_generation)
            data = next(row for row in jobs if row['type'] == 'inventory' and row['id'] == job_id)
            self.assertEqual((data['files_processed'], data['files_calculated'], data['files_reused']), (3, 1, 2))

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

    def test_reindexing_changed_content_invalidates_visual_results(self):
        file_path = self.root / 'visual-change.mp3'
        file_path.write_bytes(b'old content')
        self.run_index()
        with self.app.app_context():
            record = MultimediaFile.query.one()
            record.visual_phash = 'a' * 16
            record.visual_dhash = 'b' * 16
            record.visual_algorithm_version = 1
            record.visual_status = 'indexed'
            record.visual_analyzed_at = datetime.utcnow()
            record.visual_signature = 'old-signature'
            record.visual_error = 'old error'
            db.session.commit()

        source = self.discover()
        file_path.write_bytes(b'new content')
        os.utime(
            file_path,
            ns=(
                file_path.stat().st_atime_ns,
                file_path.stat().st_mtime_ns + 2_000_000,
            ),
        )
        self.run_index_from_source(source)

        with self.app.app_context():
            record = MultimediaFile.query.one()
            self.assertIsNone(record.visual_phash)
            self.assertIsNone(record.visual_dhash)
            self.assertIsNone(record.visual_algorithm_version)
            self.assertIsNone(record.visual_status)
            self.assertIsNone(record.visual_analyzed_at)
            self.assertIsNone(record.visual_signature)
            self.assertIsNone(record.visual_error)

    def test_changed_file_is_rehashed(self):
        file_path = self.root / 'changed.jpg'
        file_path.write_bytes(b'first')
        self.run_index()
        with self.app.app_context():
            original_hash = MultimediaFile.query.one().sha256

        source = self.discover()
        file_path.write_bytes(b'other')
        os.utime(file_path, ns=(file_path.stat().st_atime_ns, file_path.stat().st_mtime_ns + 2_000_000))
        self.run_index_from_source(source)

        with self.app.app_context():
            updated = MultimediaFile.query.one()
            self.assertNotEqual(updated.sha256, original_hash)
            self.assertEqual(updated.sha256, hashlib.sha256(b'other').hexdigest())

    def test_disappeared_file_stays_error_until_discovery_confirms_absence(self):
        file_path = self.root / 'vanished.mp3'
        file_path.write_bytes(b'audio bytes')
        self.run_index()
        with self.app.app_context():
            record = MultimediaFile.query.one()
            db.session.add(MultimediaDuplicateReview(
                file_id=record.id,
                sha256=record.sha256,
                decision='keep',
            ))
            db.session.commit()

        source = self.discover()
        file_path.unlink()
        _, status, _, _, _ = self.run_index_from_source(source)

        self.assertEqual(status, 'completed_with_errors')
        with self.app.app_context():
            record = MultimediaFile.query.one()
            self.assertEqual(record.status, 'error')
            self.assertEqual(record.sha256, hashlib.sha256(b'audio bytes').hexdigest())
            self.assertEqual(MultimediaDuplicateReview.query.count(), 1)

        self.run_index()

        with self.app.app_context():
            record = MultimediaFile.query.one()
            self.assertEqual(record.status, 'missing')
            self.assertEqual(MultimediaDuplicateReview.query.one().decision, 'keep')

    def test_disconnect_before_promotion_preserves_previous_inventory(self):
        photo = self.root / 'available.jpg'
        photo.write_bytes(b'original')
        self.run_index()
        photo.unlink()
        with self.app.app_context():
            root = db.session.get(MultimediaRoot, self.discovery_root_id)
            generation = root.active_generation
            job_id = create_discovery_job(root.id).id
        isdir = os.path.isdir
        def disconnected(path):
            return False if Path(path) == self.root else isdir(path)

        with patch('app.services.multimedia_folder_discovery.os.path.isdir', side_effect=disconnected):
            run_discovery_job(self.app, job_id)
        with self.app.app_context():
            root = db.session.get(MultimediaRoot, self.discovery_root_id)
            self.assertEqual(root.active_generation, generation)
            self.assertEqual(root.availability_status, 'unavailable')
            self.assertEqual(MultimediaFile.query.one().status, 'indexed')
            self.assertEqual(db.session.get(MultimediaDiscoveryJob, job_id).status, 'completed_with_errors')
            resume_discovery_job(job_id)
        run_discovery_job(self.app, job_id)
        with self.app.app_context():
            self.assertEqual(db.session.get(MultimediaDiscoveryJob, job_id).status, 'completed')
            self.assertEqual(MultimediaFile.query.one().status, 'missing')

    def test_missing_subtree_restores_only_verified_content(self):
        from app.services.multimedia_dashboard import list_inventory_files
        from app.services.visual_similarity import get_visual_file

        album = self.root / 'album' / 'nested'
        album.mkdir(parents=True)
        photo = album / 'photo.jpg'
        photo.write_bytes(b'original')
        self.run_index()
        with self.app.app_context():
            row = MultimediaFile.query.one()
            file_id, digest = row.id, row.sha256
            row.visual_status, row.visual_phash, row.visual_signature = 'indexed', 'a' * 16, 'old'
            db.session.add(MultimediaDuplicateReview(file_id=file_id, sha256=digest, decision='keep'))
            db.session.add(MultimediaMetadata(path=row.path, origin='embedded', status='processed',
                size_bytes=row.size_bytes, mtime_ns=row.mtime_ns, sha256=digest, profile_version=1, width=320))
            db.session.commit()
        photo.unlink()
        album.rmdir()
        album.parent.rmdir()
        self.discover()
        with self.app.app_context():
            row = MultimediaFile.query.one()
            self.assertEqual((row.status, row.sha256, row.visual_phash), ('missing', digest, 'a' * 16))
            self.assertEqual(MultimediaMetadata.query.one().status, 'outdated')
            self.assertEqual(list_inventory_files(row.folder_path, 1, 10)['total'], 0)
            self.assertIsNone(get_visual_file(file_id))
        album.mkdir(parents=True)
        photo.write_bytes(b'original')
        self.assertEqual(self.run_index()[2:], (1, 1, 0))
        with self.app.app_context():
            row = MultimediaFile.query.one()
            self.assertEqual((row.status, row.visual_phash), ('indexed', 'a' * 16))
            self.assertEqual(MultimediaMetadata.query.one().status, 'processed')
            self.assertEqual(MultimediaDuplicateReview.query.one().sha256, row.sha256)
        stamp = photo.stat().st_mtime_ns
        photo.unlink()
        self.discover()
        photo.write_bytes(b'replaced')
        os.utime(photo, ns=(stamp, stamp))
        self.assertEqual(self.run_index()[2:], (1, 1, 0))
        with self.app.app_context():
            row = MultimediaFile.query.one()
            self.assertNotEqual(row.sha256, digest)
            self.assertIsNone(row.visual_phash)
            self.assertEqual(MultimediaMetadata.query.one().status, 'outdated')
            self.assertEqual(MultimediaDuplicateReview.query.one().sha256, digest)

    def test_nas_disconnect_during_hash_does_not_mark_file_missing(self):
        file_path = self.root / 'nas-file.mp3'
        file_path.write_bytes(b'audio bytes')
        self.run_index()
        with self.app.app_context():
            record = MultimediaFile.query.one()
            original_hash = record.sha256
            db.session.add(MultimediaDuplicateReview(
                file_id=record.id,
                sha256=record.sha256,
                decision='keep',
            ))
            db.session.commit()

        source = self.discover()
        with patch(
            'app.services.multimedia_indexer.calculate_sha256',
            side_effect=FileNotFoundError('network share unavailable'),
        ):
            _, status, _, _, _ = self.run_index_from_source(
                source,
                force_rehash=True,
            )

        self.assertEqual(status, 'completed_with_errors')
        with self.app.app_context():
            record = MultimediaFile.query.one()
            self.assertEqual(record.status, 'error')
            self.assertEqual(record.sha256, original_hash)
            self.assertEqual(MultimediaDuplicateReview.query.count(), 1)

    def test_completed_scope_marks_previously_indexed_absent_files_missing(self):
        file_path = self.root / 'removed-before-discovery.mp3'
        file_path.write_bytes(b'old audio')
        self.run_index()
        file_path.unlink()

        _, status, found, processed, skipped = self.run_index()

        self.assertEqual(status, 'completed')
        self.assertEqual((found, processed, skipped), (0, 0, 0))
        with self.app.app_context():
            record = MultimediaFile.query.one()
            self.assertEqual(record.status, 'missing')
            self.assertEqual(record.sha256, hashlib.sha256(b'old audio').hexdigest())

    def test_interrupted_manifest_processing_does_not_mark_files_missing(self):
        (self.root / 'first.mp3').write_bytes(b'first audio')
        (self.root / 'second.mp3').write_bytes(b'second audio')
        self.run_index()
        source = self.discover()
        job_id = self.create_job_from_source(source)
        def interrupt_after_one(*args, **kwargs):
            yield next(_sha_entries(*args, **kwargs))
            raise OSError('simulated manifest processing interruption')

        with patch(
            'app.services.multimedia_indexer._sha_entries',
            side_effect=interrupt_after_one,
        ):
            run_index_job(self.app, job_id)

        with self.app.app_context():
            job = MultimediaIndexJob.query.get(job_id)
            self.assertEqual(job.status, 'failed')
            self.assertEqual(
                {record.status for record in MultimediaFile.query.all()},
                {'indexed'},
            )

    def test_disconnected_root_does_not_mark_existing_files_missing(self):
        file_path = self.root / 'still-on-nas.mp3'
        file_path.write_bytes(b'network file')
        source = self.discover()
        self.run_index_from_source(source)
        self.root.rename(self.temp_path / 'media-disconnected')

        _, status, _, _, _ = self.run_index_from_source(source)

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

        def fail_one_file(path, heartbeat=None, *, expected_stat=None):
            if path.name == 'unreadable.jpg':
                raise PermissionError('permission denied in test')
            return original_hash(path, heartbeat, expected_stat=expected_stat)

        with patch('app.services.multimedia_indexer.calculate_sha256', side_effect=fail_one_file):
            _, status, found, processed, _ = self.run_index()

        self.assertEqual(status, 'completed_with_errors')
        self.assertEqual((found, processed), (2, 1))
        with self.app.app_context():
            records = {record.filename: record for record in MultimediaFile.query.all()}
            self.assertEqual(records['unreadable.jpg'].status, 'error')
            self.assertIn('permission denied', records['unreadable.jpg'].error_message)
            self.assertEqual(records['readable.mp3'].status, 'indexed')

    def test_raw_is_hashed_without_image_parsers(self):
        raw_file = self.root / 'camera-file.cr2'
        original = b'RAW fixture without a decodable preview'
        raw_file.write_bytes(original)

        with patch('PIL.Image.open', side_effect=AssertionError('Pillow invoked')), patch(
            'rawpy.imread', side_effect=AssertionError('rawpy invoked'),
        ):
            _, status, found, processed, skipped = self.run_index()

        self.assertEqual(status, 'completed')
        self.assertEqual((found, processed, skipped), (1, 1, 0))
        with self.app.app_context():
            record = MultimediaFile.query.one()
            self.assertEqual(record.status, 'indexed')
            self.assertEqual(record.sha256, hashlib.sha256(original).hexdigest())
        self.assertEqual(raw_file.read_bytes(), original)

    def test_job_api_starts_and_persists_progress(self):
        (self.root / 'api.jpg').write_bytes(b'api image bytes')
        self.discover()
        response = self.client.post(
            '/photos/api/inventory/jobs',
            json={
                'root_id': self.discovery_root_id,
                'relative_path': '',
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
                'root_id': self.discovery_root_id,
                'relative_path': '',
                'force_rehash': 'yes',
            }
        )

        self.assertEqual(relative_response.status_code, 400)
        self.assertEqual(invalid_flag_response.status_code, 400)
        with self.app.app_context():
            self.assertEqual(MultimediaIndexJob.query.count(), 0)

    def test_interrupted_job_can_be_resumed(self):
        (self.root / 'resume.mp3').write_bytes(b'resume me')
        source = self.discover()
        job_id = self.create_job_from_source(source)
        with self.app.app_context():
            job = MultimediaIndexJob.query.get(job_id)
            job.status = 'interrupted'
            job.active_lock = None
            release_operation_lock(job.scan_token)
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

    def test_startup_recovers_expired_job_and_resume_reuses_saved_hashes(self):
        file_path = self.root / 'already-saved.mp3'
        file_path.write_bytes(b'persisted hash')
        job_id, status, _, _, _ = self.run_index()
        self.assertEqual(status, 'completed')
        with self.app.app_context():
            job = MultimediaIndexJob.query.get(job_id)
            job.status = 'running'
            job.worker_pid = os.getpid()
            job.active_lock = 'inventory'
            job.lease_expires_at = datetime.utcnow() - timedelta(seconds=1)
            job.worker_process_started_at = process_start_identity(os.getpid()) + 1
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
        self.assertEqual(job_data['files_processed'], 1)
        self.assertEqual(job_data['files_skipped'], 0)

    def test_force_rehash_setting_is_preserved_when_resuming(self):
        file_path = self.root / 'force-after-resume.mp3'
        file_path.write_bytes(b'force even when unchanged')
        job_id, _, _, _, _ = self.run_index()
        with self.app.app_context():
            job = MultimediaIndexJob.query.get(job_id)
            job.status = 'interrupted'
            job.active_lock = None
            release_operation_lock(job.scan_token)
            job.force_rehash = True
            job.pass_token = None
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
        source = self.discover()
        job_id = self.create_job_from_source(source)
        def interrupt_after_one(*args, **kwargs):
            yield next(_sha_entries(*args, **kwargs))
            raise SystemExit('simulated process restart')

        with patch(
            'app.services.multimedia_indexer._sha_entries',
            side_effect=interrupt_after_one,
        ):
            with self.assertRaises(SystemExit):
                run_index_job(self.app, job_id)

        expected_hash = hashlib.sha256(file_path.read_bytes()).hexdigest()
        with self.app.app_context():
            saved_file = MultimediaFile.query.one()
            self.assertEqual(saved_file.sha256, expected_hash)
            job = MultimediaIndexJob.query.get(job_id)
            job.lease_expires_at = datetime.utcnow() - timedelta(seconds=1)
            job.worker_process_started_at = process_start_identity(os.getpid()) + 1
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
        self.assertEqual(job_data['files_processed'], 1)
        self.assertEqual(job_data['files_skipped'], 0)

    def test_resume_reuses_hash_for_files_already_indexed(self):
        (self.root / 'resume-unchanged.mp3').write_bytes(b'already indexed')
        job_id, _, _, _, _ = self.run_index()
        with self.app.app_context():
            job = MultimediaIndexJob.query.get(job_id)
            job.status = 'interrupted'
            job.active_lock = None
            release_operation_lock(job.scan_token)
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
        self.assertEqual(job_data['files_skipped'], 0)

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

    def test_expired_live_worker_is_not_recovered_or_resumed_twice(self):
        source = self.discover()
        job_id = self.create_job_from_source(source)
        with self.app.app_context():
            job = db.session.get(MultimediaIndexJob, job_id)
            job.status = 'running'
            job.worker_pid = os.getpid()
            job.worker_process_started_at = process_start_identity(os.getpid())
            job.lease_expires_at = datetime.utcnow() - timedelta(seconds=1)
            db.session.commit()
            self.assertEqual(recover_expired_index_jobs(), 0)
            self.assertEqual(job.status, 'running')
            with self.assertRaises(RuntimeError):
                resume_index_job(job_id)

    def test_starting_same_job_twice_uses_one_worker(self):
        source = self.discover()
        job_id = self.create_job_from_source(source)
        with self.app.app_context(), patch(
            'app.services.multimedia_index_worker.subprocess.Popen',
        ) as popen, patch('app.services.multimedia_index_worker.Thread'), patch(
            'app.services.multimedia_index_worker.process_start_identity', return_value=123,
        ):
            popen.return_value.pid = 456
            popen.return_value.poll.return_value = None
            start_index_process(self.app, job_id)
            start_index_process(self.app, job_id)
            popen.assert_called_once()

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
