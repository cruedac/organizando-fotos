"""Persistent, resumable perceptual-hash analysis for inventory images."""
from __future__ import annotations

import json
import logging
import os
import threading
import time
import uuid
from datetime import datetime, timedelta
from pathlib import Path

from sqlalchemy import and_, or_
from sqlalchemy.exc import IntegrityError

from app import db
from app.models.multimedia import MultimediaFile, MultimediaVisualJob
from app.services.multimedia_operation_lock import (
    acquire_operation_lock,
    release_operation_lock,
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
logger = logging.getLogger(__name__)
_worker_registry_lock = threading.Lock()
_active_worker_ids = set()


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


def _candidate_query(root_path: str, selection_ids: list | None):
    query = MultimediaFile.query.filter(
        _root_filter(root_path),
        MultimediaFile.media_type == 'image',
        MultimediaFile.status == 'indexed',
    )
    if selection_ids is not None:
        if not selection_ids:
            return query.filter(MultimediaFile.id < 0)
        query = query.filter(MultimediaFile.id.in_(selection_ids))
    return query


def _validate_selected_files(root: Path, file_ids: list) -> list:
    if not isinstance(file_ids, list) or not file_ids:
        raise ValueError('file_ids debe ser una lista no vacía de identificadores.')
    if any(type(file_id) is not int or file_id < 1 for file_id in file_ids):
        raise ValueError('file_ids solo puede contener enteros positivos.')
    if len(file_ids) != len(set(file_ids)):
        raise ValueError('file_ids no debe contener identificadores repetidos.')

    records = MultimediaFile.query.filter(
        MultimediaFile.id.in_(file_ids),
        _root_filter(normalize_path(root)),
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


def recover_expired_visual_jobs() -> int:
    now = datetime.utcnow()
    query = MultimediaVisualJob.query.filter(
        MultimediaVisualJob.status.in_(('pending', 'running')),
        MultimediaVisualJob.lease_expires_at.isnot(None),
        MultimediaVisualJob.lease_expires_at <= now,
    )
    with _worker_registry_lock:
        active_worker_ids = tuple(_active_worker_ids)
    if active_worker_ids:
        query = query.filter(~MultimediaVisualJob.id.in_(active_worker_ids))
    expired_jobs = query.all()
    for job in expired_jobs:
        release_operation_lock(job.scan_token)
    recovered = query.update({
        'status': 'interrupted',
        'active_lock': None,
        'lease_expires_at': None,
        'updated_at': now,
    }, synchronize_session=False)
    db.session.commit()
    return recovered


def create_visual_job(
    root: Path,
    file_ids: list | None = None,
    force_reanalysis: bool = False,
    operation_root: Path | None = None,
) -> MultimediaVisualJob:
    recover_expired_visual_jobs()
    root = normalize_root(str(root))
    root_path = normalize_path(root)
    selection = (
        _validate_selected_files(root, file_ids)
        if file_ids is not None
        else None
    )
    total = _candidate_query(root_path, selection).count()
    if not total:
        raise ValueError('No hay archivos de imagen indexados para analizar.')

    now = datetime.utcnow()
    job = MultimediaVisualJob(
        root_path=root_path,
        selection_json=json.dumps(selection) if selection is not None else None,
        force_reanalysis=force_reanalysis,
        algorithm_version=VISUAL_HASH_VERSION,
        active_lock='visual',
        scan_token=str(uuid.uuid4()),
        status='pending',
        files_total=total,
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
    return {
        'id': job.id,
        'status': job.status,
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
    }


def get_visual_job(job_id: int) -> dict | None:
    recover_expired_visual_jobs()
    job = MultimediaVisualJob.query.get(job_id)
    return _job_payload(job) if job is not None else None


def resume_visual_job(
    job_id: int,
    operation_root: Path | None = None,
) -> MultimediaVisualJob | None:
    recover_expired_visual_jobs()
    with _worker_registry_lock:
        if job_id in _active_worker_ids:
            raise RuntimeError('El trabajador de este análisis sigue activo.')
    job = MultimediaVisualJob.query.get(job_id)
    if job is None:
        return None
    now = datetime.utcnow()
    if (
        job.status in ('pending', 'running')
        and job.lease_expires_at
        and job.lease_expires_at > now
    ):
        raise RuntimeError('El análisis visual sigue activo.')
    if job.status not in ('interrupted', 'failed', 'pending', 'running'):
        raise RuntimeError('El trabajo no está disponible para reanudarse.')

    try:
        root = normalize_root(job.root_path)
        selection = json.loads(job.selection_json) if job.selection_json else None
        if selection is not None:
            _validate_selected_files(root, selection)
    except (OSError, ValueError, TypeError) as exc:
        raise RuntimeError('La raíz o selección del análisis ya no es válida.') from exc

    previous_token = job.scan_token
    job.status = 'pending'
    job.active_lock = 'visual'
    job.scan_token = str(uuid.uuid4())
    job.lease_expires_at = now + timedelta(seconds=VISUAL_LEASE_SECONDS)
    job.updated_at = now
    job.finished_at = None
    try:
        release_operation_lock(previous_token)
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


def _require_lease(job_id: int, scan_token: str) -> MultimediaVisualJob:
    job = MultimediaVisualJob.query.filter_by(
        id=job_id,
        scan_token=scan_token,
        status='running',
    ).first()
    if job is None:
        raise VisualWorkerLeaseLost('El trabajo fue reclamado por otro proceso.')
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


def run_visual_job(app, job_id: int) -> None:
    with app.app_context():
        now = datetime.utcnow()
        claimed = MultimediaVisualJob.query.filter_by(
            id=job_id,
            status='pending',
        ).update({
            'status': 'running',
            'started_at': now,
            'updated_at': now,
            'lease_expires_at': now + timedelta(seconds=VISUAL_LEASE_SECONDS),
        }, synchronize_session=False)
        db.session.commit()
        if not claimed:
            return

        job = MultimediaVisualJob.query.get(job_id)
        root = Path(job.root_path)
        scan_token = job.scan_token
        selection = json.loads(job.selection_json) if job.selection_json else None
        force_reanalysis = job.force_reanalysis
        batch_size = max(1, int(app.config.get('VISUAL_JOB_BATCH_SIZE', 25)))

        try:
            root = normalize_root(str(root))
            while True:
                _require_lease(job_id, scan_token)
                rows = _candidate_query(
                    normalize_path(root),
                    selection,
                ).filter(
                    MultimediaFile.id > job.last_file_id
                ).order_by(MultimediaFile.id).limit(batch_size).all()
                if not rows:
                    break

                for record in rows:
                    current_job = _require_lease(job_id, scan_token)
                    file_path = Path(record.path)
                    try:
                        if not file_path.is_absolute():
                            raise ValueError('La ruta del inventario no es absoluta.')
                        validate_image_path(root, file_path)

                        initial_stat = file_path.stat()
                        initial_signature = signature_token(initial_stat)
                        if (
                            not force_reanalysis
                            and record.visual_status == 'indexed'
                            and record.visual_algorithm_version == VISUAL_HASH_VERSION
                            and record.visual_signature == initial_signature
                            and record.visual_phash
                            and record.visual_dhash
                        ):
                            current_job.files_skipped += 1
                        else:
                            phash, dhash, analyzed_signature = compute_visual_hashes(
                                root,
                                file_path,
                                max_pixels=int(app.config.get(
                                    'VISUAL_MAX_IMAGE_PIXELS',
                                    40000000,
                                )),
                            )
                            _require_lease(job_id, scan_token)
                            final_stat = file_path.stat()
                            if (
                                stat_signature(initial_stat) != stat_signature(final_stat)
                                or analyzed_signature != signature_token(final_stat)
                            ):
                                raise OSError(
                                    'El archivo cambió durante el análisis visual.'
                                )
                            record.visual_phash = phash
                            record.visual_dhash = dhash
                            record.visual_algorithm_version = VISUAL_HASH_VERSION
                            record.visual_status = 'indexed'
                            record.visual_analyzed_at = datetime.utcnow()
                            record.visual_signature = analyzed_signature
                            record.visual_error = None
                            current_job.files_processed += 1
                    except VisualWorkerLeaseLost:
                        raise
                    except Exception as exc:
                        _require_lease(job_id, scan_token)
                        _record_failure(record, exc, root)
                        current_job.files_with_errors += 1
                        current_job.error_message = _safe_error(
                            exc,
                            file_path,
                            root,
                        )
                        logger.warning(
                            'No se pudo analizar visualmente %s: %s',
                            record.filename,
                            current_job.error_message,
                        )

                    current_job = _require_lease(job_id, scan_token)
                    current_job.last_file_id = record.id
                    current_job.last_filename = record.filename
                    current_job.updated_at = datetime.utcnow()
                    current_job.lease_expires_at = (
                        current_job.updated_at
                        + timedelta(seconds=VISUAL_LEASE_SECONDS)
                    )
                    db.session.commit()
                    job.last_file_id = record.id

            current_job = _require_lease(job_id, scan_token)
            current_job.status = (
                'completed_with_errors'
                if current_job.files_with_errors
                else 'completed'
            )
            current_job.active_lock = None
            current_job.lease_expires_at = None
            current_job.finished_at = datetime.utcnow()
            current_job.updated_at = current_job.finished_at
            release_operation_lock(scan_token)
            db.session.commit()
        except VisualWorkerLeaseLost as exc:
            db.session.rollback()
            logger.info('Se detuvo el análisis visual %s: %s', job_id, exc)
        except Exception as exc:
            db.session.rollback()
            logger.exception('Error ejecutando el análisis visual %s', job_id)
            failed_job = MultimediaVisualJob.query.get(job_id)
            if (
                failed_job
                and failed_job.status == 'running'
                and failed_job.scan_token == scan_token
            ):
                failed_job.status = 'failed'
                failed_job.active_lock = None
                failed_job.lease_expires_at = None
                failed_job.finished_at = datetime.utcnow()
                failed_job.updated_at = failed_job.finished_at
                failed_job.error_message = _safe_error(exc, root, root)
                release_operation_lock(scan_token)
                db.session.commit()


def start_visual_thread(app, job_id: int) -> None:
    with _worker_registry_lock:
        if job_id in _active_worker_ids:
            return
        _active_worker_ids.add(job_id)

    def run_registered_worker():
        try:
            run_visual_job(app, job_id)
        finally:
            with _worker_registry_lock:
                _active_worker_ids.discard(job_id)

    worker = threading.Thread(
        target=run_registered_worker,
        name='multimedia-visual-{}'.format(job_id),
        daemon=True,
    )
    try:
        worker.start()
    except Exception:
        with _worker_registry_lock:
            _active_worker_ids.discard(job_id)
        raise
