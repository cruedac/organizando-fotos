"""Metadata job lifecycle and atomic checkpoints."""

from datetime import datetime, timedelta
import os
from pathlib import Path
from time import monotonic
from uuid import uuid4

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError

from app import db
from app.models.multimedia import MultimediaFolder, MultimediaMetadataCheckpoint, MultimediaMetadataJob, MultimediaRoot
from app.services.multimedia_indexer import DiscoveryManifestError
from app.services.multimedia_metadata import MetadataError, extract_metadata
from app.services.multimedia_operation_lock import acquire_operation_lock, release_operation_lock
from app.services.multimedia_worker_process import process_is_running, process_start_identity
from app.services.multimedia_diagnostics import describe_error

ACTIVE = ('pending', 'running', 'stopping')
RESUMABLE = ('stopped', 'interrupted', 'failed', 'completed_with_errors')
LEASE = timedelta(seconds=30)
HEARTBEAT_SECONDS = 2
COUNTER_FIELDS = {
    'processed': 'files_extracted',
    'reused': 'files_skipped',
    'no_metadata': 'files_without_metadata',
    'error': 'files_with_errors',
}


class MetadataLeaseLost(MetadataError):
    pass


class MetadataInterrupted(MetadataError):
    pass


def _begin_write():
    db.session.connection().exec_driver_sql('BEGIN IMMEDIATE')


def _current_job(job_id):
    return db.session.get(MultimediaMetadataJob, job_id, populate_existing=True)


def _active_source(root_id, generation, folder_id):
    from app.services.multimedia_explorer import ExplorerGenerationChanged, ExplorerNotFound, folder_scope

    try:
        return folder_scope(folder_id, root_id, generation)
    except (ExplorerGenerationChanged, ExplorerNotFound) as exc:
        raise ValueError('La generación seleccionada ya no está activa.') from exc


def _queue(job, registered_path):
    now = datetime.utcnow()
    job.status = 'pending'
    job.scan_token = str(uuid4())
    job.lease_expires_at = now + LEASE
    job.heartbeat_at = None
    job.cancel_requested_at = None
    job.worker_pid = None
    job.worker_process_started_at = None
    job.error_code = None
    job.diagnostic = None
    job.finished_at = None
    job.updated_at = now
    db.session.flush()
    acquire_operation_lock(registered_path, 'metadata', job.id, job.scan_token)


def create_metadata_job(root_id, generation, folder_id, *, force=False):
    from app.services.multimedia_explorer import folder_ids

    recover_metadata_jobs()
    try:
        folder, snapshot = _active_source(root_id, generation, folder_id)
        total = db.session.scalar(select(func.coalesce(func.sum(MultimediaFolder.direct_media_file_count), 0)).where(
            MultimediaFolder.id.in_(folder_ids(folder, snapshot)),
        ))
        db.session.rollback()
        _begin_write()
        folder, snapshot = _active_source(root_id, generation, folder_id)
        job = MultimediaMetadataJob(
            root_path=folder.path, discovery_root_id=root_id,
            discovery_generation=generation, discovery_folder_id=folder_id,
            force_extraction=force,
            files_found=total,
        )
        db.session.add(job)
        _queue(job, snapshot['root_path'])
        db.session.commit()
        return job
    except IntegrityError:
        db.session.rollback()
        raise MetadataError('overlapping_operation') from None
    except Exception:
        db.session.rollback()
        raise


def _finish(job, status, code=None, *, abandoned=False):
    now = datetime.utcnow()
    if job.attempt_started_at:
        end = (job.heartbeat_at or job.attempt_started_at) if abandoned else now
        job.elapsed_seconds += max(0, (end - job.attempt_started_at).total_seconds())
    job.attempt_started_at = None
    job.status = status
    job.error_code = code
    job.updated_at = now
    job.finished_at = now
    job.current_folder = None
    job.worker_pid = None
    job.worker_process_started_at = None
    job.lease_expires_at = None
    release_operation_lock(job.scan_token)


def finish_metadata_job(job_id, token, status, code=None, diagnostic=None):
    try:
        _begin_write()
        job = _current_job(job_id)
        if job is None or job.scan_token != token or job.status not in ACTIVE:
            db.session.rollback()
            return
        if job.cancel_requested_at:
            status, code = 'stopped', 'requested_stop'
        _finish(job, status, code)
        job.diagnostic = diagnostic
        if diagnostic is not None:
            diagnostic['current_batch'] = job.current_batch
            diagnostic['last_confirmed_batch'] = job.last_confirmed_batch
        db.session.commit()
    except Exception:
        db.session.rollback()
        raise


