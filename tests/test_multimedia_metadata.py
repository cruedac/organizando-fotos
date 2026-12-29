import hashlib
import json
import logging
import os
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

from flask import Flask
from sqlalchemy import event, inspect, text
from sqlalchemy.exc import IntegrityError, OperationalError

from app import create_app, db
from app.models.multimedia import (
    MultimediaDiscoveredFile, MultimediaDiscoveryJob, MultimediaFile, MultimediaFolder,
    MultimediaMetadata, MultimediaMetadataCheckpoint, MultimediaMetadataJob,
    MultimediaOperationLock, MultimediaRoot,
)
from app.routes.maintenance import _import_table_csv, _import_table_sql
from app.services.duplicate_review import get_duplicate_group_files
from app.services.multimedia_folder_discovery import (
    create_discovery_job, register_discovery_root, run_discovery_job,
)
from app.services.multimedia_indexer import DiscoveryManifestError, create_index_job, normalize_path, run_index_job
from app.services.multimedia_inventory_reset import clear_multimedia_inventory
from app.services.multimedia_metadata import MAX_RECORD_BYTES, MetadataError, extract_metadata
from app.services.multimedia_metadata_jobs import (
    MetadataJobControl, MetadataLeaseLost, create_metadata_job, recover_metadata_jobs,
    resume_metadata_job, run_metadata_job, serialize_metadata_job, stop_metadata_job,
)
from app.services.multimedia_metadata_worker import start_metadata_process
from app.services.multimedia_operation_lock import acquire_operation_lock
from app.services.multimedia_worker_process import process_start_identity
from config import Config
from migrations.add_multimedia_metadata import upgrade
from migrations.add_multimedia_metadata_workers import upgrade as upgrade_workers


