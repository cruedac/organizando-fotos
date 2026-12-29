"""Persist SHA attempt ownership and transitions in SQLite."""
from datetime import datetime, timedelta
from pathlib import Path
from uuid import uuid4

from sqlalchemy.exc import IntegrityError

from app import db
from app.models.multimedia import MultimediaFolder, MultimediaIndexJob, MultimediaOperationLock, MultimediaRoot
from app.services.multimedia_operation_lock import acquire_operation_lock, paths_overlap
from app.services.multimedia_worker_activity import record_worker_event
from app.services.multimedia_worker_process import process_is_running


INDEX_ACTIVE = ('pending', 'running', 'stopping')
INDEX_RESUMABLE = ('interrupted', 'failed', 'stopped', 'completed_with_errors')
INDEX_LEASE = timedelta(seconds=120)


class IndexJobConflict(RuntimeError):
    pass


def begin_index_write():
    db.session.rollback()
    db.session.connection().exec_driver_sql('BEGIN IMMEDIATE')


def index_lock(job, kind='inventory'):
    lock = MultimediaOperationLock.query.filter_by(
        job_type=kind, job_id=job.id, scan_token=job.scan_token,
    ).one_or_none()
    return lock if lock is not None and paths_overlap(lock.root_path, job.root_path) else None


def validate_index_scope(job):
    from app.services.multimedia_indexer import DiscoveryManifestError

    root = db.session.get(MultimediaRoot, job.discovery_root_id)
    if root is None or root.active_generation != job.discovery_generation:
        raise DiscoveryManifestError('La generación SHA ya no está activa.')
    folder = db.session.get(MultimediaFolder, job.discovery_folder_id)
    if (folder is None or folder.root_id != root.id
            or folder.discovery_generation != root.active_generation or folder.path != job.root_path):
        raise DiscoveryManifestError('El ámbito de SHA ya no es válido.')
    return root


def index_worker_state(job):
    if job.status not in INDEX_ACTIVE:
        return False
    return process_is_running(job.worker_pid, job.worker_process_started_at)


def index_waiting_for_lock(root_path):
    return any(lock.job_type == 'inventory' or paths_overlap(root_path, lock.root_path)
               for lock in MultimediaOperationLock.query.all())


def finish_index_attempt(job, status, phase, message=None, *, kind='inventory'):
    """The caller must validate the exact attempt inside the current transaction."""
    job.status, job.phase, job.error_message = status, phase, message
    job.active_lock = job.lease_expires_at = job.worker_pid = job.worker_process_started_at = None
    job.current_item = None
    job.finished_at = job.updated_at = datetime.utcnow()
    lock = index_lock(job, kind)
    if lock is not None:
        db.session.delete(lock)


def recover_expired_index_jobs(*, reaped=None):
    return recover_process_jobs(MultimediaIndexJob, 'inventory', finish_index_attempt, reaped=reaped)


def recover_process_jobs(model, kind, finish, *, reaped=None):
    now = datetime.utcnow()
    candidates = db.session.query(
        model.id, model.scan_token, model.worker_pid,
        model.worker_process_started_at, model.status, model.lease_expires_at,
    ).filter(model.status.in_(INDEX_ACTIVE)).all()
    db.session.rollback()
    recovered = 0
    for job_id, token, pid, identity, status, lease in candidates:
        expired = pid is None and status in ('pending', 'stopping') and (lease is None or lease <= now)
        owner = job_id, token, pid, identity
        if not expired and owner != reaped and process_is_running(pid, identity) is not False:
            continue
        begin_index_write()
        job = db.session.get(model, job_id)
        if (job is None or job.status not in INDEX_ACTIVE
                or (job.id, job.scan_token, job.worker_pid, job.worker_process_started_at) != owner
                or (expired and (job.status != status or job.lease_expires_at != lease))):
            db.session.rollback()
            continue
        stopped = job.status == 'stopping'
        if (expired and not stopped and kind == 'inventory'
                and job.automatic_discovery_job_id is not None
                and job.phase != 'launching_worker'
                and job.started_at is None and index_lock(job) is not None):
            db.session.rollback()
            continue
        finish(
            job, 'stopped' if stopped else 'interrupted', 'stopped' if stopped else 'worker_lost',
            None if stopped else 'Terminó el worker o expiró un lanzamiento sin propietario.',
        )
        db.session.commit()
        recovered += 1
        phase = 'stopped' if stopped else 'worker_lost'
        record_worker_event(kind, job_id, phase, phase, worker_pid=pid)
    return recovered


def find_request(request_key=None, automatic_id=None):
    if request_key is not None:
        return MultimediaIndexJob.query.filter_by(request_key=request_key).one_or_none()
    if automatic_id is not None:
        return MultimediaIndexJob.query.filter_by(automatic_discovery_job_id=automatic_id).one_or_none()
    return None


