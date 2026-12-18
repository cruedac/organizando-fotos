import hashlib
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import datetime, timedelta
from unittest.mock import patch
from uuid import uuid4

from sqlalchemy import create_engine

from app import db
from app.models.database import FileType
from app.models.multimedia import (
    MultimediaDiscoveryJob, MultimediaDuplicateReview, MultimediaFile, MultimediaFolder,
    MultimediaIndexJob, MultimediaOperationLock,
)
from app.routes.photos import bp
from app.services.multimedia_automatic_sha import recover_automatic_sha
from app.services.multimedia_folder_discovery import (
    create_discovery_job, register_discovery_root, run_discovery_job,
)
from app.services.multimedia_folder_worker import _create_worker_app
from app.services.multimedia_index_jobs import (
    IndexJobConflict, create_index_job, recover_expired_index_jobs, resume_index_job, stop_index_job,
)
from app.services.multimedia_indexer import calculate_sha256, normalize_path, run_index_job
from app.services.multimedia_operation_lock import acquire_operation_lock
from app.services.multimedia_worker_process import process_identity_matches, terminate_process
from migrations.add_sha_worker import upgrade


class ShaProcessTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name)
        self.root = self.base / 'media'
        self.root.mkdir()
        for name in ('a.mp3', 'b.mp3', 'c.mp3'):
            (self.root / name).write_bytes(name.encode())
        self.uri = 'sqlite:///' + (self.base / 'fixture.db').as_posix()
        self.app = _create_worker_app(self.uri)
        self.app.config.update(TESTING=True, MULTIMEDIA_WORKER_LOG_DIR=self.base / 'logs')
        self.app.register_blueprint(bp)
        with self.app.app_context():
            db.create_all()
            engine = db.engine
            db.session.add(FileType(type='audio', extension='.mp3'))
            db.session.commit()
            root_id = register_discovery_root(str(self.root)).id
            discovery_id = create_discovery_job(root_id, automatic_sha_path=normalize_path(self.root)).id
            run_discovery_job(self.app, discovery_id)
            discovery = db.session.get(MultimediaDiscoveryJob, discovery_id)
            self.assertEqual(discovery.status, 'completed')
            self.discovery_id = discovery.id
            folder = MultimediaFolder.query.filter_by(root_id=root_id, parent_id=None).one()
            self.scope = dict(discovery_root_id=root_id, discovery_generation=discovery.generation,
                              discovery_folder_id=folder.id)
        self.addCleanup(engine.dispose)

    def new_job(self, **kwargs):
        with self.app.app_context():
            return create_index_job(self.root, **self.scope, **kwargs).id

    def state(self, job_id):
        with self.app.app_context():
            job = db.session.get(MultimediaIndexJob, job_id)
            return job.status, job.worker_pid, job.worker_process_started_at, job.scan_token, job.files_processed

    def wait_for(self, condition):
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            if condition():
                return
            time.sleep(.04)
        self.fail('Tiempo de espera agotado')

    def helper(self, source, *args):
        env = os.environ.copy()
        env['MULTIMEDIA_WORKER_LOG_DIR'] = str(self.base / 'logs')
        return subprocess.run([sys.executable, '-B', '-c', source, self.uri, *map(str, args)],
                              env=env, capture_output=True, timeout=15, text=True, check=True)

    @unittest.skipUnless(os.name == 'nt', 'Windows process lifecycle')
    def test_worker_outlives_launcher_and_two_flask_observers_then_recovers_if_killed(self):
        gate = self.base / 'started'
        release = self.base / 'release'
        job_id = self.new_job()
        launcher = """
import sys, subprocess
from app.services.multimedia_folder_worker import _create_worker_app
from app.services.multimedia_index_worker import start_index_process
app = _create_worker_app(sys.argv[1])
original_popen = subprocess.Popen
worker = '''
import sys, time
from pathlib import Path
from app.services import multimedia_indexer as service
from app.services.multimedia_index_worker import worker_main
original = service.calculate_sha256
def hold(*args, **kwargs):
    Path(sys.argv[3]).touch()
    deadline = time.monotonic() + 15
    while not Path(sys.argv[4]).exists() and time.monotonic() < deadline:
        time.sleep(.03)
    if not Path(sys.argv[4]).exists():
        raise OSError("test gate timeout")
    return original(*args, **kwargs)
service.calculate_sha256 = hold
raise SystemExit(worker_main(int(sys.argv[1]), sys.argv[2]))
'''
def launch(args, **kw):
    return original_popen([args[0], '-B', '-c', worker, *args[-2:], *sys.argv[3:]], **kw)
subprocess.Popen = launch
with app.app_context():
    start_index_process(app, int(sys.argv[2]))
"""
        self.helper(launcher, job_id, gate, release)
        self.wait_for(gate.exists)
        status, pid, identity, token, _ = self.state(job_id)
        self.assertEqual(status, 'running')
        self.assertTrue(process_identity_matches(pid, identity))
        self.addCleanup(terminate_process, pid, identity)
        with self.app.app_context():
            row = db.session.get(MultimediaIndexJob, job_id)
            row.lease_expires_at = datetime.utcnow() - timedelta(seconds=1)
            db.session.commit()
        observer = """
import sys
from app import db
from app.models.multimedia import MultimediaIndexJob
from app.routes.photos import bp
from app.services.multimedia_folder_worker import _create_worker_app
from app.services.multimedia_index_jobs import recover_expired_index_jobs
app = _create_worker_app(sys.argv[1])
app.register_blueprint(bp)
job_id = int(sys.argv[2])
with app.app_context():
    job = db.session.get(MultimediaIndexJob, job_id)
    before, root_id = job.updated_at, job.discovery_root_id
    assert recover_expired_index_jobs() == 0
    response = app.test_client().get('/photos/api/inventory/jobs/' + str(job_id))
    assert response.status_code == 200 and response.json['worker_alive'] is True
    assert response.json['persisted_status'] == 'running'
    assert app.test_client().get('/photos/api/inventory/dashboard/jobs',
        query_string={'root_id': root_id}).status_code == 200
    assert db.session.get(MultimediaIndexJob, job_id).updated_at == before
"""
        self.helper(observer, job_id)
        self.helper(observer, job_id)
        release.touch()
        self.wait_for(lambda: self.state(job_id)[0] == 'completed')
        self.assertEqual(self.state(job_id)[4], 3)

        gate.unlink()
        release.unlink()
        second = self.new_job(force_rehash=True)
        self.helper(launcher, second, gate, release)
        self.wait_for(gate.exists)
        _, pid, identity, token, _ = self.state(second)
        self.addCleanup(terminate_process, pid, identity)
        self.assertTrue(terminate_process(pid, identity))
        response = self.app.test_client().get(f'/photos/api/inventory/jobs/{second}')
        self.assertEqual(response.json['persisted_status'], 'running')
        self.assertEqual(response.json['status'], 'worker_lost')
        with self.app.app_context():
            self.assertEqual(recover_expired_index_jobs(), 1)
            self.assertEqual(MultimediaOperationLock.query.count(), 0)
        self.assertEqual(self.state(second)[0], 'interrupted')

    def test_stop_and_resume_forced_checkpoint_and_normal_reuse(self):
        job_id = self.new_job(force_rehash=True)
        def stop_during_second(path, *args, **kwargs):
            if path.name == 'b.mp3':
                with self.app.app_context():
                    stop_index_job(job_id)
            return calculate_sha256(path, *args, **kwargs)

        with patch('app.services.multimedia_indexer.calculate_sha256', side_effect=stop_during_second):
            run_index_job(self.app, job_id)
        self.assertEqual(self.state(job_id)[0::4], ('stopped', 1))
        with self.app.app_context():
            first = MultimediaFile.query.one()
            db.session.add(MultimediaDuplicateReview(file_id=first.id, sha256=first.sha256, decision='keep'))
            db.session.commit()
            resume_index_job(job_id)
        with patch('app.services.multimedia_indexer.calculate_sha256', wraps=calculate_sha256) as reads:
            run_index_job(self.app, job_id)
        self.assertEqual([call.args[0].name for call in reads.call_args_list], ['b.mp3', 'c.mp3'])
        self.assertEqual(self.state(job_id)[0::4], ('completed', 3))
        normal = self.new_job()
        with patch('app.services.multimedia_indexer.calculate_sha256', wraps=calculate_sha256) as reads:
            run_index_job(self.app, normal)
        reads.assert_not_called()
        with self.app.app_context():
            self.assertEqual(MultimediaDuplicateReview.query.one().decision, 'keep')
            self.assertEqual(db.session.get(MultimediaIndexJob, normal).files_skipped, 3)
            self.assertEqual({row.sha256 for row in MultimediaFile.query.all()},
                             {hashlib.sha256(x.encode()).hexdigest() for x in ('a.mp3', 'b.mp3', 'c.mp3')})

    def test_uncertain_identity_reuse_and_stale_token_are_fenced(self):
        job_id = self.new_job()
        def change_owner(path, *args, **kwargs):
            with self.app.app_context():
                job = db.session.get(MultimediaIndexJob, job_id)
                lock = MultimediaOperationLock.query.one()
                job.scan_token = lock.scan_token = str(uuid4())
                job.lease_expires_at = datetime.utcnow() - timedelta(seconds=1)
                db.session.commit()
            return calculate_sha256(path, *args, **kwargs)

        old_token = self.state(job_id)[3]
        with patch('app.services.multimedia_indexer.calculate_sha256', side_effect=change_owner):
            run_index_job(self.app, job_id)
        with self.app.app_context():
            self.assertEqual(MultimediaFile.query.count(), 0)
            job = db.session.get(MultimediaIndexJob, job_id)
            self.assertEqual(job.status, 'running')
            self.assertEqual(job.files_processed, 0)
            self.assertNotEqual(job.scan_token, old_token)
            self.assertEqual(MultimediaOperationLock.query.one().scan_token, job.scan_token)
            with patch('app.services.multimedia_index_jobs.process_is_running', return_value=None):
                self.assertEqual(recover_expired_index_jobs(), 0)
                response = self.app.test_client().get(f'/photos/api/inventory/jobs/{job_id}')
                self.assertEqual(response.json['status'], 'identity_unverified')
                self.assertEqual(MultimediaOperationLock.query.count(), 1)
            job.worker_process_started_at += 1
            db.session.commit()
            self.assertEqual(recover_expired_index_jobs(), 1)
            self.assertEqual(MultimediaOperationLock.query.count(), 0)

    def test_automatic_intent_waits_for_metadata_and_is_idempotent(self):
        with self.app.app_context():
            acquire_operation_lock(str(self.root), 'metadata', 7, 'metadata-fixture')
            db.session.commit()
            with self.assertRaises(IndexJobConflict):
                create_index_job(self.root, **self.scope)
            target = 'app.services.multimedia_automatic_sha.start_index_process'
            with patch(target) as launch:
                recover_automatic_sha(self.app)
                launch.assert_not_called()
                self.assertEqual(MultimediaIndexJob.query.count(), 0)
                MultimediaOperationLock.query.delete()
                db.session.commit()
                recover_automatic_sha(self.app)
                queued = MultimediaIndexJob.query.one()
                self.assertEqual(queued.automatic_discovery_job_id, self.discovery_id)
                job_id = queued.id
                initial = queued.scan_token
                queued.lease_expires_at = datetime.utcnow() - timedelta(seconds=1)
                db.session.commit()
                recover_automatic_sha(self.app)
                queued = MultimediaIndexJob.query.one()
                self.assertEqual(queued.id, job_id)
                self.assertEqual(queued.scan_token, initial)
                self.assertEqual(MultimediaOperationLock.query.one().scan_token, queued.scan_token)
                stop_index_job(job_id)
                queued = db.session.get(MultimediaIndexJob, job_id)
                queued.status = 'interrupted'
                db.session.commit()
                launch.reset_mock()
                recover_automatic_sha(self.app)
                launch.assert_not_called()
            first = self.new_job(request_key='same-request')
            self.assertEqual(self.new_job(request_key='same-request'), first)

    def test_additive_migration_repeats_and_preserves_rows(self):
        engine = create_engine('sqlite:///' + (self.base / 'legacy.db').as_posix())
        self.addCleanup(engine.dispose)
        with engine.begin() as conn:
            conn.exec_driver_sql('CREATE TABLE multimedia_index_job (id INTEGER PRIMARY KEY, status TEXT, scan_token TEXT)')
            conn.exec_driver_sql("INSERT INTO multimedia_index_job VALUES (2,'interrupted','legacy')")
            conn.exec_driver_sql('CREATE TABLE multimedia_file (width INTEGER)')
            conn.exec_driver_sql('INSERT INTO multimedia_file VALUES (640)')
        upgrade(engine)
        upgrade(engine)
        with engine.connect() as conn:
            self.assertEqual(conn.exec_driver_sql(
                'SELECT id,status,scan_token,pass_token FROM multimedia_index_job'
            ).one(), (2, 'interrupted', 'legacy', None))
            self.assertEqual(conn.exec_driver_sql('SELECT width FROM multimedia_file').scalar(), 640)

    def test_historical_pending_job_gets_a_safe_pass_mark(self):
        job_id = self.new_job()
        with self.app.app_context():
            db.session.get(MultimediaIndexJob, job_id).pass_token = None
            db.session.commit()
        run_index_job(self.app, job_id)
        with self.app.app_context():
            job = db.session.get(MultimediaIndexJob, job_id)
            self.assertEqual(job.status, 'completed')
            self.assertTrue(job.pass_token)
            self.assertEqual({row.last_seen_token for row in MultimediaFile.query.all()}, {job.pass_token})
            self.assertEqual(MultimediaFile.query.filter_by(status='indexed').count(), 3)
