"""Persistent, resumable perceptual-hash analysis for inventory images."""
from __future__ import annotations

import json
import os
import uuid
from datetime import datetime, timedelta
from pathlib import Path

from sqlalchemy import and_, false, func, or_
from sqlalchemy.exc import IntegrityError

from app import db
from app.models.multimedia import MultimediaDiscoveredFile, MultimediaFile, MultimediaFolder, MultimediaRoot, MultimediaVisualJob
from app.services.multimedia_diagnostics import describe_error
from app.services.multimedia_index_jobs import (
    INDEX_ACTIVE, INDEX_RESUMABLE, begin_index_write, finish_index_attempt, index_lock, recover_process_jobs,
)
from app.services.multimedia_worker_process import process_is_running, process_start_identity
from app.services.multimedia_operation_lock import (
    acquire_operation_lock,
)
from app.services.multimedia_worker_activity import (
    get_worker_events,
    record_worker_event,
)
from app.services.multimedia_indexer import normalize_path, normalize_root
from app.services.visual_hashing import (
    VISUAL_HASH_VERSION,
    compute_visual_hashes,
    signature_token,
    stat_signature,
    validate_image_path,
)

VISUAL_LEASE_SECONDS = 300


class VisualWorkerLeaseLost(RuntimeError):
    """Raised when a resumed job replaces the current worker token."""


def _root_filter(root_path: str):
    prefix = root_path.rstrip(os.sep) + os.sep
    return or_(
        MultimediaFile.folder_path == root_path,
        and_(
            MultimediaFile.folder_path >= prefix,
            MultimediaFile.folder_path < prefix + '\uffff',
        ),
    )


def _candidate_query(
    root_path: str,
    selection_ids: list | None,
    discovered_directories: list[str] | None = None,
    root_id=None, generation=None, force=False,
):
    scope_filter = (
        MultimediaFile.folder_path.in_(discovered_directories)
        if discovered_directories is not None
        else _root_filter(root_path)
    )
    query = MultimediaFile.query.filter(
        scope_filter,
        MultimediaFile.media_type == 'image',
        MultimediaFile.status == 'indexed',
    )
    if selection_ids is not None:
        query = query.filter(MultimediaFile.id.in_(selection_ids))
    if root_id is None:
        # Without a promoted manifest we must still validate each path on disk.
        return query, false()

    from app.services.multimedia_explorer import _observations, _snapshots

    entry = MultimediaDiscoveredFile
    query = query.join(entry, and_(
        entry.root_id == root_id, entry.discovery_generation == generation,
        entry.path == MultimediaFile.path, entry.media_type == 'image',
    ))
    sha, _, visual, _ = _observations(entry, _snapshots().prefix_with('MATERIALIZED'))
    return query.filter(sha == 'current'), false() if force else visual == 'current'


def _validate_selected_files(
    root: Path,
    file_ids: list,
    discovered_directories: list[str] | None = None,
) -> list:
    if not isinstance(file_ids, list) or not file_ids:
        raise ValueError('file_ids debe ser una lista no vacía de identificadores.')
    if any(type(file_id) is not int or file_id < 1 for file_id in file_ids):
        raise ValueError('file_ids solo puede contener enteros positivos.')
    if len(file_ids) != len(set(file_ids)):
        raise ValueError('file_ids no debe contener identificadores repetidos.')

    scope_filter = (
        MultimediaFile.folder_path.in_(discovered_directories)
        if discovered_directories is not None
        else _root_filter(normalize_path(root))
    )
    records = MultimediaFile.query.filter(
        MultimediaFile.id.in_(file_ids),
        scope_filter,
        MultimediaFile.media_type == 'image',
        MultimediaFile.status == 'indexed',
    ).all()
    if len(records) != len(file_ids):
        raise ValueError(
            'Todos los archivos deben existir en el inventario dentro de la raíz.'
        )
    for record in records:
        path = Path(record.path)
        validate_image_path(root, path)
    return sorted(file_ids)