def recover_metadata_jobs(*, reaped=None):
    now = datetime.utcnow()
    abandoned = []
    for job in MultimediaMetadataJob.query.filter(MultimediaMetadataJob.status.in_(ACTIVE)):
        identity = (job.id, job.scan_token, job.worker_pid, job.worker_process_started_at)
        if identity == reaped:
            dead = True
        elif job.worker_pid is None:
            dead = job.scan_token and (job.lease_expires_at is None or job.lease_expires_at <= now)
        else:
            dead = process_is_running(job.worker_pid, job.worker_process_started_at) is False
        if dead:
            abandoned.append(identity)
    db.session.rollback()
    for job_id, token, pid, identity in abandoned:
        try:
            _begin_write()
            job = _current_job(job_id)
            if (
                job is not None and job.scan_token == token and job.status in ACTIVE
                and job.worker_pid == pid and job.worker_process_started_at == identity
                and (pid is not None or job.lease_expires_at is None or job.lease_expires_at <= now)
            ):
                if job.cancel_requested_at:
                    _finish(job, 'stopped', 'requested_stop', abandoned=True)
                else:
                    _finish(job, 'interrupted', 'worker_lost', abandoned=True)
                db.session.commit()
            else:
                db.session.rollback()
        except Exception:
            db.session.rollback()
            raise


def stop_metadata_job(job_id):
    recover_metadata_jobs()
    try:
        _begin_write()
        job = _current_job(job_id)
        if job is None:
            db.session.rollback()
            return None
        if job.status in ACTIVE:
            job.cancel_requested_at = job.cancel_requested_at or datetime.utcnow()
            job.updated_at = datetime.utcnow()
            if job.worker_pid is None:
                _finish(job, 'stopped', 'requested_stop')
            else:
                job.status = 'stopping'
        db.session.commit()
        return job
    except Exception:
        db.session.rollback()
        raise


def resume_metadata_job(job_id):
    recover_metadata_jobs()
    try:
        _begin_write()
        job = _current_job(job_id)
        if job is None:
            db.session.rollback()
            return None
        if job.status not in RESUMABLE:
            raise MetadataError('job_not_resumable')
        _, snapshot = _active_source(job.discovery_root_id, job.discovery_generation, job.discovery_folder_id)
        deleted = MultimediaMetadataCheckpoint.query.filter_by(job_id=job_id, outcome='error').delete()
        job.files_processed -= deleted
        job.files_with_errors = 0
        _queue(job, snapshot['root_path'])
        db.session.commit()
        return job
    except IntegrityError:
        db.session.rollback()
        raise MetadataError('overlapping_operation') from None
    except Exception:
        db.session.rollback()
        raise


class MetadataJobControl:
    def __init__(self, job_id, token, process_options, abort_worker=None):
        self.job_id = job_id
        self.token = token
        self.process_options = process_options
        self.abort_worker = abort_worker
        self.last_heartbeat = 0
        self.root = None
        self.phase = 'preparation'
        self.current_file_id = None

    def _require_running(self, scan_token, status, cancel_requested_at):
        if scan_token != self.token or status not in ('running', 'stopping'):
            raise MetadataLeaseLost('worker_lease_lost')
        if cancel_requested_at:
            raise MetadataInterrupted('requested_stop')

    def _check_root(self):
        try:
            available = self.root is not None and self.root.is_dir()
        except OSError:
            available = False
        if not available:
            raise MetadataInterrupted('source_unavailable')

    def poll(self):
        table = MultimediaMetadataJob.__table__
        with db.engine.connect() as connection:
            row = connection.execute(select(
                table.c.scan_token, table.c.status, table.c.cancel_requested_at,
            ).where(table.c.id == self.job_id)).first()
            if row is None:
                raise MetadataLeaseLost('worker_lease_lost')
            self._require_running(*row)
        if monotonic() - self.last_heartbeat >= HEARTBEAT_SECONDS:
            now = datetime.utcnow()
            with db.engine.begin() as connection:
                connection.execute(table.update().where(
                    table.c.id == self.job_id, table.c.scan_token == self.token,
                    table.c.status == 'running', table.c.cancel_requested_at.is_(None),
                ).values(heartbeat_at=now, lease_expires_at=now + LEASE, updated_at=now))
            self.last_heartbeat = monotonic()

    def _job_for_write(self):
        with db.session.no_autoflush:
            job = _current_job(self.job_id)
        if job is None:
            raise MetadataLeaseLost('worker_lease_lost')
        self._require_running(job.scan_token, job.status, job.cancel_requested_at)
        return job

    def initialize(self, root, total):
        self.root = root
        self._check_root()
        _begin_write()
        job = self._job_for_write()
        if job.files_processed > total or (job.files_processed and job.files_found != total):
            raise MetadataError('manifest_count_changed')
        job.files_found = total
        db.session.commit()

    def prepare(self, batch):
        self.phase = 'preparation'
        self.current_file_id = batch[0].id
        self._check_root()
        self.poll()
        done = set(db.session.scalars(select(MultimediaMetadataCheckpoint.file_id).where(
            MultimediaMetadataCheckpoint.job_id == self.job_id,
            MultimediaMetadataCheckpoint.file_id.in_([record.id for record in batch]),
        )))
        remaining = [record for record in batch if record.id not in done]
        db.session.rollback()
        if remaining:
            _begin_write()
            job = self._job_for_write()
            job.current_folder = str(Path(remaining[0].path).parent)
            job.current_batch += 1
            db.session.commit()
        return remaining

    def before_commit(self):
        self._check_root()

    def checkpoint(self, outcomes):
        job = self._job_for_write()
        for file_id, outcome, error_code, warnings in outcomes:
            db.session.add(MultimediaMetadataCheckpoint(
                job_id=job.id, file_id=file_id, outcome=outcome,
                error_code=error_code, warning_count=warnings,
            ))
            field = COUNTER_FIELDS[outcome]
            setattr(job, field, getattr(job, field) + 1)
            job.warnings_count += warnings
        job.files_processed += len(outcomes)
        job.last_confirmed_batch = job.current_batch
        job.heartbeat_at = job.updated_at = datetime.utcnow()
        job.lease_expires_at = job.heartbeat_at + LEASE