class MultimediaMetadataTestCase(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        directory = Path(temporary.name)
        self.media = directory / 'media'
        self.media.mkdir()

        class TestConfig(Config):
            TESTING = True
            SQLALCHEMY_DATABASE_URI = 'sqlite:///' + (directory / 'test.db').as_posix()
            UPLOAD_FOLDER = str(directory / 'uploads')
            MULTIMEDIA_WORKER_LOG_DIR = str(directory / 'worker-logs')
            MULTIMEDIA_EXIFTOOL = sys.executable
            MULTIMEDIA_METADATA_BATCH_TIMEOUT = 1

        def temporary_app(import_name):
            return Flask(import_name, instance_path=str(directory / 'instance'))

        with (
            patch('app.Flask', side_effect=temporary_app),
            patch('logging.handlers.RotatingFileHandler', return_value=logging.NullHandler()),
        ):
            self.app = create_app(TestConfig)
        self.context = self.app.app_context()
        self.context.push()
        self.addCleanup(self.close_app)
        self.root_id = register_discovery_root(str(self.media)).id
        self.calls = []
        self.children = []
        self.responses = {}
        self.popen = subprocess.Popen

    def close_app(self):
        db.session.remove()
        db.engine.dispose()
        self.context.pop()

    def add_photo(self, name, content=b'synthetic'):
        path = self.media / name
        path.write_bytes(content)
        return path

    def discover(self):
        job = create_discovery_job(self.root_id)
        job_id = job.id
        run_discovery_job(self.app, job_id)
        db.session.expire_all()
        job = db.session.get(MultimediaDiscoveryJob, job_id)
        self.assertEqual(job.status, 'completed')
        folder = MultimediaFolder.query.filter_by(
            root_id=self.root_id, discovery_generation=job.generation, parent_id=None,
        ).one()
        return self.root_id, job.generation, folder.id

    def manifested_names(self, scope):
        return tuple(record.filename for record in MultimediaDiscoveredFile.query.filter_by(
            root_id=scope[0], discovery_generation=scope[1],
        ).filter(MultimediaDiscoveredFile.media_type.isnot(None)).order_by(
            MultimediaDiscoveredFile.id,
        ))

    def simulate_exiftool(self, command, **kwargs):
        if '-ver' in command:
            code = "print('13.64')"
        else:
            argfile = kwargs['stdin']
            names = tuple(Path(line).name for line in argfile.read().decode().splitlines())
            argfile.seek(0)
            self.calls.append(names)
            response = self.responses.get(names)
            if callable(response):
                response = response()
            if response == 'timeout':
                code = 'import time; time.sleep(5)'
            else:
                if response is None:
                    response = [
                        {'SourceFile': (self.media / name).as_posix(), 'File:FileType': 'JPEG'}
                        for name in reversed(names)
                    ]
                code = f"print({json.dumps(response)!r})"
        process = self.popen([sys.executable, '-B', '-c', code], **kwargs)
        self.children.append(process)
        return process

    def extract(self, scope, **options):
        with patch('scripts.diagnostico_exiftool.subprocess.Popen', side_effect=self.simulate_exiftool):
            return extract_metadata(*scope, **options)

    def metadata_ui_url(self, scope, path=''):
        from urllib.parse import urlencode

        return '/photos/api/inventory/metadata?' + urlencode({
            'root_id': scope[0], 'generation': scope[1], 'path': path,
        })

    def add_metadata_result(self, file, status='processed', **fields):
        parameters = {
            'size_bytes': file.size_bytes, 'mtime_ns': file.mtime_ns,
            'processed_at': datetime(2026, 12, 3, 10), 'profile_version': 1,
        }
        parameters.update(fields)
        db.session.add(MultimediaMetadata(path=file.path, status=status, **parameters))
        db.session.commit()

    def test_ui_coverage_uses_active_manifest_and_excludes_similar_prefixes(self):
        album = self.media / 'album'
        other = self.media / 'album-old'
        nested = album / 'nested'
        other.mkdir()
        nested.mkdir(parents=True)
        for folder, name in (
            (album, 'current.jpg'), (nested, 'old.jpg'), (album, 'empty.jpg'),
            (album, 'error.jpg'), (self.media, 'pending.jpg'), (other, 'outside.jpg'),
        ):
            (folder / name).write_bytes(b'test')
        (album / 'sidecar.xmp').write_text('test sidecar')
        scope = self.discover()
        files = {file.filename: file for file in MultimediaDiscoveredFile.query.all()}
        self.add_metadata_result(files['current.jpg'])
        self.add_metadata_result(files['old.jpg'], mtime_ns=files['old.jpg'].mtime_ns - 1)
        self.add_metadata_result(files['empty.jpg'], status='no_metadata')
        self.add_metadata_result(files['error.jpg'], status='error')
        self.add_metadata_result(files['outside.jpg'])
        client = self.app.test_client()
        with (
            patch('os.scandir', side_effect=AssertionError('coverage must not enumerate media')),
            patch('app.routes.photos.resolve_managed_folder', side_effect=AssertionError('no media probing')),
        ):
            result = client.get(self.metadata_ui_url(scope, 'album')).json
            root = client.get(self.metadata_ui_url(scope)).json
        self.assertEqual(result['counts'], {
            'current': 1, 'pending': 0, 'outdated': 1, 'no_metadata': 1, 'error': 1,
        })
        self.assertEqual((result['total'], result['coverage_percent']), (4, 50.0))
        self.assertEqual(root['counts'], {
            'current': 2, 'pending': 1, 'outdated': 1, 'no_metadata': 1, 'error': 1,
        })
        self.assertEqual(result['last_extraction_at'], '2026-12-03T10:00:00Z')
        self.assertTrue(result['exiftool_available'])
        self.assertEqual(set(result['files'][0]), {'id', 'name', 'relative_path', 'status'})
        self.app.config['MULTIMEDIA_EXIFTOOL'] = str(self.media / 'missing.exe')
        self.assertFalse(client.get(self.metadata_ui_url(scope)).json['exiftool_available'])

    def test_ui_detail_without_sha_escapes_tags_and_marks_old_snapshots(self):
        self.add_photo('camera.jpg')
        self.add_photo('empty.jpg')
        self.add_photo('unprocessed.jpg')
        scope = self.discover()
        files = {file.filename: file for file in MultimediaDiscoveredFile.query.all()}
        self.add_metadata_result(
            files['camera.jpg'], mtime_ns=files['camera.jpg'].mtime_ns - 1,
            camera_make='<script>alert(123)</script>', latitude=0,
            payload={'warning_count': 2, 'date_candidates': [
                {'source': 'EXIF:DateTimeOriginal', 'original': '<img src=x onerror=alert(1)>'}
            ], 'groups': {'EXIF': {'Serial': 'do-not-display-entire-payload'}}},
        )
        self.add_metadata_result(files['empty.jpg'], status='error', error_code='timeout')
        client = self.app.test_client()
        self.assertEqual(MultimediaFile.query.count(), 0)
        with patch('subprocess.Popen', side_effect=AssertionError('detail must not execute a tool')):
            result = client.get(f"/photos/inventory/metadata/files/{files['camera.jpg'].id}")
            self.assertEqual(result.status_code, 200)
            body = result.get_data(as_text=True)
            self.assertIn('Desactualizado', body)
            self.assertIn('&lt;script&gt;alert(123)&lt;/script&gt;', body)
            self.assertIn('&lt;img src=x onerror=alert(1)&gt;', body)
            self.assertNotIn('<script>alert(123)</script>', body)
            self.assertNotIn('do-not-display-entire-payload', body)
            self.assertIn('<summary>Coordenadas GPS</summary>', body)
            error = client.get(f"/photos/inventory/metadata/files/{files['empty.jpg'].id}")
            self.assertIn('<code>timeout</code>', error.get_data(as_text=True))
            pending = client.get(f"/photos/inventory/metadata/files/{files['unprocessed.jpg'].id}")
            self.assertIn('Pendiente', pending.get_data(as_text=True))
        self.discover()
        self.assertEqual(client.get(f"/photos/inventory/metadata/files/{files['camera.jpg'].id}").status_code, 404)

    def test_ui_start_defaults_to_normal_and_restores_existing_work(self):
        self.add_photo('one.jpg')
        scope = self.discover()
        client = self.app.test_client()
        endpoint = '/photos/api/inventory/metadata/jobs'
        payload = {'root_id': scope[0], 'generation': scope[1], 'relative_path': ''}
        dashboard = client.get('/photos/inventory')
        self.assertIn(b'data-force="metadata"', dashboard.data)
        self.assertIn(b'multimedia_inventory.js', dashboard.data)
        self.assertIn(endpoint.encode(), dashboard.data)
        with patch('app.services.multimedia_metadata_worker.start_metadata_process') as launch:
            normal = client.post(endpoint, json=payload)
            self.assertEqual(normal.status_code, 202)
            self.assertFalse(normal.json['job']['force'])
            current_id = normal.json['job']['id']
            restored = client.get(self.metadata_ui_url(scope))
            self.assertEqual(restored.json['job']['id'], current_id)
            self.assertEqual(launch.call_count, 1)
            self.assertEqual(client.post(f'{endpoint}/{current_id}/stop').status_code, 200)
            forced = client.post(endpoint, json=dict(payload, force=True))
            self.assertEqual(forced.status_code, 202)
            self.assertTrue(forced.json['job']['force'])
            self.assertEqual(launch.call_count, 2)

    def test_ui_identifies_overlap_with_incompatible_job(self):
        self.add_photo('one.jpg')
        scope = self.discover()
        acquire_operation_lock(normalize_path(self.media), 'visual', 123, 'test-visual')
        db.session.commit()
        client = self.app.test_client()
        status = client.get(self.metadata_ui_url(scope))
        self.assertIn('análisis visual #123', status.json['blocker']['message'])
        response = client.post('/photos/api/inventory/metadata/jobs', json={
            'root_id': scope[0], 'generation': scope[1],
        })
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json['blocker']['type'], 'visual')
        self.assertEqual(MultimediaMetadataJob.query.count(), 0)

    def run_as_registered_metadata_worker(self, job):
        job_id, token = job.id, job.scan_token
        job.worker_pid = os.getpid()
        job.worker_process_started_at = process_start_identity(os.getpid())
        db.session.commit()
        with patch('scripts.diagnostico_exiftool.subprocess.Popen', side_effect=self.simulate_exiftool):
            run_metadata_job(self.app, job_id, token)
        db.session.expire_all()
        return db.session.get(MultimediaMetadataJob, job_id)

    def test_worker_api_start_progress_errors_and_exclusive_outcomes(self):
        for name in ('a.jpg', 'b.jpg', 'c.jpg', 'd.jpg'):
            self.add_photo(name)
        scope = self.discover()
        self.extract(scope)
        for row in MultimediaMetadata.query.filter(MultimediaMetadata.path.not_like('%a.jpg')):
            db.session.delete(row)
        db.session.commit()

        payload = {'root_id': scope[0], 'generation': scope[1], 'relative_path': ''}
        client = self.app.test_client()
        with patch('app.services.multimedia_metadata_worker.start_metadata_process') as launch:
            response = client.post('/photos/api/inventory/metadata/jobs', json=payload)
            self.assertEqual(response.status_code, 202)
            job_id = response.json['job']['id']
            launch.assert_called_once_with(self.app, job_id)
            self.assertEqual(client.post('/photos/api/inventory/metadata/jobs', json=payload).status_code, 409)

        self.responses[('b.jpg', 'c.jpg', 'd.jpg')] = [
            {'SourceFile': (self.media / 'd.jpg').as_posix(), 'ExifTool:Error': 'private detail'},
            {'SourceFile': (self.media / 'c.jpg').as_posix(), 'File:FileType': 'JPEG'},
            {'SourceFile': (self.media / 'b.jpg').as_posix(), 'EXIF:ImageWidth': 7,
             'ExifTool:Warning': 'Truncated private warning', 'EXIF:GPSLatitude': 1.25},
        ]
        job = self.run_as_registered_metadata_worker(db.session.get(MultimediaMetadataJob, job_id))
        self.assertEqual(job.status, 'completed_with_errors')
        summary = client.get(response.json['progress_url']).json['job']
        self.assertEqual([summary[key] for key in (
            'files_total', 'files_pending', 'files_extracted', 'files_reused',
            'files_without_metadata', 'files_errors', 'warnings', 'files_processed', 'percent',
        )], [4, 0, 1, 1, 1, 1, 1, 4, 100])
        errors = client.get(response.json['progress_url'] + '/errors?limit=1').json['errors']
        self.assertEqual([item['code'] for item in errors], ['file_extraction_error'])
        self.assertNotIn('private', json.dumps((summary, errors)))
        self.assertEqual(summary['last_confirmed_batch'], summary['current_batch'])
        warning = MultimediaMetadata.query.filter(MultimediaMetadata.path.like('%b.jpg')).one().payload
        self.assertEqual(warning['warning_categories'], {'lectura parcial': 1})
        self.assertEqual(warning['warning_examples'], {'lectura parcial': 'truncated'})
        self.assertNotIn('private warning', json.dumps(warning))
        self.assertEqual(MultimediaFile.query.count(), 0)
        self.assertEqual(MultimediaOperationLock.query.count(), 0)
        job = resume_metadata_job(job_id)
        self.assertEqual(job.files_processed, 3)
        job = self.run_as_registered_metadata_worker(job)
        self.assertEqual((job.status, job.files_processed), ('completed', 4))
        self.assertEqual(self.calls[-1], ('d.jpg',))

    def test_worker_persists_original_sqlite_error_and_confirmed_checkpoint(self):
        self.add_photo('a.jpg')
        scope = self.discover()
        job = create_metadata_job(*scope)

        def fail_checkpoint(control, outcomes):
            with sqlite3.connect(':memory:') as connection:
                try:
                    connection.execute('SELECT * FROM absent_test_table')
                except sqlite3.OperationalError as exc:
                    raise OperationalError('private SQL statement', None, exc) from exc

        with patch.object(MetadataJobControl, 'checkpoint', fail_checkpoint):
            job = self.run_as_registered_metadata_worker(job)
        result = serialize_metadata_job(job)
        self.assertEqual(result['status'], 'failed')
        self.assertEqual(result['reason'], 'metadata_persistence_error')
        diagnostic = result['diagnostic']
        self.assertEqual(diagnostic['exception'], 'OperationalError')
        self.assertEqual(diagnostic['sqlite_code'], sqlite3.SQLITE_ERROR)
        self.assertEqual(diagnostic['phase'], 'write_checkpoint')
        self.assertEqual(diagnostic['current_batch'], 1)
        self.assertIsNone(diagnostic['last_confirmed_batch'])
        self.assertIsNotNone(diagnostic['file_id'])
        self.assertNotIn('private SQL', diagnostic['message'])
        self.assertEqual(MultimediaMetadataCheckpoint.query.count(), 0)
        self.assertEqual(MultimediaMetadata.query.count(), 0)

    def test_worker_cooperative_stop_reaps_exiftool_and_preserves_forced_checkpoints(self):
        for name in ('a.jpg', 'b.jpg'):
            self.add_photo(name)
        scope = self.discover()
        names = self.manifested_names(scope)
        self.app.config['MULTIMEDIA_METADATA_BATCH_SIZE'] = 1
        job = create_metadata_job(*scope, force=True)
        job_id, first_token = job.id, job.scan_token

        def stop_in_second_batch():
            with self.app.app_context():
                stopped = stop_metadata_job(job_id)
                self.assertEqual(stopped.status, 'stopping')
            return 'timeout'

        self.responses[(names[1],)] = stop_in_second_batch
        job = self.run_as_registered_metadata_worker(job)
        self.assertEqual((job.status, job.files_processed, job.error_code), ('stopped', 1, 'requested_stop'))
        self.assertEqual(MultimediaMetadata.query.count(), 1)
        self.assertTrue(all(process.poll() is not None for process in self.children))
        self.assertEqual(MultimediaOperationLock.query.count(), 0)
        self.responses.clear()
        job = resume_metadata_job(job_id)
        self.assertTrue(job.force_extraction)
        self.assertNotEqual(job.scan_token, first_token)
        job = self.run_as_registered_metadata_worker(job)
        self.assertEqual((job.status, job.files_processed), ('completed', 2))
        self.assertEqual(self.calls, [(names[0],), (names[1],), (names[1],)])

    def test_worker_abandonment_fences_old_tokens_and_holds_unverified_process(self):
        self.add_photo('a.jpg')
        job = create_metadata_job(*self.discover(), force=True)
        job_id, old_token = job.id, job.scan_token
        job.worker_pid = 777
        job.worker_process_started_at = 123
        job.status = 'running'
        job.lease_expires_at = datetime.utcnow() - timedelta(seconds=1)
        db.session.commit()
        with patch('app.services.multimedia_metadata_jobs.process_is_running', return_value=None):
            recover_metadata_jobs()
            self.assertEqual(serialize_metadata_job(job)['worker_state'], 'identity_unverified')
            self.assertEqual(MultimediaOperationLock.query.count(), 1)
        with patch('app.services.multimedia_metadata_jobs.process_is_running', return_value=False):
            recover_metadata_jobs()
        self.assertEqual(job.status, 'interrupted')
        self.assertEqual(job.error_code, 'worker_lost')
        self.assertEqual(MultimediaOperationLock.query.count(), 0)
        job = resume_metadata_job(job_id)
        self.assertNotEqual(job.scan_token, old_token)
        with self.assertRaises(MetadataLeaseLost):
            MetadataJobControl(job_id, old_token, None).checkpoint([(1, 'processed', None, 0)])
        db.session.rollback()
        self.assertEqual(MultimediaMetadataCheckpoint.query.count(), 0)

    def test_worker_disconnection_preserves_inventory_and_pending_files(self):
        self.add_photo('a.jpg')
        scope = self.discover()
        self.extract(scope)
        job = create_metadata_job(*scope, force=True)
        self.media.rename(self.media.with_name('offline'))
        calls = list(self.calls)
        job = self.run_as_registered_metadata_worker(job)
        self.assertEqual((job.status, job.error_code), ('interrupted', 'source_unavailable'))
        self.assertEqual(job.files_processed, 0)
        self.assertEqual(MultimediaMetadata.query.one().status, 'no_metadata')
        self.assertEqual(MultimediaFile.query.count(), 0)
        self.assertEqual(self.calls, calls)

    def test_worker_protects_generation_and_refuses_overlapping_work_or_reset(self):
        self.add_photo('generation.jpg')
        scope = self.discover()
        job = create_metadata_job(*scope)
        job_id = job.id
        with self.assertRaises(MetadataError):
            create_metadata_job(*scope)
        with self.assertRaises(RuntimeError):
            create_discovery_job(scope[0])
        for kind in ('inventory', 'visual'):
            with self.assertRaises(IntegrityError):
                acquire_operation_lock(str(self.media / 'nested'), kind, 42, kind)
        with self.assertRaises(RuntimeError):
            clear_multimedia_inventory()
        self.assertEqual(db.session.get(MultimediaRoot, self.root_id).active_generation, scope[1])
        self.assertEqual(stop_metadata_job(job_id).status, 'stopped')
        self.assertNotEqual(self.discover()[1], scope[1])
        with self.assertRaises(ValueError):
            resume_metadata_job(job_id)
        self.assertIn('multimedia_metadata_checkpoint', clear_multimedia_inventory()['cleared_tables'])

    def test_worker_launcher_registers_one_verified_process(self):
        self.add_photo('a.jpg')
        job = create_metadata_job(*self.discover())
        child = Mock(pid=456)
        child.poll.return_value = None
        with (
            patch('app.services.multimedia_metadata_worker.subprocess.Popen', return_value=child) as launch,
            patch('app.services.multimedia_metadata_worker.process_start_identity', return_value=987),
            patch('app.services.multimedia_metadata_worker.Thread') as watcher,
        ):
            start_metadata_process(self.app, job.id)
            start_metadata_process(self.app, job.id)
        launch.assert_called_once()
        watcher.assert_called_once()
        self.assertIn('app.services.multimedia_metadata_worker', launch.call_args.args[0])
        self.assertEqual((job.worker_pid, job.worker_process_started_at), (456, 987))
        watcher.call_args.kwargs['target']()
        db.session.refresh(job)
        self.assertEqual((job.status, job.error_code), ('interrupted', 'worker_lost'))

    def test_worker_rejects_stale_uncommitted_batch(self):
        from app.services import multimedia_metadata as engine

        self.add_photo('a.jpg')
        job = create_metadata_job(*self.discover(), force=True)
        job_id = job.id
        original_batch = engine._process_batch

        def replace_token(*args, **kwargs):
            batch = original_batch(*args, **kwargs)
            with self.app.app_context():
                replacement = db.session.get(MultimediaMetadataJob, job_id)
                replacement.scan_token = 'replacement'
                db.session.commit()
            return batch

        with patch.object(engine, '_process_batch', side_effect=replace_token):
            job = self.run_as_registered_metadata_worker(job)
        self.assertEqual(job.scan_token, 'replacement')
        self.assertEqual(job.files_processed, 0)
        self.assertEqual(MultimediaMetadataCheckpoint.query.count(), 0)
        self.assertEqual(MultimediaMetadata.query.count(), 0)

    def test_worker_migration_is_additive_for_existing_job(self):
        self.add_photo('a.jpg')
        job_id = create_metadata_job(*self.discover()).id
        db.session.remove()
        with db.engine.begin() as connection:
            connection.exec_driver_sql('DROP TABLE multimedia_metadata_checkpoint')
            connection.exec_driver_sql('ALTER TABLE multimedia_metadata_job DROP COLUMN heartbeat_at')
        upgrade_workers(db.engine)
        upgrade_workers(db.engine)
        self.assertIn('multimedia_metadata_checkpoint', inspect(db.engine).get_table_names())
        job = db.session.get(MultimediaMetadataJob, job_id)
        self.assertEqual(job.status, 'pending')
        self.assertIsNone(job.heartbeat_at)

    def test_worker_forced_difference_cannot_seed_cache_with_an_old_sha(self):
        def index_snapshot(path):
            info = path.stat()
            db.session.add(MultimediaFile(
                path=normalize_path(path), folder_path=normalize_path(path.parent),
                filename=path.name, extension='.jpg', media_type='image',
                size_bytes=info.st_size, mtime_ns=info.st_mtime_ns,
                sha256='a' * 64, status='indexed',
            ))
            db.session.commit()

        one = self.add_photo('a.jpg')
        scope = self.discover()
        index_snapshot(one)
        self.responses[('a.jpg',)] = [{'SourceFile': one.as_posix(), 'EXIF:ImageWidth': 10}]
        self.extract(scope)
        self.responses[('a.jpg',)] = [{'SourceFile': one.as_posix(), 'EXIF:ImageWidth': 20}]
        self.run_as_registered_metadata_worker(create_metadata_job(*scope, force=True))
        forced = MultimediaMetadata.query.one()
        self.assertEqual(forced.width, 20)
        self.assertIsNone(forced.sha256)

        two = self.add_photo('b.jpg')
        scope = self.discover()
        index_snapshot(two)
        self.responses[('b.jpg',)] = [{'SourceFile': two.as_posix(), 'EXIF:ImageWidth': 10}]
        self.run_as_registered_metadata_worker(create_metadata_job(*scope))
        self.assertEqual(self.calls[-1], ('b.jpg',))
        self.assertEqual(forced.width, 20)
        other = MultimediaMetadata.query.filter_by(path=normalize_path(two)).one()
        self.assertEqual((other.width, other.sha256), (10, 'a' * 64))

    def test_associates_by_source_without_sha_and_ignores_sidecars(self):
        first = self.add_photo('cámara.jpg')
        second = self.add_photo('other.jpg')
        self.add_photo('cámara.xmp')
        scope = self.discover()
        self.responses[self.manifested_names(scope)] = [
            {'SourceFile': second.as_posix(), 'EXIF:IFD0:ImageWidth': 200},
            {'SourceFile': first.as_posix(), 'EXIF:IFD0:ImageWidth': 100},
        ]
        result = self.extract(scope)
        self.assertEqual(result['processed'], 2)
        rows = MultimediaMetadata.query.all()
        self.assertEqual({Path(row.path).name: row.width for row in rows},
                         {first.name: 100, second.name: 200})
        self.assertTrue(all(row.sha256 is None and row.origin == 'embedded' for row in rows))
        self.assertEqual(MultimediaFile.query.count(), 0)
        self.assertEqual(first.read_bytes(), b'synthetic')

    def test_place_name_is_saved_displayed_and_filled_on_reuse(self):
        photo = self.add_photo('madrid.jpg')
        scope = self.discover()
        tags = {'SourceFile': photo.as_posix(), 'EXIF:GPSLatitude': 40.4168,
                'EXIF:GPSLongitude': 3.7038, 'EXIF:GPSLongitudeRef': 'W'}
        self.responses[(photo.name,)] = [tags]
        self.extract(scope)
        place = 'Cerca de Madrid (ES)'
        row = MultimediaMetadata.query.one()
        self.assertEqual(row.payload['location_name'], place)
        row.payload = {}
        db.session.commit()
        client = self.app.test_client()
        file_id = MultimediaDiscoveredFile.query.one().id
        self.assertIn(place, client.get(f'/photos/inventory/metadata/files/{file_id}').get_data(as_text=True))
        page = client.get('/photos/api/explorer/files', query_string={'folder_id': scope[2]}).get_json()
        self.assertEqual(page['items'][0]['location_name'], place)
        self.assertEqual(self.extract(scope)['reused'], 1)
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(MultimediaMetadata.query.one().payload['location_name'], place)
        tags.update({'IPTC:City': 'Madrid', 'XMP:Country': 'España'})
        self.extract(scope, force=True)
        self.assertEqual(MultimediaMetadata.query.one().payload['location_name'], 'Madrid, España')

    def test_resolves_capture_offsets_and_preserves_alternatives(self):
        photo = self.add_photo('capture.jpg')
        scope = self.discover()
        self.responses[(photo.name,)] = [{
            'SourceFile': photo.as_posix(),
            'EXIF:ExifIFD:DateTimeOriginal': '2024:05:21 20:10:30',
            'EXIF:ExifIFD:OffsetTimeOriginal': '+02:00',
            'QuickTime:Track1:MediaCreateDate': '2024:05:21 18:10:30',
            'EXIF:GPS:GPSLatitude': 3.25, 'EXIF:GPS:GPSLatitudeRef': 'S',
            'XMP:XMP-dc:Description': 'x' * 20000,
        }]
        self.extract(scope)
        row = MultimediaMetadata.query.one()
        self.assertEqual((row.captured_at.hour, row.captured_at_utc.hour), (20, 18))
        self.assertEqual((row.capture_timezone, row.capture_offset), ('separate_tag', '+02:00'))
        self.assertEqual(row.latitude, -3.25)
        self.assertEqual(row.payload['date_candidates'][-1]['timezone'], 'unknown')
        self.assertTrue(row.payload['truncated'])
        self.assertLessEqual(len(json.dumps(row.payload)), MAX_RECORD_BYTES)
        self.responses[(photo.name,)] = [{
            'SourceFile': photo.as_posix(), 'EXIF:ExifIFD:DateTimeOriginal': '2024:05:21 20:10:30',
        }]
        self.extract(scope, force=True)
        self.assertIsNone(row.captured_at_utc)
        self.assertEqual(row.capture_timezone, 'unknown')

    def test_reuses_empty_result_and_forces_new_extraction(self):
        self.add_photo('empty.jpg')
        scope = self.discover()
        self.assertEqual(self.extract(scope)['no_metadata'], 1)
        self.assertEqual(self.extract(scope)['reused'], 1)
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.extract(scope, force=True)['no_metadata'], 1)
        self.assertEqual(len(self.calls), 2)

    def test_incremental_generation_extracts_only_new_file(self):
        self.add_photo('existing.jpg')
        self.extract(self.discover())
        self.calls.clear()
        self.add_photo('new.jpg', b'new')
        result = self.extract(self.discover())
        self.assertEqual(result['reused'], 1)
        self.assertEqual(self.calls, [('new.jpg',)])

    def test_accepts_uppercase_extension_and_unicode_path_from_manifest(self):
        photo = self.add_photo('Cámara.JPG')
        self.assertEqual(self.extract(self.discover())['no_metadata'], 1)
        self.assertEqual(MultimediaMetadata.query.one().path, normalize_path(photo))

    def test_reuses_compatible_embedded_metadata_for_identical_existing_sha(self):
        first = self.add_photo('a.jpg')
        second = self.add_photo('b.jpg')
        scope = self.discover()
        self.app.config['MULTIMEDIA_METADATA_BATCH_SIZE'] = 1
        for path in (first, second):
            info = path.stat()
            db.session.add(MultimediaFile(
                path=normalize_path(path),
                folder_path=str(self.media), filename=path.name, extension='.jpg',
                media_type='image', size_bytes=info.st_size, mtime_ns=info.st_mtime_ns,
                sha256='a' * 64, status='indexed',
            ))
        db.session.commit()
        self.assertEqual(self.extract(scope)['reused'], 1)
        self.assertEqual(len(self.calls), 1)
        self.assertEqual({row.sha256 for row in MultimediaMetadata.query.all()}, {'a' * 64})
        self.assertEqual(MultimediaMetadata.query.count(), 2)
        self.calls.clear()
        with patch('app.services.multimedia_metadata._reuse_content',
                   side_effect=AssertionError('unexpected duplicate lookup')):
            self.assertEqual(self.extract(scope)['reused'], 2)
        self.assertEqual(self.calls, [])

    def test_invalidates_on_discovery_change_and_rejects_old_generation(self):
        photo = self.add_photo('changes.jpg')
        old_scope = self.discover()
        self.extract(old_scope)
        photo.write_bytes(b'changed size')
        self.assertEqual(self.extract(old_scope)['outdated'], 1)
        scope = self.discover()
        self.assertEqual(MultimediaMetadata.query.one().status, 'outdated')
        with self.assertRaises(DiscoveryManifestError):
            self.extract(old_scope)
        self.assertEqual(self.extract(scope)['no_metadata'], 1)
        photo.unlink()
        self.discover()
        self.assertEqual(MultimediaMetadata.query.one().status, 'outdated')

    def test_detects_change_during_extraction(self):
        photo = self.add_photo('mid-read.jpg')
        scope = self.discover()

        def change_file():
            photo.write_bytes(b'different size after reading started')
            return [{'SourceFile': photo.as_posix(), 'EXIF:IFD0:ImageWidth': 100}]

        self.responses[(photo.name,)] = change_file
        self.assertEqual(self.extract(scope)['outdated'], 1)
        row = MultimediaMetadata.query.one()
        self.assertEqual(row.error_code, 'file_changed_during_extraction')
        self.assertIsNone(row.payload)

    def test_recovers_partial_batch_and_isolates_timeout(self):
        for name in ('a.jpg', 'b.jpg', 'c.jpg'):
            self.add_photo(name)
        scope = self.discover()
        good, slow, bad = (self.media / name for name in self.manifested_names(scope))
        self.responses[(good.name, slow.name, bad.name)] = 'timeout'
        self.responses[(slow.name, bad.name)] = [
            {'SourceFile': bad.as_posix(), 'ExifTool:Error': 'synthetic private message'},
            {'SourceFile': (self.media / 'unlisted.jpg').as_posix(), 'File:FileType': 'JPEG'},
        ]
        self.responses[(slow.name,)] = 'timeout'
        result = self.extract(scope)
        self.assertEqual((result['no_metadata'], result['error']), (1, 2))
        rows = {Path(row.path).name: row for row in MultimediaMetadata.query.all()}
        self.assertEqual(rows[slow.name].error_code, 'timeout')
        self.assertEqual(rows[bad.name].error_code, 'file_extraction_error')
        self.assertIsNone(rows[bad.name].payload)
        self.assertEqual(self.calls, [
            (good.name, slow.name, bad.name), (good.name,), (slow.name, bad.name), (slow.name,),
        ])

    def test_sha_reindexes_and_invalidates_changed_content(self):
        photo = self.add_photo('sha.jpg', b'first')
        scope = self.discover()
        sha_job = create_index_job(
            self.media, discovery_root_id=scope[0], discovery_generation=scope[1],
            discovery_folder_id=scope[2],
        )
        run_index_job(self.app, sha_job.id)
        self.extract(scope)
        metadata = MultimediaMetadata.query.one()
        self.assertEqual(metadata.sha256, MultimediaFile.query.one().sha256)
        original_info = photo.stat()
        photo.write_bytes(b'other')
        os.utime(photo, ns=(original_info.st_atime_ns, original_info.st_mtime_ns))
        sha_job = create_index_job(
            self.media, force_rehash=True, discovery_root_id=scope[0],
            discovery_generation=scope[1], discovery_folder_id=scope[2],
        )
        run_index_job(self.app, sha_job.id)
        db.session.expire_all()
        self.assertEqual(metadata.status, 'outdated')

    def test_duplicates_use_current_metadata_in_either_processing_order(self):
        first = self.add_photo('a.jpg')
        second = self.add_photo('b.jpg')
        scope = self.discover()
        names = self.manifested_names(scope)
        self.responses[names] = [
            {'SourceFile': path.as_posix(), 'EXIF:IFD0:ImageWidth': width,
             'EXIF:IFD0:ImageHeight': 50,
             'EXIF:ExifIFD:DateTimeOriginal': '2024:05:21 20:10:30'}
            for path, width in ((first, 100), (second, 200))
        ]
        self.assertEqual(self.extract(scope)['processed'], 2)
        digest = hashlib.sha256(b'synthetic').hexdigest()
        job = create_index_job(
            self.media, discovery_root_id=scope[0], discovery_generation=scope[1],
            discovery_folder_id=scope[2],
        )
        run_index_job(self.app, job.id)
        db.session.expire_all()

        def group(**kwargs):
            return get_duplicate_group_files({}, digest, **kwargs)

        def sizes(result):
            return [(row['width'], row['height'], row['captured_at']) for row in result['files']]

        missing = (None, None, None)
        before_sha = (100, 50, '2024-05-21T20:10:30')
        after_sha = (200, 50, '2024-05-21T20:10:30')
        self.assertEqual(sizes(group()), [before_sha, after_sha])
        first_metadata, second_metadata = MultimediaMetadata.query.order_by('path').all()
        self.assertIsNone(first_metadata.sha256)
        db.session.delete(second_metadata)
        db.session.commit()
        self.assertEqual(sizes(group()), [before_sha, missing])
        self.responses[(second.name,)] = [
            item for item in self.responses[names] if item['SourceFile'] == second.as_posix()
        ]
        self.assertEqual(self.extract(scope)['processed'], 1)
        second_metadata = MultimediaMetadata.query.filter_by(path=normalize_path(second)).one()
        self.assertEqual(second_metadata.sha256, digest)

        for field, invalid in (
            ('status', 'outdated'), ('profile_version', -1), ('sha256', 'a' * 64),
            ('size_bytes', -1), ('mtime_ns', -1), ('origin', 'sidecar'),
        ):
            with self.subTest(field=field):
                original = getattr(second_metadata, field)
                setattr(second_metadata, field, invalid)
                self.assertEqual(sizes(group()), [before_sha, missing])
                setattr(second_metadata, field, original)

        entry = MultimediaDiscoveredFile.query.filter_by(path=normalize_path(second)).one()
        entry.mtime_ns += 1
        self.assertEqual(sizes(group()), [before_sha, missing])
        entry.mtime_ns -= 1
        db.session.flush()
        statements = []

        def record_sql(conn, cursor, statement, params, context, executemany):
            statements.append(statement)

        engine = db.engine
        event.listen(engine, 'before_cursor_execute', record_sql)
        try:
            with patch.object(Path, 'open', side_effect=AssertionError('unexpected file read')):
                full_page = group()
                self.assertEqual(len(statements), 3)
                second_page = group(page=2, per_page=1)
                self.assertEqual(len(statements), 6)
        finally:
            event.remove(engine, 'before_cursor_execute', record_sql)
        self.assertEqual(full_page['total'], 2)
        self.assertEqual(second_page['total'], 2)
        self.assertEqual(sizes(full_page), [before_sha, after_sha])
        self.assertEqual(sizes(second_page), [after_sha])

    def test_startup_migration_reset_and_generic_write_protection(self):
        self.add_photo('reset.jpg')
        scope = self.discover()
        self.extract(scope)
        self.assertTrue({'multimedia_metadata', 'multimedia_metadata_job'} <= set(
            inspect(db.engine).get_table_names()
        ))
        upgrade(db.engine)
        self.assertFalse(_import_table_csv('MULTIMEDIA_METADATA', 'id\n1', True)['success'])
        self.assertFalse(_import_table_sql('multimedia_metadata_job', 'DELETE FROM multimedia_metadata')['success'])
        _import_table_sql('file_type', 'DELETE FROM "multimedia_metadata"')
        self.assertEqual(MultimediaMetadata.query.count(), 1)
        job = MultimediaMetadataJob(
            root_path=str(self.media), discovery_root_id=scope[0],
            discovery_generation=scope[1], discovery_folder_id=scope[2],
        )
        db.session.add(job)
        db.session.commit()
        with self.assertRaises(RuntimeError):
            clear_multimedia_inventory()
        job.status = 'interrupted'
        db.session.commit()
        result = clear_multimedia_inventory()
        db.session.expire_all()
        self.assertIn('multimedia_metadata', result['cleared_tables'])
        self.assertEqual(MultimediaMetadata.query.count(), 0)
        self.assertEqual(MultimediaMetadataJob.query.count(), 0)