def visual_lock(job):
    return index_lock(job, 'visual')


def finish_visual_attempt(job, status, phase, message=None):
    finish_index_attempt(job, status, phase, message, kind='visual')


def recover_expired_visual_jobs(*, reaped=None):
    return recover_process_jobs(MultimediaVisualJob, 'visual', finish_visual_attempt, reaped=reaped)


def validate_visual_scope(job):
    if job.discovery_root_id is None and job.discovery_generation is None and job.discovery_folder_id is None:
        return
    root = db.session.get(MultimediaRoot, job.discovery_root_id)
    folder = db.session.get(MultimediaFolder, job.discovery_folder_id)
    if (root is None or folder is None or root.active_generation != job.discovery_generation
            or folder.root_id != root.id or folder.discovery_generation != root.active_generation
            or normalize_path(Path(folder.path)) != normalize_path(Path(job.root_path))):
        raise ValueError('La generación o el ámbito del análisis visual ya no están activos.')


def stop_visual_job(job_id):
    try:
        begin_index_write()
        job = db.session.get(MultimediaVisualJob, job_id)
        if job is None or job.status not in INDEX_ACTIVE or visual_lock(job) is None:
            raise RuntimeError('El análisis visual no está activo.')
        if job.status == 'pending' and job.worker_pid is None:
            finish_visual_attempt(job, 'stopped', 'stopped')
        else:
            job.status = 'stopping'
            job.cancel_requested_at = job.updated_at = datetime.utcnow()
        db.session.commit()
        return job
    except Exception:
        db.session.rollback()
        raise


def create_visual_job(
    root: Path,
    file_ids: list | None = None,
    force_reanalysis: bool = False,
    operation_root: Path | None = None,
    discovered_directories: list[str] | None = None,
    discovery_root_id: int | None = None,
    discovery_generation: int | None = None,
    discovery_folder_id: int | None = None,
) -> MultimediaVisualJob:
    recover_expired_visual_jobs()
    root = normalize_root(str(root))
    root_path = normalize_path(root)
    selection = (
        _validate_selected_files(root, file_ids, discovered_directories)
        if file_ids is not None
        else None
    )
    candidates, reusable = _candidate_query(
        root_path, selection, discovered_directories, discovery_root_id, discovery_generation, force_reanalysis,
    )
    total, skipped = candidates.with_entities(
        func.count(MultimediaFile.id), func.count().filter(reusable),
    ).one()
    if not total:
        raise ValueError('No hay archivos de imagen indexados para analizar.')

    now = datetime.utcnow()
    job = MultimediaVisualJob(
        root_path=root_path,
        selection_json=json.dumps(selection) if selection is not None else None,
        force_reanalysis=force_reanalysis,
        algorithm_version=VISUAL_HASH_VERSION,
        discovery_root_id=discovery_root_id,
        discovery_generation=discovery_generation,
        discovery_folder_id=discovery_folder_id,
        active_lock='visual',
        scan_token=str(uuid.uuid4()),
        status='pending',
        files_total=total,
        files_skipped=skipped,
        lease_expires_at=now + timedelta(seconds=VISUAL_LEASE_SECONDS),
    )
    db.session.add(job)
    try:
        db.session.flush()
        acquire_operation_lock(
            normalize_path(operation_root or root),
            'visual',
            job.id,
            job.scan_token,
        )
        db.session.commit()
    except IntegrityError as exc:
        db.session.rollback()
        raise RuntimeError('Ya hay un análisis visual activo.') from exc
    return job


