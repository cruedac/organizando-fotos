"""Independent SHA process. Flask only launches it and observes its exit."""
import json
import os
from datetime import datetime
from pathlib import Path
import subprocess
import sys
from threading import Thread
from time import monotonic, sleep

from app import db
from app.sqlite_runtime import sqlite_contention
from app.models.multimedia import MultimediaIndexJob, MultimediaVisualJob
from app.services.multimedia_folder_worker import _create_worker_app
from app.services.multimedia_index_jobs import (
    INDEX_LEASE, begin_index_write, finish_index_attempt, index_lock,
    recover_expired_index_jobs, validate_index_scope,
)
from app.services.multimedia_indexer import run_index_job
from app.services.multimedia_worker_activity import record_worker_event, worker_activity_directory
from app.services.multimedia_worker_process import process_start_identity, worker_python_executable


def _worker_services(kind):
    if kind == 'visual':
        from app.services.visual_indexer import (
            finish_visual_attempt, recover_expired_visual_jobs, run_visual_job,
            validate_visual_scope, visual_lock,
        )
        return MultimediaVisualJob, visual_lock, validate_visual_scope, finish_visual_attempt, recover_expired_visual_jobs, run_visual_job
    return MultimediaIndexJob, index_lock, validate_index_scope, finish_index_attempt, recover_expired_index_jobs, run_index_job


def start_index_process(app, job_id, *, kind='inventory'):
    model, lock, validate, finish, recover, _ = _worker_services(kind)
    begin_index_write()
    job = db.session.get(model, job_id)
    if (job is None or job.status != 'pending' or job.worker_pid is not None
            or job.phase == 'launching_worker'):
        db.session.rollback()
        return
    token = job.scan_token
    if lock(job) is None:
        db.session.rollback()
        return
    claimed = False
    try:
        validate(job)
        job.phase = 'launching_worker'
        job.updated_at = datetime.utcnow()
        job.lease_expires_at = job.updated_at + INDEX_LEASE
        db.session.commit()
        claimed = True
        environment = os.environ.copy()
        environment['MULTIMEDIA_JOB_TYPE'] = kind
        environment['MULTIMEDIA_VISUAL_SETTINGS'] = json.dumps({key: app.config[key] for key in ('VISUAL_JOB_BATCH_SIZE', 'VISUAL_MAX_IMAGE_PIXELS') if key in app.config})
        environment['MULTIMEDIA_SHA_DATABASE_URI'] = db.engine.url.render_as_string(hide_password=False)
        environment['MULTIMEDIA_WORKER_LOG_DIR'] = str(worker_activity_directory(app))
        flags = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP if os.name == 'nt' else 0
        process = subprocess.Popen(
            [worker_python_executable(environment), '-m', 'app.services.multimedia_index_worker', str(job_id), token],
            cwd=str(Path(__file__).resolve().parents[2]), env=environment,
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            close_fds=True, creationflags=flags, start_new_session=os.name != 'nt',
        )
        identity = process_start_identity(process.pid)
        if identity is None or process.poll() is not None:
            raise RuntimeError('No se pudo confirmar la identidad del worker recién lanzado.')
        begin_index_write()
        job = db.session.get(model, job_id)
        if (job is None or job.scan_token != token or job.status != 'pending'
                or job.phase != 'launching_worker' or lock(job) is None):
            db.session.rollback()
            return
        job.worker_pid, job.worker_process_started_at = process.pid, identity
        job.phase = 'waiting_for_confirmation'
        job.updated_at = datetime.utcnow()
        job.lease_expires_at = job.updated_at + INDEX_LEASE
        db.session.commit()
    except Exception as exc:
        db.session.rollback()
        if not claimed or sqlite_contention(exc):
            raise
        begin_index_write()
        job = db.session.get(model, job_id)
        if (job is not None and job.status == 'pending' and job.scan_token == token
                and job.worker_pid is None and lock(job) is not None):
            finish(job, 'failed', 'worker_start_failed', str(exc)[:1000])
            db.session.commit()
            record_worker_event(kind, job_id, 'error', 'worker_start_failed', message=str(exc)[:1000])
        else:
            db.session.rollback()
        # A child which never received a matching registration exits by itself.
        return

    def reap():
        process.wait()
        from app.services.multimedia_automatic_sha import recover_automatic_sha

        with app.app_context():
            recover(reaped=(job_id, token, process.pid, identity))
            recover_automatic_sha(app)

    Thread(target=reap, name=f'{kind}-watch-{job_id}', daemon=True).start()


def worker_main(job_id, token):
    model, _, _, _, _, run = _worker_services(os.environ.get('MULTIMEDIA_JOB_TYPE', 'inventory'))
    app = _create_worker_app(os.environ['MULTIMEDIA_SHA_DATABASE_URI'], existing_only=True)
    app.config.update(json.loads(os.environ.get('MULTIMEDIA_VISUAL_SETTINGS', '{}')))
    pid = os.getpid()
    identity = process_start_identity(pid)
    if identity is None:
        return 1
    deadline = monotonic() + 30
    while monotonic() < deadline:
        with app.app_context():
            job = db.session.get(model, job_id)
            if job is None or job.scan_token != token or job.status not in ('pending', 'stopping'):
                return 1
            if (job.worker_pid, job.worker_process_started_at) == (pid, identity):
                break
        sleep(.05)
    else:
        return 1
    run(app, job_id, token)
    return 0


if __name__ == '__main__':
    raise SystemExit(worker_main(int(sys.argv[1]), sys.argv[2]))
