"""Dedicated metadata process and ExifTool child containment."""

import ctypes
from datetime import datetime
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
from threading import Thread
from time import monotonic, sleep

from app import db
from app.sqlite_runtime import sqlite_contention
from app.models.multimedia import MultimediaMetadataJob
from app.services.multimedia_folder_worker import _create_worker_app
from app.services.multimedia_metadata import MetadataError
from app.services.multimedia_metadata_jobs import (
    LEASE, _begin_write, finish_metadata_job, recover_metadata_jobs, run_metadata_job,
)
from app.services.multimedia_worker_process import process_start_identity, worker_python_executable

SETTINGS = ('MULTIMEDIA_EXIFTOOL', 'MULTIMEDIA_METADATA_BATCH_SIZE', 'MULTIMEDIA_METADATA_BATCH_TIMEOUT')


def _windows_job():
    from ctypes import wintypes

    class BasicLimits(ctypes.Structure):
        _fields_ = [
            ('process_time', ctypes.c_longlong), ('job_time', ctypes.c_longlong),
            ('flags', wintypes.DWORD), ('min_size', ctypes.c_size_t),
            ('max_size', ctypes.c_size_t), ('process_count', wintypes.DWORD),
            ('affinity', ctypes.c_size_t), ('priority', wintypes.DWORD),
            ('scheduling', wintypes.DWORD),
        ]

    class ExtendedLimits(ctypes.Structure):
        _fields_ = [
            ('basic', BasicLimits), ('io_counters', ctypes.c_ulonglong * 6),
            ('process_memory', ctypes.c_size_t), ('job_memory', ctypes.c_size_t),
            ('peak_process_memory', ctypes.c_size_t), ('peak_job_memory', ctypes.c_size_t),
        ]

    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
    kernel.CreateJobObjectW.restype = wintypes.HANDLE
    kernel.GetCurrentProcess.restype = wintypes.HANDLE
    kernel.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    kernel.AssignProcessToJobObject.restype = wintypes.BOOL
    kernel.SetInformationJobObject.argtypes = [
        wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD,
    ]
    kernel.SetInformationJobObject.restype = wintypes.BOOL
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    job = kernel.CreateJobObjectW(None, None)
    if not job:
        raise MetadataError('child_containment_unavailable')
    limits = ExtendedLimits()
    limits.basic.flags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    if (
        not kernel.SetInformationJobObject(job, 9, ctypes.byref(limits), ctypes.sizeof(limits))
        or not kernel.AssignProcessToJobObject(job, kernel.GetCurrentProcess())
    ):
        kernel.CloseHandle(job)
        raise MetadataError('child_containment_unavailable')
    # Keep the non-inheritable handle open until process exit.
    return job


def _contain_children():
    if os.name == 'nt':
        return _windows_job(), {}
    if sys.platform.startswith('linux'):
        libc = ctypes.CDLL(None, use_errno=True)
        parent_pid = os.getpid()

        def set_parent_death_signal():
            if libc.prctl(1, signal.SIGKILL, 0, 0, 0) != 0 or os.getppid() != parent_pid:
                os._exit(1)

        return None, {'preexec_fn': set_parent_death_signal}
    raise MetadataError('child_containment_unavailable')


def start_metadata_process(app, job_id):
    job = db.session.get(MultimediaMetadataJob, job_id)
    if job is None or job.status != 'pending' or not job.scan_token:
        raise MetadataError('job_not_pending')
    token = job.scan_token
    process = None
    claimed = False
    try:
        _begin_write()
        job = db.session.get(MultimediaMetadataJob, job_id, populate_existing=True)
        if (job is None or job.status != 'pending' or job.scan_token != token
                or job.worker_pid or job.heartbeat_at is not None):
            db.session.rollback()
            return
        job.heartbeat_at = job.updated_at = datetime.utcnow()
        job.lease_expires_at = job.heartbeat_at + LEASE
        db.session.commit()
        claimed = True
        environment = os.environ.copy()
        environment['MULTIMEDIA_METADATA_DATABASE_URI'] = db.engine.url.render_as_string(hide_password=False)
        environment['MULTIMEDIA_METADATA_SETTINGS'] = json.dumps({key: app.config[key] for key in SETTINGS})
        process = subprocess.Popen(
            [worker_python_executable(environment), '-m', 'app.services.multimedia_metadata_worker',
             str(job_id), token],
            cwd=str(Path(__file__).resolve().parents[2]), env=environment,
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            close_fds=True,
        )
        identity = process_start_identity(process.pid)
        if identity is None or process.poll() is not None:
            raise MetadataError('worker_identity_unverified')
        _begin_write()
        job = db.session.get(MultimediaMetadataJob, job_id, populate_existing=True)
        if job is None or job.status != 'pending' or job.scan_token != token or job.worker_pid:
            db.session.rollback()
            # The worker exits on a missing or invalid attempt registration.
            return
        job.worker_pid = process.pid
        job.worker_process_started_at = identity
        db.session.commit()
    except Exception as exc:
        db.session.rollback()
        if not claimed:
            raise
        if process is not None:
            if process.poll() is None:
                # This handle is from Popen and the child has not been registered.
                process.kill()
            process.wait()
        if sqlite_contention(exc):
            raise
        finish_metadata_job(job_id, token, 'failed', 'worker_start_failed')
        raise MetadataError('worker_start_failed') from None

    def reap():
        process.wait()
        from app.services.multimedia_automatic_sha import recover_automatic_sha

        with app.app_context():
            recover_metadata_jobs(reaped=(job_id, token, process.pid, identity))
            recover_automatic_sha(app)

    Thread(target=reap, name=f'metadata-watch-{job_id}', daemon=True).start()


def worker_main(job_id, token):
    app = _create_worker_app(os.environ['MULTIMEDIA_METADATA_DATABASE_URI'], existing_only=True)
    app.config.update(json.loads(os.environ['MULTIMEDIA_METADATA_SETTINGS']))
    deadline = monotonic() + 30
    pid = os.getpid()
    identity = process_start_identity(pid)
    while monotonic() < deadline:
        with app.app_context():
            job = db.session.get(MultimediaMetadataJob, job_id)
            if job is None or job.scan_token != token or job.status != 'pending':
                return 1
            if identity is not None and job.worker_pid == pid and job.worker_process_started_at == identity:
                break
        sleep(0.05)
    else:
        return 1
    try:
        _job_handle, process_options = _contain_children()
    except MetadataError as exc:
        with app.app_context():
            finish_metadata_job(job_id, token, 'failed', str(exc))
        return 1
    run_metadata_job(app, job_id, token, process_options, abort_worker=os._exit)
    return 0


if __name__ == '__main__':
    raise SystemExit(worker_main(int(sys.argv[1]), sys.argv[2]))