def _job_payload(job: MultimediaVisualJob) -> dict:
    serialize = lambda value: value.isoformat() if value else None
    worker_alive = is_visual_worker_active(job.id)
    display_status = job.status
    if job.status in ('running', 'stopping') and worker_alive is None:
        display_status = 'identity_unverified'
    elif job.status in ('running', 'stopping') and worker_alive is False:
        display_status = 'worker_lost'
    elif (
        job.status == 'running'
        and worker_alive
        and job.heartbeat_at
        and (datetime.utcnow() - job.heartbeat_at).total_seconds() >= 900
    ):
        display_status = 'stalled'
    elif job.status == 'interrupted':
        display_status = 'worker_lost'
    elif job.status == 'failed':
        display_status = 'error'
    activity = get_worker_events('visual', job.id)
    return {
        'id': job.id,
        'status': display_status,
        'persisted_status': job.status,
        'algorithm_version': job.algorithm_version,
        'force_reanalysis': job.force_reanalysis,
        'files_total': job.files_total,
        'files_processed': job.files_processed,
        'files_skipped': job.files_skipped,
        'files_with_errors': job.files_with_errors,
        'last_filename': job.last_filename,
        'error_message': job.error_message,
        'created_at': serialize(job.created_at),
        'updated_at': serialize(job.updated_at),
        'started_at': serialize(job.started_at),
        'finished_at': serialize(job.finished_at),
        'lease_expires_at': serialize(job.lease_expires_at),
        'worker_pid': job.worker_pid or next(
            (
                event.get('worker_pid')
                for event in reversed(activity)
                if event.get('worker_pid') is not None
            ),
            None,
        ),
        'worker_alive': worker_alive,
        'phase': job.phase,
        'current_item': job.current_item,
        'heartbeat_at': serialize(job.heartbeat_at),
        'checkpoint_at': serialize(job.checkpoint_at),
        'activity': activity,
        'no_progress_observed': (
            worker_alive
            and job.checkpoint_at is not None
            and (datetime.utcnow() - job.checkpoint_at).total_seconds() >= 120
        ),
        'resumable': job.status in INDEX_RESUMABLE,
        'stoppable': job.status in ('pending', 'running'),
    }


def get_visual_job(job_id: int) -> dict | None:
    job = MultimediaVisualJob.query.get(job_id)
    return _job_payload(job) if job is not None else None


def is_visual_worker_active(job_id):
    job = db.session.get(MultimediaVisualJob, job_id)
    if job is None or job.status not in INDEX_ACTIVE:
        return False
    return process_is_running(job.worker_pid, job.worker_process_started_at)


def resume_visual_job(
    job_id: int,
    operation_root: Path | None = None,
) -> MultimediaVisualJob | None:
    recover_expired_visual_jobs()
    job = db.session.get(MultimediaVisualJob, job_id)
    if job is None:
        return None
    if job.status not in INDEX_RESUMABLE:
        raise RuntimeError('El trabajo no está disponible para reanudarse.')
    try:
        root = normalize_root(job.root_path)
        selection = json.loads(job.selection_json) if job.selection_json else None
        if selection is not None:
            _validate_selected_files(root, selection)
    except (OSError, ValueError, TypeError) as exc:
        raise RuntimeError('La raíz o selección del análisis ya no es válida.') from exc

    try:
        begin_index_write()
        job = db.session.get(MultimediaVisualJob, job_id)
        if job.status not in INDEX_RESUMABLE or visual_lock(job) is not None:
            raise RuntimeError('El análisis visual no se puede reanudar.')
        validate_visual_scope(job)
        now = datetime.utcnow()
        job.status, job.phase, job.active_lock = 'pending', 'waiting_for_worker', 'visual'
        job.scan_token = str(uuid.uuid4())
        job.lease_expires_at = now + timedelta(seconds=VISUAL_LEASE_SECONDS)
        job.updated_at = now
        job.current_item = job.worker_pid = job.worker_process_started_at = job.cancel_requested_at = None
        job.error_message = job.finished_at = None
        acquire_operation_lock(
            normalize_path(operation_root or root),
            'visual',
            job.id,
            job.scan_token,
        )
        db.session.commit()
    except IntegrityError as exc:
        db.session.rollback()
        raise RuntimeError('Ya hay un análisis visual activo.') from exc
    except Exception:
        db.session.rollback()
        raise
    return job