def run_metadata_job(app, job_id, token, process_options=None, *, abort_worker=None):
    with app.app_context():
        control = None
        try:
            _begin_write()
            job = _current_job(job_id)
            if (
                job is None or job.scan_token != token or job.status != 'pending'
                or job.worker_pid != os.getpid()
                or not job.worker_process_started_at
                or job.worker_process_started_at != process_start_identity(os.getpid())
            ):
                db.session.rollback()
                return
            scope = (job.discovery_root_id, job.discovery_generation, job.discovery_folder_id)
            force = job.force_extraction
            now = datetime.utcnow()
            job.status = 'running'
            job.started_at = job.started_at or now
            job.attempt_started_at = job.heartbeat_at = job.updated_at = now
            job.lease_expires_at = now + LEASE
            db.session.commit()
            control = MetadataJobControl(job_id, token, process_options, abort_worker)
            extract_metadata(*scope, force=force, control=control)
            job = _current_job(job_id)
            status = 'completed_with_errors' if job.files_with_errors else 'completed'
            finish_metadata_job(job_id, token, status, 'file_errors' if job.files_with_errors else None)
        except MetadataLeaseLost:
            db.session.rollback()
        except MetadataInterrupted as exc:
            db.session.rollback()
            finish_metadata_job(job_id, token, 'interrupted', str(exc))
        except DiscoveryManifestError:
            db.session.rollback()
            finish_metadata_job(job_id, token, 'failed', 'active_manifest_unavailable')
        except Exception as exc:
            db.session.rollback()
            # Only the engine's fixed codes are suitable for monitoring.
            code = str(exc) if type(exc) is MetadataError else 'extraction_failed'
            diagnostic = describe_error(exc.__cause__ or exc, control.phase if control else 'startup')
            diagnostic['file_id'] = control.current_file_id if control else None
            finish_metadata_job(job_id, token, 'failed', code, diagnostic)


def serialize_metadata_job(job):
    now = datetime.utcnow()
    elapsed = job.elapsed_seconds
    if job.attempt_started_at:
        elapsed += max(0, (now - job.attempt_started_at).total_seconds())
    pending = max(0, job.files_found - job.files_processed)
    speed = job.files_processed / elapsed if elapsed > 0 else None
    observed_state = job.status
    worker_alive = None
    if job.status in ACTIVE and job.worker_pid is not None:
        worker_alive = process_is_running(job.worker_pid, job.worker_process_started_at)
        if worker_alive is None:
            observed_state = 'identity_unverified'
        elif job.lease_expires_at and job.lease_expires_at < now:
            observed_state = 'stalled' if worker_alive else 'worker_lost'
    return {
        'id': job.id, 'root_id': job.discovery_root_id, 'generation': job.discovery_generation,
        'folder_id': job.discovery_folder_id, 'path': job.root_path, 'force': job.force_extraction,
        'status': job.status, 'worker_state': observed_state, 'worker_alive': worker_alive,
        'files_total': job.files_found, 'files_pending': pending,
        'files_extracted': job.files_extracted, 'files_reused': job.files_skipped,
        'files_without_metadata': job.files_without_metadata, 'files_errors': job.files_with_errors,
        'warnings': job.warnings_count, 'files_processed': job.files_processed,
        'percent': round(100 * job.files_processed / job.files_found, 2) if job.files_found
        else (100 if job.status == 'completed' else 0),
        'current_folder': job.current_folder, 'current_batch': job.current_batch,
        'elapsed_seconds': round(elapsed, 2),
        'files_per_second': round(speed, 2) if speed is not None else None,
        'eta_seconds': round(pending / speed, 2)
        if speed and job.files_processed and job.current_batch >= 2 and pending
        and job.status == 'running' and observed_state == 'running'
        else None,
        'heartbeat_at': job.heartbeat_at.isoformat() + 'Z' if job.heartbeat_at else None,
        'reason': 'requested_stop' if job.status == 'stopping' else job.error_code,
        'diagnostic': job.diagnostic, 'last_confirmed_batch': job.last_confirmed_batch,
        'resumable': job.status in RESUMABLE, 'stoppable': job.status in ACTIVE,
    }