def create_index_job(
    root: Path, force_rehash=False, operation_root=None, *,
    discovery_root_id, discovery_generation, discovery_folder_id,
    automatic_discovery_job_id=None, request_key=None,
):
    from app.services.multimedia_indexer import _validate_discovery_manifest, normalize_path

    _validate_discovery_manifest(root, discovery_root_id, discovery_generation, discovery_folder_id)
    job = MultimediaIndexJob(
        root_path=normalize_path(root), active_lock='inventory', status='pending',
        phase='waiting_for_worker', scan_token=str(uuid4()), pass_token=str(uuid4()),
        force_rehash=force_rehash, automatic_discovery_job_id=automatic_discovery_job_id,
        discovery_root_id=discovery_root_id, discovery_generation=discovery_generation,
        discovery_folder_id=discovery_folder_id, request_key=request_key,
        lease_expires_at=datetime.utcnow() + INDEX_LEASE,
    )
    try:
        begin_index_write()
        previous = find_request(request_key, automatic_discovery_job_id)
        if previous is not None:
            keys = ('root_path', 'discovery_root_id', 'discovery_generation', 'discovery_folder_id', 'force_rehash')
            if any(getattr(job, key) != getattr(previous, key) for key in keys):
                raise IndexJobConflict('La solicitud SHA ya se usó con otro ámbito o modo.')
            db.session.commit()
            return previous
        registered = validate_index_scope(job)
        db.session.add(job)
        db.session.flush()
        acquire_operation_lock(
            normalize_path(operation_root or Path(registered.root_path)), 'inventory', job.id, job.scan_token,
        )
        db.session.commit()
    except IntegrityError as exc:
        db.session.rollback()
        raise IndexJobConflict('Ya hay una operación activa para el inventario.') from exc
    except Exception:
        db.session.rollback()
        raise
    return job


def resume_index_job(job_id, operation_root=None):
    from app.services.multimedia_explorer import ExplorerGenerationChanged, ExplorerNotFound, folder_scope
    from app.services.multimedia_indexer import normalize_path

    recover_expired_index_jobs()
    job = db.session.get(MultimediaIndexJob, job_id)
    if job is None:
        return None
    if job.status not in INDEX_RESUMABLE:
        raise IndexJobConflict('El trabajo no está disponible para reanudarse.')
    if None in (job.discovery_root_id, job.discovery_generation, job.discovery_folder_id):
        raise IndexJobConflict('El trabajo SHA no está asociado a un descubrimiento válido.')
    try:
        folder_scope(job.discovery_folder_id, job.discovery_root_id, job.discovery_generation)
    except (ExplorerNotFound, ExplorerGenerationChanged) as exc:
        raise IndexJobConflict('La carpeta del trabajo SHA ya no pertenece al manifiesto activo.') from exc
    # The worker audits the full manifest before processing any file.
    try:
        begin_index_write()
        job = db.session.get(MultimediaIndexJob, job_id)
        if job is None or job.status not in INDEX_RESUMABLE or index_lock(job) is not None:
            raise IndexJobConflict('El trabajo no está disponible para reanudarse.')
        registered = validate_index_scope(job)
        if job.pass_token is None or job.files_with_errors:
            # Resume past a cursor only when there are no earlier failed items.
            job.checkpoint_folder_id = job.checkpoint_file_id = None
            job.files_found = job.files_processed = job.files_skipped = job.files_with_errors = 0
            job.last_path = None
            job.pass_token = str(uuid4())
        now = datetime.utcnow()
        job.status, job.phase, job.active_lock = 'pending', 'waiting_for_worker', 'inventory'
        job.scan_token = str(uuid4())
        job.worker_pid = job.worker_process_started_at = job.cancel_requested_at = None
        job.error_message = job.current_item = job.finished_at = None
        job.started_at = job.heartbeat_at = None
        job.lease_expires_at, job.updated_at = now + INDEX_LEASE, now
        acquire_operation_lock(
            normalize_path(operation_root or Path(registered.root_path)), 'inventory', job.id, job.scan_token,
        )
        db.session.commit()
        record_worker_event('inventory', job.id, 'resumed', 'waiting_for_worker')
    except IntegrityError as exc:
        db.session.rollback()
        raise IndexJobConflict('Ya hay una operación activa para el inventario.') from exc
    except Exception:
        db.session.rollback()
        raise
    return job


def stop_index_job(job_id):
    try:
        begin_index_write()
        job = db.session.get(MultimediaIndexJob, job_id)
        if job is None:
            db.session.rollback()
            return None
        if job.status not in INDEX_ACTIVE or index_lock(job) is None:
            raise IndexJobConflict('El trabajo SHA no está activo.')
        validate_index_scope(job)
        job.cancel_requested_at = job.cancel_requested_at or datetime.utcnow()
        if job.status == 'pending' and job.worker_pid is None:
            finish_index_attempt(job, 'stopped', 'stopped')
        else:
            job.status = 'stopping'
            job.updated_at = job.cancel_requested_at
        db.session.commit()
        return job
    except Exception:
        db.session.rollback()
        raise