def _safe_error(error: Exception, file_path: Path, root: Path) -> str:
    message = str(error)
    for private_path in (str(file_path), str(root)):
        message = message.replace(private_path, '[ruta]')
        message = message.replace(private_path.lower(), '[ruta]')
    return '{}: {}'.format(type(error).__name__, message)[:4000]


def _record_failure(record: MultimediaFile, error: Exception, root: Path) -> None:
    record.visual_phash = None
    record.visual_dhash = None
    record.visual_algorithm_version = None
    record.visual_status = 'error'
    record.visual_analyzed_at = datetime.utcnow()
    record.visual_signature = None
    record.visual_error = _safe_error(error, Path(record.path), root)


class VisualStopRequested(Exception):
    pass


def run_visual_job(app, job_id, token=None):
    with app.app_context():
        pid = os.getpid()
        identity = process_start_identity(pid)
        if identity is None:
            return

        def owned(states=('running',), cursor=None):
            begin_index_write()
            job = db.session.get(MultimediaVisualJob, job_id)
            if (job is None or job.scan_token != token or job.worker_pid != pid
                    or job.worker_process_started_at != identity or visual_lock(job) is None):
                raise VisualWorkerLeaseLost()
            try:
                validate_visual_scope(job)
            except ValueError as exc:
                raise VisualWorkerLeaseLost() from exc
            if job.status == 'stopping' and 'stopping' not in states:
                raise VisualStopRequested()
            if job.status not in states or (cursor is not None and job.last_file_id != cursor):
                raise VisualWorkerLeaseLost()
            return job

        def heartbeat(job):
            job.updated_at = job.heartbeat_at = datetime.utcnow()
            job.lease_expires_at = job.heartbeat_at + timedelta(seconds=VISUAL_LEASE_SECONDS)

        if token is None:
            if not app.testing:
                raise RuntimeError('El análisis visual requiere un intento registrado.')
            begin_index_write()
            pending = db.session.get(MultimediaVisualJob, job_id)
            if pending is None or pending.status != 'pending' or pending.worker_pid or visual_lock(pending) is None:
                db.session.rollback()
                return
            token = pending.scan_token
            pending.worker_pid, pending.worker_process_started_at = pid, identity
            db.session.commit()

        try:
            job = owned(('pending',))
            root = Path(job.root_path)
            scope = job.discovery_root_id, job.discovery_generation, job.discovery_folder_id
            selection = json.loads(job.selection_json) if job.selection_json else None
            force = job.force_reanalysis
            cursor = job.last_file_id
            job.status, job.phase = 'running', 'preparing'
            job.started_at = datetime.utcnow()
            heartbeat(job)
            db.session.commit()
            record_worker_event('visual', job_id, 'started', 'preparing')
            directories = None
            if any(value is not None for value in scope):
                from app.services.multimedia_discovery_sources import get_discovery_source_by_id
                directories = get_discovery_source_by_id(*scope)['paths']
            db.session.rollback()
            root = normalize_root(str(root))
            candidates, reusable = _candidate_query(
                normalize_path(root), selection, directories, scope[0], scope[1], force,
            )
            # A resumed job may predate the bulk reuse count. Count the confirmed
            # prefix once and add only cached rows beyond its persistent cursor.
            pending_ids = []
            total = 0
            for ident, cached in candidates.with_entities(
                MultimediaFile.id, reusable,
            ).order_by(MultimediaFile.id).yield_per(4096):
                total += 1
                if ident > cursor and not cached:
                    pending_ids.append(ident)
            db.session.rollback()
            job = owned(cursor=cursor)
            skipped = total - len(pending_ids) - job.files_processed - job.files_with_errors
            if total != job.files_total or skipped < 0:
                raise ValueError('Ha cambiado el conjunto de imágenes del análisis visual.')
            job.files_skipped = skipped
            heartbeat(job)
            db.session.commit()
            batch_size = max(1, int(app.config.get('VISUAL_JOB_BATCH_SIZE', 25)))
            for offset in range(0, len(pending_ids), batch_size):
                for file_id in pending_ids[offset:offset + batch_size]:
                    job = owned(cursor=cursor)
                    record = db.session.get(MultimediaFile, file_id)
                    path = Path(record.path)
                    expected = record.size_bytes, record.mtime_ns
                    previous = (record.visual_status, record.visual_algorithm_version,
                                record.visual_signature, record.visual_phash, record.visual_dhash)
                    job.current_item, job.phase = str(path), 'analyzing_image'
                    heartbeat(job)
                    db.session.commit()
                    failure = result = None
                    try:
                        validate_image_path(root, path)
                        initial = path.stat()
                        if scope[0] is not None and expected != (initial.st_size, initial.st_mtime_ns):
                            raise OSError('El archivo cambió desde el inventario. Actualiza el inventario y SHA-256.')
                        if (scope[0] is not None or force or previous[:3] != ('indexed', VISUAL_HASH_VERSION, signature_token(initial))
                                or not all(previous[3:])):
                            result = compute_visual_hashes(root, path, max_pixels=int(
                                app.config.get('VISUAL_MAX_IMAGE_PIXELS', 40000000)))
                            final = path.stat()
                            if stat_signature(initial) != stat_signature(final) or result[2] != signature_token(final):
                                raise OSError('El archivo cambió durante el análisis visual.')
                    except Exception as exc:
                        failure = exc
                    job = owned(cursor=cursor)
                    record = db.session.get(MultimediaFile, file_id)
                    if failure is not None:
                        _record_failure(record, failure, root)
                        job.files_with_errors += 1
                        job.error_message = _safe_error(failure, path, root)
                    elif result is None:
                        job.files_skipped += 1
                    else:
                        record.visual_phash, record.visual_dhash, record.visual_signature = result
                        record.visual_algorithm_version = VISUAL_HASH_VERSION
                        record.visual_status = 'indexed'
                        record.visual_analyzed_at = datetime.utcnow()
                        record.visual_error = None
                        job.files_processed += 1
                    cursor = job.last_file_id = file_id
                    job.last_filename = record.filename
                    job.current_item, job.phase = None, 'checkpoint'
                    heartbeat(job)
                    job.checkpoint_at = job.heartbeat_at
                    db.session.commit()
            job = owned(cursor=cursor)
            if job.files_processed + job.files_skipped + job.files_with_errors != job.files_total:
                raise ValueError('El análisis visual no cubre todas las imágenes previstas.')
            status = 'completed_with_errors' if job.files_with_errors else 'completed'
            finish_visual_attempt(job, status, 'completed', job.error_message)
            db.session.commit()
            record_worker_event('visual', job_id, 'completed', 'completed')
        except VisualWorkerLeaseLost:
            db.session.rollback()
        except Exception as exc:
            db.session.rollback()
            try:
                job = owned(('running', 'stopping'))
                stopped = job.status == 'stopping'
                error = describe_error(exc, job.phase)
                message = f"{error['exception']}: {error['message']}"
                if error['sqlite_name']:
                    message += f" ({error['sqlite_name']})"
                finish_visual_attempt(job, 'stopped' if stopped else 'failed',
                                      'stopped' if stopped else 'worker_exception',
                                      None if stopped else message)
                db.session.commit()
                if not stopped:
                    record_worker_event('visual', job_id, 'error', error['phase'], message=message)
            except VisualWorkerLeaseLost:
                db.session.rollback()


def start_visual_thread(app, job_id):
    """Compatibility entry point; launches the dedicated visual process."""
    from app.services.multimedia_index_worker import start_index_process
    start_index_process(app, job_id, kind='visual')
