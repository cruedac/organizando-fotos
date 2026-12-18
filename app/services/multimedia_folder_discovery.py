"""Persistent, read-only discovery of multimedia folder structure."""
from __future__ import annotations

import ntpath
import os
import re
import subprocess
import threading
import time
import traceback
import uuid
from datetime import datetime, timedelta
from pathlib import Path

from sqlalchemy import case, func
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.exc import IntegrityError, OperationalError

from app import db
from app.models.database import FileType
from app.models.multimedia import (
    MultimediaDiscoveryJob,
    MultimediaDiscoveredFile,
    MultimediaFile,
    MultimediaMetadata,
    MultimediaMetadataJob,
    MultimediaFolder,
    MultimediaIndexJob,
    MultimediaOperationLock,
    MultimediaRoot,
    MultimediaVisualJob,
)
from app.services.multimedia_operation_lock import (
    acquire_operation_lock,
    paths_overlap,
    release_operation_lock,
)
from app.services.multimedia_exclusions import (
    is_excluded_directory,
    is_excluded_file,
)
from app.services.multimedia_worker_activity import (
    get_worker_events,
    record_worker_event,
    worker_activity_directory,
)
from app.services.multimedia_worker_process import (
    worker_python_executable,
    WORKER_OWNER_TOKEN,
    _process_registry,
    _process_registry_lock,
    process_is_running,
    process_start_identity,
    terminate_process,
    wait_for_process_exit,
)

DISCOVERY_LEASE_SECONDS = 300
DISCOVERY_FILE_BATCH_SIZE = 500
DISCOVERY_DB_LOCK_RETRIES = 2
DISCOVERY_DELETE_BATCH_SIZE = 500
RESUMABLE_DISCOVERY_STATUSES = (
    'pending',
    'running',
    'stopping',
    'interrupted',
    'failed',
    'completed_with_errors',
    'stopped',
    'cancelled',
)
RESUMABLE_ANALYSIS_STATUSES = (
    'pending',
    'running',
    'stopping',
    'interrupted',
    'failed',
)
STOP_GRACE_SECONDS = 4
PROCESS_EXIT_TIMEOUT_SECONDS = 5
_worker_registry_lock = threading.Lock()
_active_worker_ids = set()


class DiscoveryWorkerLeaseLost(RuntimeError):
    """Raised when another request has claimed this discovery job."""


def _normalize_configured_path(value: str) -> str:
    if isinstance(value, os.PathLike):
        value = os.fspath(value)
    if not isinstance(value, str) or not value.strip() or '\x00' in value:
        raise ValueError('La ruta de la raíz no es válida.')
    expanded = os.path.expanduser(value.strip())
    if ntpath.isabs(expanded) and not os.path.isabs(expanded):
        return ntpath.normcase(ntpath.normpath(expanded))
    if not os.path.isabs(expanded):
        raise ValueError('La ruta de la raíz debe ser absoluta.')
    return os.path.normcase(os.path.normpath(expanded))


def _path_label(path: str) -> str:
    label = ntpath.basename(path.rstrip('\\/')) or os.path.basename(
        path.rstrip(os.sep)
    )
    return label or path


def _default_location_type(path: str) -> str:
    if path.startswith(('\\\\', '//')):
        return 'network'
    if os.name == 'nt' and ntpath.splitdrive(path)[0]:
        try:
            import ctypes

            drive_root = ntpath.splitdrive(path)[0] + '\\'
            if ctypes.windll.kernel32.GetDriveTypeW(drive_root) == 4:
                return 'network'
        except (AttributeError, OSError):
            pass
    return 'local'


def list_discovery_roots() -> list:
    roots = []
    registered_roots = MultimediaRoot.query.order_by(
        MultimediaRoot.label.collate('NOCASE'),
        MultimediaRoot.id,
    ).all()
    for root in registered_roots:
        root_jobs = MultimediaDiscoveryJob.query.filter_by(
            root_id=root.id
        ).with_entities(
            MultimediaDiscoveryJob.id,
            MultimediaDiscoveryJob.status,
            MultimediaDiscoveryJob.files_found,
        ).order_by(
            MultimediaDiscoveryJob.created_at.desc(),
            MultimediaDiscoveryJob.id.desc(),
        ).all()
        roots.append({
            'id': root.id,
            'path': root.root_path,
            'label': root.label,
            'location_type': root.location_type,
            'include_subfolders': root.include_subfolders,
            'registered': True,
            'availability_status': root.availability_status,
            'last_checked_at': (
                root.last_checked_at.isoformat()
                if root.last_checked_at
                else None
            ),
            'last_error': root.last_error,
            'folder_count': MultimediaFolder.query.filter_by(
                root_id=root.id,
                discovery_generation=root.active_generation,
            ).count(),
            'latest_job_id': root_jobs[0].id if root_jobs else None,
            'jobs': [{
                'id': job.id,
                'status': job.status,
                'files_found': job.files_found,
            } for job in root_jobs],
        })
    return roots


def register_discovery_root(
    root_path: str,
    label: str | None = None,
    location_type: str | None = None,
    include_subfolders: bool = True,
) -> MultimediaRoot:
    root_path = _normalize_configured_path(root_path)
    if type(include_subfolders) is not bool:
        raise ValueError('include_subfolders debe ser booleano.')
    if location_type is None:
        location_type = _default_location_type(root_path)
    if location_type not in ('local', 'network'):
        raise ValueError('location_type debe ser local o network.')
    if label is not None:
        if not isinstance(label, str) or not label.strip() or len(label.strip()) > 150:
            raise ValueError('La etiqueta debe contener entre 1 y 150 caracteres.')
        label = label.strip()
    else:
        label = _path_label(root_path)

    root = MultimediaRoot.query.filter_by(root_path=root_path).first()
    if root is not None and root.include_subfolders != include_subfolders:
        active_job = MultimediaDiscoveryJob.query.filter_by(
            root_id=root.id,
        ).filter(
            MultimediaDiscoveryJob.status.in_(('pending', 'running', 'stopping'))
        ).first()
        if active_job is not None:
            raise RuntimeError(
                'No se puede cambiar la inclusión de subcarpetas mientras '
                'hay un descubrimiento activo.'
            )
    if root is None:
        root = MultimediaRoot(
            root_path=root_path,
            label=label,
            location_type=location_type,
            include_subfolders=include_subfolders,
            availability_status='unknown',
        )
        db.session.add(root)
    else:
        root.label = label
        root.location_type = location_type
        root.include_subfolders = include_subfolders
        root.updated_at = datetime.utcnow()
    db.session.commit()
    return root


def registered_roots_for_path(path: str) -> list:
    target_path = _normalize_configured_path(path)
    matches = []
    for root in MultimediaRoot.query.all():
        root_path = _normalize_configured_path(root.root_path)
        try:
            if ntpath.isabs(target_path) and not os.path.isabs(target_path):
                common = ntpath.commonpath((root_path, target_path))
                relative_path = ntpath.relpath(target_path, root_path)
            else:
                common = os.path.commonpath((root_path, target_path))
                relative_path = os.path.relpath(target_path, root_path)
        except ValueError:
            continue
        if common == root_path:
            matches.append((len(root_path), root, relative_path))
    return [
        (root, '' if relative == '.' else relative.replace('\\', '/'))
        for _, root, relative in sorted(matches, key=lambda match: -match[0])
    ]


def _assert_no_overlapping_operation(root_path: str) -> None:
    for lock in MultimediaOperationLock.query.all():
        existing_path = _normalize_configured_path(lock.root_path)
        if paths_overlap(root_path, existing_path):
            raise RuntimeError(
                'Ya hay una operación multimedia activa en esta raíz o una carpeta contenida.'
            )


def _upsert_root_folder(root: MultimediaRoot, generation: int) -> MultimediaFolder:
    folder = MultimediaFolder.query.filter_by(
        root_id=root.id,
        discovery_generation=generation,
        path=root.root_path,
    ).first()
    if folder is None:
        folder = MultimediaFolder(
            root_id=root.id,
            parent_id=None,
            path=root.root_path,
            relative_path='',
            name=root.label,
            discovery_status='pending',
        )
        db.session.add(folder)
    folder.parent_id = None
    folder.relative_path = ''
    folder.name = root.label
    folder.discovery_status = 'pending'
    folder.discovery_generation = generation
    folder.error_count = 0
    folder.last_error = None
    folder.updated_at = datetime.utcnow()
    return folder


def _prune_obsolete_discovery_generations(root: MultimediaRoot) -> None:
    protected = set()
    if root.active_generation is not None:
        protected.add(root.active_generation)
    if root.candidate_generation is not None:
        protected.add(root.candidate_generation)

    previous_complete = MultimediaDiscoveryJob.query.filter_by(
        root_id=root.id,
        status='completed',
        file_manifest_version=1,
    ).filter(
        MultimediaDiscoveryJob.generation != root.active_generation,
    ).order_by(
        MultimediaDiscoveryJob.generation.desc(),
    ).first()
    if previous_complete is not None:
        protected.add(previous_complete.generation)

    protected.update(
        generation
        for (generation,) in MultimediaDiscoveryJob.query.filter_by(
            root_id=root.id,
        ).filter(
            MultimediaDiscoveryJob.status.in_(RESUMABLE_DISCOVERY_STATUSES),
        ).with_entities(
            MultimediaDiscoveryJob.generation,
        ).all()
    )
    for model in (MultimediaIndexJob, MultimediaVisualJob):
        protected.update(
            generation
            for (generation,) in model.query.filter_by(
                discovery_root_id=root.id,
            ).filter(
                model.status.in_(RESUMABLE_ANALYSIS_STATUSES),
                model.discovery_generation.isnot(None),
            ).with_entities(
                model.discovery_generation,
            ).all()
        )
    protected.update(
        generation for (generation,) in db.session.query(
            MultimediaMetadataJob.discovery_generation,
        ).filter(
            MultimediaMetadataJob.discovery_root_id == root.id,
            MultimediaMetadataJob.status.in_(('pending', 'running', 'stopping')),
        )
    )

    generations = {
        generation
        for (generation,) in MultimediaFolder.query.filter_by(
            root_id=root.id,
        ).with_entities(
            MultimediaFolder.discovery_generation,
        ).distinct().all()
    }
    generations.update(
        generation
        for (generation,) in MultimediaDiscoveredFile.query.filter_by(
            root_id=root.id,
        ).with_entities(
            MultimediaDiscoveredFile.discovery_generation,
        ).distinct().all()
    )
    for generation in sorted(generations - protected):
        while True:
            file_ids = [
                file_id
                for (file_id,) in MultimediaDiscoveredFile.query.filter_by(
                    root_id=root.id,
                    discovery_generation=generation,
                ).with_entities(
                    MultimediaDiscoveredFile.id,
                ).limit(DISCOVERY_DELETE_BATCH_SIZE).all()
            ]
            if not file_ids:
                break
            MultimediaDiscoveredFile.query.filter(
                MultimediaDiscoveredFile.id.in_(file_ids)
            ).delete(synchronize_session=False)
            db.session.commit()

        while True:
            folder_ids = [
                folder_id
                for (folder_id,) in MultimediaFolder.query.filter_by(
                    root_id=root.id,
                    discovery_generation=generation,
                ).with_entities(
                    MultimediaFolder.id,
                ).limit(DISCOVERY_DELETE_BATCH_SIZE).all()
            ]
            if not folder_ids:
                break
            MultimediaFolder.query.filter(
                MultimediaFolder.id.in_(folder_ids)
            ).delete(synchronize_session=False)
            db.session.commit()


def create_discovery_job(
    root_id: int, *, recursive: bool = False, verification_path: str | None = None,
    automatic_sha_path: str | None = None,
) -> MultimediaDiscoveryJob:
    from app.services.multimedia_metadata_jobs import recover_metadata_jobs

    recover_metadata_jobs()
    recover_expired_discovery_jobs()
    root = MultimediaRoot.query.get(root_id)
    if root is None:
        raise ValueError('La raíz multimedia no está registrada.')
    root_path = root.root_path
    _assert_no_overlapping_operation(root_path)
    if root.candidate_generation is not None:
        raise RuntimeError(
            'Ya existe un descubrimiento candidato sin completar. '
            'Reanúdalo antes de iniciar otro.'
        )
    _prune_obsolete_discovery_generations(root)
    active_job = MultimediaDiscoveryJob.query.filter_by(
        root_id=root.id, generation=root.active_generation, status='completed',
    ).first()

    now = datetime.utcnow()
    generation = root.discovery_generation + 1
    root.discovery_generation = generation
    root.candidate_generation = generation
    root.availability_status = 'checking'
    root.last_error = None
    root.updated_at = now
    _upsert_root_folder(root, generation)

    token = str(uuid.uuid4())
    job = MultimediaDiscoveryJob(
        root_id=root.id,
        generation=generation,
        active_lock=root_path,
        scan_token=token,
        status='pending',
        include_subfolders=(
            recursive or root.include_subfolders
            or bool(active_job and active_job.include_subfolders)
        ),
        verification_path=verification_path,
        automatic_sha_path=automatic_sha_path,
        file_manifest_version=0,
        cancel_requested_at=None,
        folders_total=1,
        lease_expires_at=now + timedelta(seconds=DISCOVERY_LEASE_SECONDS),
        created_at=now,
        updated_at=now,
    )
    db.session.add(job)
    try:
        db.session.flush()
        acquire_operation_lock(root_path, 'discovery', job.id, token)
        db.session.commit()
    except IntegrityError as exc:
        db.session.rollback()
        raise RuntimeError(
            'Ya hay un descubrimiento activo para esta raíz.'
        ) from exc
    return job


def _clear_worker_identity(job: MultimediaDiscoveryJob) -> None:
    job.worker_pid = None
    job.worker_process_started_at = None
    job.worker_parent_pid = None
    job.worker_parent_started_at = None
    job.worker_owner_token = None


def _set_unfinished_folders_pending(job: MultimediaDiscoveryJob) -> None:
    folders = MultimediaFolder.query.filter_by(
        root_id=job.root_id,
        discovery_generation=job.generation,
        discovery_status='processing',
    )
    folders.update({
        'discovery_status': 'pending',
        'updated_at': datetime.utcnow(),
    }, synchronize_session=False)
    remaining = MultimediaFolder.query.filter_by(
        root_id=job.root_id,
        discovery_generation=job.generation,
    ).all()
    job.folders_total = len(remaining)
    job.folders_processed = sum(
        folder.discovery_status in ('completed', 'partial', 'unavailable')
        for folder in remaining
    )
    job.folders_with_errors = sum(folder.error_count > 0 for folder in remaining)
    job.files_found = sum(
        folder.direct_file_count
        for folder in remaining
        if folder.discovery_status in ('completed', 'partial')
    )


def recover_expired_discovery_jobs() -> int:
    now = datetime.utcnow()
    recovered = 0
    recovered_jobs = []
    current_pid = os.getpid()
    current_start = process_start_identity(current_pid)
    jobs = MultimediaDiscoveryJob.query.filter(
        MultimediaDiscoveryJob.status.in_(('pending', 'running', 'stopping'))
    ).all()
    for job in jobs:
        if job.worker_pid is None:
            if job.lease_expires_at is None or job.lease_expires_at <= now:
                worker_exited = True
            else:
                continue
        else:
            alive = process_is_running(
                job.worker_pid,
                job.worker_process_started_at,
            )
            parent_alive = process_is_running(
                job.worker_parent_pid,
                job.worker_parent_started_at,
            )
            owner_is_current = (
                job.worker_parent_pid == current_pid
                and job.worker_parent_started_at == current_start
                and job.worker_owner_token == WORKER_OWNER_TOKEN
            )
            if alive is True and (owner_is_current or parent_alive is not False):
                continue
            if alive is None:
                continue
            worker_exited = alive is False
            if alive is True:
                worker_exited = terminate_process(
                    job.worker_pid,
                    job.worker_process_started_at,
                    timeout=PROCESS_EXIT_TIMEOUT_SECONDS,
                )
                if not worker_exited:
                    continue
        if not worker_exited:
            continue
        worker_pid = job.worker_pid
        last_folder = job.last_folder_path
        release_operation_lock(job.scan_token)
        _set_unfinished_folders_pending(job)
        job.status = 'stopped' if job.cancel_requested_at else 'interrupted'
        job.active_lock = None
        job.lease_expires_at = None
        job.finished_at = now
        job.updated_at = now
        _clear_worker_identity(job)
        if job.cancel_requested_at:
            job.error_message = None
        else:
            job.error_message = job.error_message or (
                'El proceso trabajador ya no está activo.'
            )
        recovered += 1
        recovered_jobs.append((job.id, worker_pid, last_folder))
    if recovered:
        db.session.commit()
        for job_id, worker_pid, last_folder in recovered_jobs:
            record_worker_event(
                'discovery',
                job_id,
                'worker_lost',
                'worker_lost',
                item=last_folder,
                message='El proceso trabajador ya no está activo.',
                worker_pid=worker_pid,
            )
    else:
        db.session.rollback()
    return recovered


def resume_discovery_job(job_id: int) -> MultimediaDiscoveryJob | None:
    from app.services.multimedia_metadata_jobs import recover_metadata_jobs

    recover_metadata_jobs()
    recover_expired_discovery_jobs()
    with _worker_registry_lock:
        if job_id in _active_worker_ids:
            raise RuntimeError('El trabajador de este descubrimiento sigue activo.')
    job = MultimediaDiscoveryJob.query.get(job_id)
    if job is None:
        return None
    now = datetime.utcnow()
    if (
        job.status in ('pending', 'running')
        and job.lease_expires_at
        and job.lease_expires_at > now
    ):
        raise RuntimeError('El descubrimiento sigue activo.')
    if job.status not in (
        'interrupted',
        'failed',
        'completed_with_errors',
        'stopped',
        'cancelled',
    ):
        raise RuntimeError('El descubrimiento no está disponible para reanudarse.')

    root = MultimediaRoot.query.get(job.root_id)
    if root is None:
        raise RuntimeError('La raíz del descubrimiento ya no existe.')
    if root.candidate_generation != job.generation:
        raise RuntimeError(
            'Este trabajo ya no es la generación candidata de la raíz.'
        )
    _assert_no_overlapping_operation(root.root_path)

    previous_token = job.scan_token
    folders = MultimediaFolder.query.filter_by(
        root_id=root.id,
        discovery_generation=job.generation,
    )
    folders.filter(
        MultimediaFolder.discovery_status.in_(
            ('processing', 'partial', 'error', 'unavailable')
        )
    ).update({
        'discovery_status': 'pending',
        'updated_at': now,
    }, synchronize_session=False)
    refreshed = MultimediaFolder.query.filter_by(
        root_id=root.id,
        discovery_generation=job.generation,
    ).all()
    job.folders_total = len(refreshed)
    job.folders_processed = sum(
        folder.discovery_status == 'completed' for folder in refreshed
    )
    job.folders_with_errors = sum(folder.error_count > 0 for folder in refreshed)
    job.files_found = sum(
        folder.direct_file_count
        for folder in refreshed
        if folder.discovery_status == 'completed'
    )
    job.file_manifest_version = 0
    job.status = 'pending'
    job.active_lock = root.root_path
    job.scan_token = str(uuid.uuid4())
    job.error_message = None
    job.cancel_requested_at = None
    job.lease_expires_at = now + timedelta(seconds=DISCOVERY_LEASE_SECONDS)
    job.phase = 'waiting_for_worker'
    job.current_item = None
    job.heartbeat_at = now
    job.started_at = None
    job.finished_at = None
    job.updated_at = now
    root.availability_status = 'checking'
    root.last_error = None
    root.updated_at = now
    _clear_worker_identity(job)
    try:
        release_operation_lock(previous_token)
        acquire_operation_lock(
            root.root_path,
            'discovery',
            job.id,
            job.scan_token,
        )
        db.session.commit()
        record_worker_event(
            'discovery',
            job.id,
            'resumed',
            'waiting_for_worker',
            message='Se conserva el último checkpoint confirmado.',
        )
    except IntegrityError as exc:
        db.session.rollback()
        raise RuntimeError(
            'Ya hay una operación multimedia activa para esta raíz.'
        ) from exc
    return job


def _safe_error(error, root_path: str) -> str:
    message = str(error)
    return re.sub(
        re.escape(root_path),
        '[raíz]',
        message,
        flags=re.IGNORECASE,
    )[:1000]


def _is_link_or_junction(path: Path) -> bool:
    is_junction = getattr(path, 'is_junction', None)
    return path.is_symlink() or bool(is_junction and is_junction())


def _root_contains_link(root_path: Path) -> bool:
    return any(_is_link_or_junction(part) for part in (root_path, *root_path.parents))


def _media_extensions() -> dict:
    return {
        row.extension.lower(): row.type.lower() if row.type else None
        for row in FileType.query.all()
        if row.extension
    }


def _normalize_discovered_path(path: str) -> str:
    if ntpath.isabs(path) and not os.path.isabs(path):
        return ntpath.normcase(ntpath.normpath(path))
    return os.path.normcase(os.path.normpath(path))


def _stat_discovered_file(entry):
    return entry.stat(follow_symlinks=False)


def _write_manifest_rows(records):
    """Write a batch in the caller's transaction, including retries of the same paths."""
    statement = sqlite_insert(MultimediaDiscoveredFile.__table__)
    updates = {key: statement.excluded[key] for key in records[0]
               if key not in ('root_id', 'discovery_generation', 'path')}
    updates['updated_at'] = datetime.utcnow()
    db.session.execute(statement.on_conflict_do_update(
        index_elements=['root_id', 'discovery_generation', 'path'], set_=updates,
    ), records)


def _persist_discovered_file_batch(
    records: list,
    job_id: int,
    scan_token: str,
) -> None:
    if not records:
        return

    from app.sqlite_runtime import sqlite_contention

    for retry in range(DISCOVERY_DB_LOCK_RETRIES):
        try:
            _write_manifest_rows(records)
            _renew_discovery_lease(job_id, scan_token)
            return
        except OperationalError as exc:
            db.session.rollback()
            if (
                not sqlite_contention(exc)
                or retry + 1 >= DISCOVERY_DB_LOCK_RETRIES
            ):
                raise
            time.sleep(0.1 * (retry + 1))


def _renew_discovery_lease(job_id: int, token: str) -> None:
    job = MultimediaDiscoveryJob.query.filter_by(
        id=job_id,
        scan_token=token,
    ).filter(
        MultimediaDiscoveryJob.status.in_(('running', 'stopping'))
    ).first()
    if job is None:
        raise DiscoveryWorkerLeaseLost('El trabajo fue reclamado por otro proceso.')
    now = datetime.utcnow()
    job.lease_expires_at = now + timedelta(seconds=DISCOVERY_LEASE_SECONDS)
    job.heartbeat_at = now
    db.session.commit()
    record_worker_event(
        'discovery',
        job_id,
        'heartbeat',
        job.phase or 'enumerating_folder',
        item=job.current_item,
    )


def _upsert_child_folder(
    root: MultimediaRoot,
    parent: MultimediaFolder,
    path: Path,
    generation: int,
    job: MultimediaDiscoveryJob,
) -> None:
    child_path = os.path.normcase(os.path.normpath(str(path)))
    folder = MultimediaFolder.query.filter_by(
        root_id=root.id,
        discovery_generation=generation,
        path=child_path,
    ).first()
    is_new_folder = folder is None
    if folder is None:
        try:
            relative_path = os.path.relpath(child_path, root.root_path)
        except ValueError:
            relative_path = path.name
        folder = MultimediaFolder(
            root_id=root.id,
            path=child_path,
            relative_path=relative_path.replace(os.sep, '/'),
            name=path.name,
            discovery_status='pending',
        )
        db.session.add(folder)
    folder.parent_id = parent.id
    if is_new_folder or folder.discovery_status != 'completed':
        folder.discovery_status = 'pending'
    folder.discovery_generation = generation
    if is_new_folder:
        folder.error_count = 0
        folder.last_error = None
    folder.updated_at = datetime.utcnow()
    if is_new_folder:
        job.folders_total += 1


def _record_folder_error(
    root: MultimediaRoot,
    folder: MultimediaFolder,
    job: MultimediaDiscoveryJob,
    error: OSError,
    is_root: bool,
) -> None:
    now = datetime.utcnow()
    was_already_in_error = folder.error_count > 0
    folder.discovery_status = 'unavailable'
    folder.error_count = 1
    folder.last_error = _safe_error(error, root.root_path)
    folder.last_discovered_at = now
    folder.updated_at = now
    job.folders_processed += 1
    if not was_already_in_error:
        job.folders_with_errors += 1
    job.error_message = 'Una o más carpetas no pudieron enumerarse.'
    job.updated_at = now
    job.lease_expires_at = now + timedelta(seconds=DISCOVERY_LEASE_SECONDS)
    job.current_item = None
    job.phase = 'folder_error'
    job.checkpoint_at = now
    job.heartbeat_at = now
    if is_root:
        root.availability_status = 'unavailable'
        root.last_checked_at = now
        root.last_error = folder.last_error
    db.session.commit()
    record_worker_event(
        'discovery',
        job.id,
        'error',
        'folder_error',
        item=folder.path,
        message=folder.last_error,
    )


def _scan_folder(
    app,
    root: MultimediaRoot,
    folder: MultimediaFolder,
    job: MultimediaDiscoveryJob,
    token: str,
    extensions: dict,
) -> None:
    is_root = folder.parent_id is None
    root_path_text = root.root_path
    folder_path_text = folder.path
    relative_prefix = folder.relative_path + '/' if folder.relative_path else ''
    root_path = Path(root_path_text)
    folder_path = Path(folder_path_text)
    root_id = root.id
    folder_id = folder.id
    job_id = job.id
    generation = job.generation
    include_subfolders = job.include_subfolders
    attempt_token = str(uuid.uuid4())
    direct_files = 0
    direct_media_files = 0
    direct_subfolders = 0
    discovered_children = []
    discovered_file_batch = []
    entry_errors = 0
    first_error = None
    last_heartbeat = time.monotonic()
    db.session.rollback()

    def claim_checkpoint():
        db.session.rollback()
        db.session.connection().exec_driver_sql('BEGIN IMMEDIATE')
        attempted = MultimediaDiscoveryJob.query.filter_by(id=job_id, scan_token=token).filter(
            MultimediaDiscoveryJob.status.in_(('running', 'stopping')),
        ).first()
        if attempted is None or root.candidate_generation != generation:
            raise DiscoveryWorkerLeaseLost('El descubrimiento perdió la propiedad del checkpoint.')
        return attempted

    try:
        if is_root and _root_contains_link(root_path):
            raise PermissionError('La raíz incluye un enlace simbólico o junction.')
        with os.scandir(folder_path) as entries:
            for entry in entries:
                try:
                    if entry.is_dir(follow_symlinks=False):
                        child = Path(entry.path)
                        if _is_link_or_junction(child):
                            continue
                        if is_excluded_directory(entry.name):
                            continue
                        direct_subfolders += 1
                        if include_subfolders:
                            discovered_children.append(child)
                    elif entry.is_file(follow_symlinks=False):
                        if is_excluded_file(entry.name):
                            continue
                        direct_files += 1
                        extension = Path(entry.name).suffix.lower()
                        if extension in extensions:
                            direct_media_files += 1
                        try:
                            stat_result = _stat_discovered_file(entry)
                            stat_error = None
                        except OSError as exc:
                            stat_result = None
                            stat_error = _safe_error(exc, root_path_text)
                            entry_errors += 1
                            if first_error is None:
                                first_error = exc
                        discovered_file_batch.append({
                            'root_id': root_id,
                            'discovery_generation': generation,
                            'folder_id': folder_id,
                            'path': _normalize_discovered_path(entry.path),
                            'relative_path': relative_prefix + entry.name,
                            'filename': entry.name,
                            'extension': extension,
                            'size_bytes': (
                                stat_result.st_size if stat_result else None
                            ),
                            'mtime_ns': (
                                stat_result.st_mtime_ns if stat_result else None
                            ),
                            'media_type': extensions.get(extension),
                            'attempt_token': attempt_token,
                            'stat_error': stat_error,
                        })
                except OSError as exc:
                    entry_errors += 1
                    if first_error is None:
                        first_error = exc
                now_monotonic = time.monotonic()
                if (
                    len(discovered_file_batch) >= DISCOVERY_FILE_BATCH_SIZE
                    or now_monotonic - last_heartbeat >= 30
                ):
                    if discovered_file_batch:
                        _persist_discovered_file_batch(
                            discovered_file_batch,
                            job_id,
                            token,
                        )
                        discovered_file_batch.clear()
                    else:
                        _renew_discovery_lease(job_id, token)
                    last_heartbeat = now_monotonic
    except OSError as exc:
        job = claim_checkpoint()
        _record_folder_error(root, folder, job, exc, is_root)
        app.logger.warning(
            'No se pudo descubrir la carpeta del trabajo %s: %s',
            job_id,
            folder.last_error,
        )
        return

    job = claim_checkpoint()
    if discovered_file_batch:
        _write_manifest_rows(discovered_file_batch)
    with db.session.no_autoflush:
        for child in discovered_children:
            _upsert_child_folder(
                root,
                folder,
                child,
                generation,
                job,
            )

    now = datetime.utcnow()
    if not entry_errors:
        db.session.query(MultimediaDiscoveredFile).filter_by(
            root_id=root_id,
            discovery_generation=generation,
            folder_id=folder_id,
        ).filter(
            MultimediaDiscoveredFile.attempt_token != attempt_token
        ).delete(synchronize_session=False)
    folder.direct_file_count = direct_files
    folder.direct_media_file_count = direct_media_files
    folder.direct_subfolder_count = direct_subfolders
    folder.discovery_status = 'partial' if entry_errors else 'completed'
    if folder.error_count and job.folders_with_errors:
        job.folders_with_errors -= 1
    folder.error_count = entry_errors
    folder.last_error = (
        _safe_error(first_error, root_path_text) if first_error else None
    )
    folder.last_discovered_at = now
    folder.updated_at = now
    job.folders_processed += 1
    job.files_found += direct_files
    if entry_errors:
        job.folders_with_errors += 1
        job.error_message = 'Una o más carpetas contienen entradas inaccesibles.'
    job.last_folder_path = folder.relative_path
    job.last_completed_folder_path = folder.relative_path
    job.updated_at = now
    job.lease_expires_at = now + timedelta(seconds=DISCOVERY_LEASE_SECONDS)
    if is_root:
        root.availability_status = 'available'
        root.last_checked_at = now
        root.last_error = None
        root.updated_at = now
    job.current_item = None
    job.phase = 'checkpoint'
    job.checkpoint_at = now
    job.heartbeat_at = now
    db.session.commit()
    if job.folders_processed == 1 or job.folders_processed % 10 == 0:
        record_worker_event(
            'discovery',
            job.id,
            'checkpoint',
            'checkpoint',
            item=folder.path,
            message='{} carpetas procesadas'.format(job.folders_processed),
        )


def _file_manifest_is_complete(job: MultimediaDiscoveryJob) -> bool:
    folders = MultimediaFolder.query.filter_by(
        root_id=job.root_id,
        discovery_generation=job.generation,
    ).all()
    if (
        len(folders) != job.folders_total
        or job.folders_processed != job.folders_total
        or any(folder.discovery_status != 'completed' for folder in folders)
        or sum(folder.direct_file_count for folder in folders) != job.files_found
    ):
        return False

    manifest_query = MultimediaDiscoveredFile.query.filter_by(
        root_id=job.root_id,
        discovery_generation=job.generation,
    )
    counts_by_folder = dict(
        manifest_query.with_entities(
            MultimediaDiscoveredFile.folder_id,
            func.count(MultimediaDiscoveredFile.id),
        ).group_by(
            MultimediaDiscoveredFile.folder_id
        ).all()
    )
    return (
        manifest_query.count() == job.files_found
        and all(
            counts_by_folder.get(folder.id, 0) == folder.direct_file_count
            for folder in folders
        )
        and manifest_query.filter(
            MultimediaDiscoveredFile.stat_error.isnot(None)
        ).count() == 0
    )


def _reconcile_confirmed_absences(root, generation, recursive):
    observed = MultimediaDiscoveredFile.query.filter_by(
        root_id=root.id, discovery_generation=generation,
    )
    changed = observed.join(
        MultimediaMetadata, MultimediaMetadata.path == MultimediaDiscoveredFile.path,
    ).filter(
        MultimediaMetadata.origin == 'embedded',
        (MultimediaMetadata.size_bytes != MultimediaDiscoveredFile.size_bytes)
        | (MultimediaMetadata.mtime_ns != MultimediaDiscoveredFile.mtime_ns),
    ).with_entities(MultimediaMetadata.id)
    MultimediaMetadata.query.filter(MultimediaMetadata.id.in_(changed)).update(
        {'status': 'outdated'}, synchronize_session=False,
    )
    if root.active_generation is None:
        return
    old_files = MultimediaDiscoveredFile.query.filter_by(
        root_id=root.id, discovery_generation=root.active_generation,
    ).filter(MultimediaDiscoveredFile.media_type.isnot(None))
    current_files = MultimediaDiscoveredFile.query.filter_by(
        root_id=root.id, discovery_generation=generation,
    ).with_entities(MultimediaDiscoveredFile.path)
    # A complete recursive manifest also confirms the absence of entire subtrees.
    if not recursive:
        old_files = old_files.join(
            MultimediaFolder, MultimediaFolder.id == MultimediaDiscoveredFile.folder_id,
        ).filter(MultimediaFolder.parent_id.is_(None))
    absent_paths = old_files.filter(
        MultimediaDiscoveredFile.path.not_in(current_files),
    ).with_entities(MultimediaDiscoveredFile.path)
    mark_inventory_missing(absent_paths)


def mark_inventory_missing(absent_paths):
    """Update live inventory without changing immutable discovery snapshots."""
    MultimediaMetadata.query.filter(
        MultimediaMetadata.path.in_(absent_paths), MultimediaMetadata.origin == 'embedded',
    ).update({
        'status': 'outdated',
        'error_code': case(
            (MultimediaMetadata.status == 'processed', 'missing_processed'),
            (MultimediaMetadata.status == 'no_metadata', 'missing_no_metadata'),
            else_=MultimediaMetadata.error_code,
        ),
    }, synchronize_session=False)
    MultimediaFile.query.filter(MultimediaFile.path.in_(absent_paths)).update(
        {'status': 'missing', 'error_message': None},
        synchronize_session=False,
    )


def run_discovery_job(
    app,
    job_id: int,
    expected_token: str | None = None,
) -> None:
    """Discover one root in bounded, resumable per-folder transactions."""
    with app.app_context():
        now = datetime.utcnow()
        claim_query = MultimediaDiscoveryJob.query.filter_by(
            id=job_id,
            status='pending',
        )
        if expected_token is not None:
            claim_query = claim_query.filter_by(scan_token=expected_token)
        claimed = claim_query.update({
            'status': 'running',
            'started_at': now,
            'updated_at': now,
            'lease_expires_at': now + timedelta(seconds=DISCOVERY_LEASE_SECONDS),
        }, synchronize_session=False)
        db.session.commit()
        if not claimed:
            return

        job = MultimediaDiscoveryJob.query.get(job_id)
        root = MultimediaRoot.query.get(job.root_id)
        token = job.scan_token
        job.worker_pid = os.getpid()
        job.phase = 'preparing'
        job.current_item = None
        job.heartbeat_at = now
        job.checkpoint_at = now
        db.session.commit()
        record_worker_event('discovery', job_id, 'started', 'preparing')

        def require_lease():
            current = MultimediaDiscoveryJob.query.filter_by(
                id=job_id,
                scan_token=token,
            ).filter(
                MultimediaDiscoveryJob.status.in_(('running', 'stopping'))
            ).first()
            if current is None:
                raise DiscoveryWorkerLeaseLost(
                    'El trabajo fue reclamado por otro proceso.'
                )
            return current

        try:
            extensions = _media_extensions()
            while True:
                current_job = require_lease()
                if current_job.cancel_requested_at is not None:
                    break
                folder = MultimediaFolder.query.filter_by(
                    root_id=root.id,
                    discovery_generation=current_job.generation,
                    discovery_status='pending',
                ).order_by(MultimediaFolder.id).first()
                if folder is None:
                    break
                claim_now = datetime.utcnow()
                claimed = MultimediaDiscoveryJob.query.filter_by(
                    id=job_id,
                    scan_token=token,
                    status='running',
                    cancel_requested_at=None,
                ).update({
                    'last_folder_path': folder.relative_path,
                    'updated_at': claim_now,
                    'lease_expires_at': (
                        claim_now + timedelta(seconds=DISCOVERY_LEASE_SECONDS)
                    ),
                }, synchronize_session=False)
                if not claimed:
                    db.session.rollback()
                    current_job = require_lease()
                    if current_job.cancel_requested_at is not None:
                        break
                    continue
                folder.discovery_status = 'processing'
                folder.updated_at = claim_now
                current_job.phase = 'enumerating_folder'
                current_job.current_item = folder.path
                current_job.heartbeat_at = claim_now
                db.session.commit()
                record_worker_event(
                    'discovery',
                    job_id,
                    'folder_started',
                    'enumerating_folder',
                    item=folder.path,
                )
                _scan_folder(
                    app,
                    root,
                    folder,
                    current_job,
                    token,
                    extensions,
                )

            current_job = require_lease()
            manifest_complete = (
                current_job.cancel_requested_at is None and not current_job.folders_with_errors
                and _file_manifest_is_complete(current_job)
            )
            unavailable = manifest_complete and not os.path.isdir(root.root_path)
            db.session.rollback()
            db.session.connection().exec_driver_sql('BEGIN IMMEDIATE')
            current_job = require_lease()
            if current_job.cancel_requested_at is not None:
                _set_unfinished_folders_pending(current_job)
                current_job.status = 'stopped'
                current_job.file_manifest_version = 0
                current_job.phase = 'stopped'
                current_job.current_item = None
                record_worker_event('discovery', job_id, 'stopped', 'stopped')
            else:
                if (
                    current_job.folders_with_errors
                    or not manifest_complete or unavailable
                    or root.candidate_generation != current_job.generation
                ):
                    current_job.status = 'completed_with_errors'
                    current_job.file_manifest_version = 0
                    if unavailable:
                        root.availability_status = 'unavailable'
                        current_job.error_message = 'La ubicación dejó de estar disponible. Se conserva el inventario anterior.'
                        _upsert_root_folder(root, current_job.generation)
                    if not current_job.error_message:
                        current_job.error_message = (
                            'El descubrimiento no produjo un manifiesto '
                            'completo y verificable.'
                        )
                else:
                    current_job.status = 'completed'
                    current_job.file_manifest_version = 1
                    _reconcile_confirmed_absences(root, current_job.generation, current_job.include_subfolders)
                    root.active_generation = current_job.generation
                    root.candidate_generation = None
                    root.availability_status = 'available'
                    root.last_error = None
                    root.updated_at = datetime.utcnow()
                current_job.phase = 'completed'
                current_job.current_item = None
                record_worker_event(
                    'discovery',
                    job_id,
                    'completed',
                    'completed',
                    message=current_job.status,
                )
            current_job.active_lock = None
            current_job.lease_expires_at = None
            current_job.finished_at = datetime.utcnow()
            current_job.updated_at = current_job.finished_at
            current_job.heartbeat_at = current_job.finished_at
            current_job.checkpoint_at = current_job.finished_at
            current_job.worker_pid = None
            _clear_worker_identity(current_job)
            release_operation_lock(token)
            db.session.commit()
        except DiscoveryWorkerLeaseLost as exc:
            db.session.rollback()
            app.logger.info('Se detuvo el descubrimiento %s: %s', job_id, exc)
        except Exception as exc:
            record_worker_event(
                'discovery',
                job_id,
                'error',
                'worker_exception',
                message=traceback.format_exc()[-12000:],
            )
            db.session.rollback()
            app.logger.exception('Error ejecutando el descubrimiento %s', job_id)
            failed_job = MultimediaDiscoveryJob.query.get(job_id)
            if (
                failed_job
                and failed_job.status == 'running'
                and failed_job.scan_token == token
            ):
                failed_job.status = 'failed'
                failed_job.file_manifest_version = 0
                failed_job.active_lock = None
                failed_job.lease_expires_at = None
                failed_job.finished_at = datetime.utcnow()
                failed_job.updated_at = failed_job.finished_at
                failed_job.phase = 'failed'
                failed_job.heartbeat_at = failed_job.finished_at
                failed_job.worker_pid = None
                failed_job.error_message = _safe_error(exc, root.root_path)
                _clear_worker_identity(failed_job)
                release_operation_lock(token)
                db.session.commit()
                record_worker_event(
                    'discovery',
                    job_id,
                    'error',
                    'failed',
                    item=failed_job.current_item,
                    message=failed_job.error_message,
                )


def start_discovery_process(app, job_id: int) -> None:
    with _worker_registry_lock:
        if job_id in _active_worker_ids:
            return
        _active_worker_ids.add(job_id)
    process = None
    try:
        job = MultimediaDiscoveryJob.query.get(job_id)
        if job is None or job.status != 'pending' or job.worker_pid:
            db.session.rollback()
            return
        scan_token = job.scan_token
        db.session.rollback()
        environment = os.environ.copy()
        environment['MULTIMEDIA_DISCOVERY_DATABASE_URI'] = db.engine.url.render_as_string(
            hide_password=False,
        )
        environment['MULTIMEDIA_WORKER_LOG_DIR'] = str(worker_activity_directory(app))
        worker_executable = worker_python_executable(environment)
        process = subprocess.Popen(
            [
                worker_executable,
                '-m',
                'app.services.multimedia_folder_worker',
                str(job_id),
                scan_token,
                WORKER_OWNER_TOKEN,
            ],
            cwd=str(Path(__file__).resolve().parents[2]),
            env=environment,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            close_fds=True,
        )
        identity = None
        for _ in range(20):
            identity = process_start_identity(process.pid)
            if identity is not None:
                break
            time.sleep(0.05)
        parent_pid = os.getpid()
        parent_identity = process_start_identity(parent_pid)
        if identity is None or parent_identity is None:
            process.terminate()
            process.wait(timeout=PROCESS_EXIT_TIMEOUT_SECONDS)
            raise RuntimeError(
                'No se pudo verificar la identidad del proceso trabajador.'
            )
        db.session.connection().exec_driver_sql('BEGIN IMMEDIATE')
        current_job = MultimediaDiscoveryJob.query.filter_by(
            id=job_id,
            scan_token=scan_token,
            status='pending',
            worker_pid=None,
        ).first()
        if current_job is None:
            db.session.rollback()
            process.terminate()
            process.wait(timeout=PROCESS_EXIT_TIMEOUT_SECONDS)
            return
        current_job.worker_pid = process.pid
        current_job.worker_process_started_at = identity
        current_job.worker_parent_pid = parent_pid
        current_job.worker_parent_started_at = parent_identity
        current_job.worker_owner_token = WORKER_OWNER_TOKEN
        current_job.updated_at = datetime.utcnow()
        current_job.lease_expires_at = (
            current_job.updated_at + timedelta(seconds=DISCOVERY_LEASE_SECONDS)
        )
        scan_token = current_job.scan_token
        db.session.commit()
        with _process_registry_lock:
            _process_registry[process.pid] = process

        def watch_process():
            stderr_output = process.communicate()[1]
            exit_code = process.returncode
            try:
                with app.app_context():
                    finished_job = MultimediaDiscoveryJob.query.filter_by(
                        id=job_id,
                        scan_token=scan_token,
                        worker_pid=process.pid,
                    ).first()
                    if finished_job is None:
                        return
                    unexpected_exit = (
                        exit_code != 0
                        or finished_job.status == 'failed'
                        or finished_job.status in (
                            'pending',
                            'running',
                            'stopping',
                        )
                    )
                    if not unexpected_exit:
                        return

                    now = datetime.utcnow()
                    root = MultimediaRoot.query.get(finished_job.root_id)
                    last_operation = (
                        'Enumeración/persistencia de la carpeta {}'.format(
                            finished_job.last_folder_path
                        )
                        if finished_job.status in (
                            'running',
                            'failed',
                            'stopping',
                        ) and finished_job.last_folder_path
                        else 'Inicialización o espera de reclamación del trabajo'
                    )
                    stderr_text = (
                        stderr_output.decode('utf-8', errors='replace').strip()
                        if stderr_output
                        else ''
                    )
                    diagnostic = (
                        'Worker de descubrimiento finalizado inesperadamente.\n'
                        'Fecha: {timestamp}\n'
                        'Trabajo: {job_id}\n'
                        'PID: {pid}\n'
                        'Código de salida: {exit_code}\n'
                        'Última operación iniciada: {operation}\n'
                        'Última carpeta procesada correctamente: {completed}\n'
                        'Salida de error del worker:\n{stderr}'
                    ).format(
                        timestamp=now.isoformat(),
                        job_id=job_id,
                        pid=process.pid,
                        exit_code=exit_code,
                        operation=last_operation,
                        completed=(
                            finished_job.last_completed_folder_path or '(ninguna)'
                        ),
                        stderr=stderr_text or '(el proceso no escribió en stderr)',
                    )
                    record_worker_event(
                        'discovery',
                        job_id,
                        'worker_lost' if exit_code else 'worker_exit',
                        'worker_exit',
                        item=(
                            finished_job.last_folder_path
                            if finished_job.last_folder_path
                            else None
                        ),
                        message=stderr_text or 'Código de salida {}'.format(exit_code),
                    )

                    if finished_job.status in (
                        'pending',
                        'running',
                        'stopping',
                    ):
                        _set_unfinished_folders_pending(finished_job)
                        release_operation_lock(finished_job.scan_token)
                        finished_job.status = (
                            'stopped'
                            if finished_job.cancel_requested_at
                            else 'interrupted'
                        )
                        finished_job.active_lock = None
                        finished_job.lease_expires_at = None
                        finished_job.finished_at = now
                        _clear_worker_identity(finished_job)
                    if root and root.availability_status == 'checking':
                        root.availability_status = 'unknown'
                        root.last_error = (
                            'El worker terminó antes de completar el descubrimiento.'
                        )
                        root.updated_at = now
                    finished_job.error_message = diagnostic
                    finished_job.updated_at = now
                    app.logger.error('%s', diagnostic)
                    db.session.commit()
            finally:
                with _process_registry_lock:
                    _process_registry.pop(process.pid, None)
                from app.services.multimedia_automatic_sha import recover_automatic_sha
                with app.app_context():
                    recover_automatic_sha(app)

        threading.Thread(
            target=watch_process,
            name='multimedia-discovery-watch-{}'.format(job_id),
            daemon=True,
        ).start()
    except Exception as exc:
        if process is not None and process.poll() is None:
            process.terminate()
            process.wait(timeout=PROCESS_EXIT_TIMEOUT_SECONDS)
        with _worker_registry_lock:
            _active_worker_ids.discard(job_id)
        with app.app_context():
            job = MultimediaDiscoveryJob.query.filter_by(
                id=job_id,
                status='pending',
            ).first()
            if job is not None:
                job.status = 'failed'
                job.active_lock = None
                job.lease_expires_at = None
                job.finished_at = datetime.utcnow()
                job.updated_at = job.finished_at
                job.error_message = 'No se pudo iniciar el trabajador: {}'.format(
                    str(exc)[:1000]
                )
                _clear_worker_identity(job)
                release_operation_lock(job.scan_token)
                db.session.commit()
        raise
    finally:
        with _worker_registry_lock:
            _active_worker_ids.discard(job_id)


def _finish_stopped_job(job_id: int) -> MultimediaDiscoveryJob | None:
    job = MultimediaDiscoveryJob.query.get(job_id)
    if job is None:
        return None
    if job.status in ('stopped', 'cancelled'):
        return job
    if job.status not in ('running', 'stopping', 'pending'):
        raise RuntimeError('El descubrimiento ya no está activo.')
    now = datetime.utcnow()
    _set_unfinished_folders_pending(job)
    release_operation_lock(job.scan_token)
    job.status = 'stopped'
    job.active_lock = None
    job.lease_expires_at = None
    job.cancel_requested_at = job.cancel_requested_at or now
    job.finished_at = now
    job.updated_at = now
    job.error_message = None
    _clear_worker_identity(job)
    root = MultimediaRoot.query.get(job.root_id)
    if root and root.availability_status == 'checking':
        root.availability_status = 'unknown'
        root.updated_at = now
    db.session.commit()
    return job


def stop_discovery_job(
    job_id: int,
    grace_seconds: float = STOP_GRACE_SECONDS,
) -> MultimediaDiscoveryJob | None:
    job = MultimediaDiscoveryJob.query.get(job_id)
    if job is None:
        return None
    if job.status in ('stopped', 'cancelled'):
        return job
    if job.status not in ('pending', 'running', 'stopping'):
        raise RuntimeError('El descubrimiento no está activo.')

    now = datetime.utcnow()
    job.cancel_requested_at = job.cancel_requested_at or now
    worker_pid = job.worker_pid
    worker_identity = job.worker_process_started_at
    job.status = 'stopping'
    job.updated_at = now
    db.session.commit()
    record_worker_event(
        'discovery',
        job_id,
        'stop_requested',
        'stopping',
        item=job.current_item,
    )

    if not worker_pid:
        return _finish_stopped_job(job_id)

    alive = process_is_running(worker_pid, worker_identity)
    if alive is None:
        raise RuntimeError(
            'No se puede confirmar la identidad del worker; no se modificó su proceso.'
        )
    if alive and not wait_for_process_exit(
        worker_pid,
        worker_identity,
        grace_seconds,
    ):
        if not terminate_process(
            worker_pid,
            worker_identity,
            timeout=PROCESS_EXIT_TIMEOUT_SECONDS,
        ):
            raise RuntimeError(
                'No se pudo detener el worker; el inventario no se limpiará.'
            )
    if process_is_running(worker_pid, worker_identity) is True:
        raise RuntimeError(
            'El worker sigue activo; el inventario no se limpiará.'
        )
    return _finish_stopped_job(job_id)


def reconcile_discovery_job(job_id: int) -> MultimediaDiscoveryJob | None:
    recover_expired_discovery_jobs()
    return MultimediaDiscoveryJob.query.get(job_id)


def serialize_discovery_job(job: MultimediaDiscoveryJob) -> dict:
    from app.services.multimedia_automatic_sha import automatic_sha_job
    from app.services.multimedia_index_jobs import INDEX_RESUMABLE, index_waiting_for_lock, index_worker_state
    sha_job = automatic_sha_job(job.id) if job.automatic_sha_path else None
    alive = process_is_running(
        job.worker_pid,
        job.worker_process_started_at,
    )
    display_status = job.status
    no_progress_observed = bool(
        job.checkpoint_at
        and (datetime.utcnow() - job.checkpoint_at).total_seconds() >= 120
        and alive is True
    )
    if (
        job.status == 'running'
        and job.lease_expires_at
        and job.lease_expires_at <= datetime.utcnow()
        and alive is True
    ):
        display_status = (
            'stalled'
            if job.checkpoint_at
            and (datetime.utcnow() - job.checkpoint_at).total_seconds() >= 900
            else 'blocked'
        )
    elif job.status == 'running' and alive is False:
        display_status = 'worker_lost'
    elif job.status == 'interrupted':
        display_status = 'worker_lost'
    elif job.status == 'failed':
        display_status = 'error'
    total = job.folders_total
    percent = 100 if job.status in (
        'completed',
        'completed_with_errors',
        'stopped',
        'cancelled',
    ) else (
        min(99, round(job.folders_processed * 100 / total)) if total else 0
    )
    root = MultimediaRoot.query.get(job.root_id)
    folder_errors = MultimediaFolder.query.filter(
        MultimediaFolder.root_id == job.root_id,
        MultimediaFolder.discovery_generation == job.generation,
        MultimediaFolder.discovery_status.in_(
            ('partial', 'error', 'unavailable')
        ),
    ).order_by(MultimediaFolder.id).all()
    activity = get_worker_events('discovery', job.id, since=job.created_at)
    resumable = job.status in (
        'interrupted',
        'failed',
        'completed_with_errors',
        'stopped',
        'cancelled',
    )
    selected_folder_id = None
    selected_path = job.verification_path or job.automatic_sha_path
    if root and root.active_generation == job.generation and selected_path:
        selected_folder_id = db.session.query(MultimediaFolder.id).filter_by(
            root_id=root.id, discovery_generation=job.generation,
            path=selected_path,
        ).scalar()
    sha_blocked = bool(
        job.automatic_sha_path and not sha_job and job.status == 'completed'
        and root and root.active_generation == job.generation
        and index_waiting_for_lock(root.root_path)
    )
    sha_state = sha_job.status if sha_job else None
    if sha_job and sha_job.worker_pid and sha_job.status in ('pending', 'running', 'stopping'):
        live = index_worker_state(sha_job)
        if live is None:
            sha_state = 'identity_unverified'
        elif not live:
            sha_state = 'worker_lost'
        elif sha_job.status == 'running' and sha_job.lease_expires_at and sha_job.lease_expires_at < datetime.utcnow():
            sha_state = 'stalled'
    return {
        'id': job.id,
        'root_id': job.root_id,
        'root_label': root.label if root else None,
        'root_path': root.root_path if root else None,
        'include_subfolders': job.include_subfolders,
        'verification_path': job.verification_path,
        'verification_folder_id': selected_folder_id if job.verification_path else None,
        'sha_mode': 'automatic' if job.automatic_sha_path else 'manual',
        'automatic_sha': ({
            'job_id': sha_job.id if sha_job else None,
            'path': job.automatic_sha_path,
            'folder_id': selected_folder_id,
            'status': sha_state if sha_job else (
                'failed' if job.automatic_sha_error else 'blocked' if sha_blocked else 'waiting'
                if job.status in ('completed', 'pending', 'running', 'stopping') else 'paused'
            ),
            'error': sha_job.error_message if sha_job else job.automatic_sha_error,
            'stoppable': bool(sha_job and sha_job.status in ('pending', 'running')),
            'resumable': bool(sha_job and sha_job.status in INDEX_RESUMABLE),
            'processed': sha_job.files_processed + sha_job.files_skipped if sha_job else 0,
            'total': sha_job.files_found if sha_job else 0,
        } if job.automatic_sha_path else None),
        'status': display_status,
        'persisted_status': job.status,
        'generation': job.generation,
        'folders_total': total,
        'folders_processed': job.folders_processed,
        'folders_pending': max(total - job.folders_processed, 0),
        'folders_with_errors': job.folders_with_errors,
        'files_found': job.files_found,
        'last_folder': job.last_completed_folder_path or job.last_folder_path,
        'percent': percent,
        'error_message': job.error_message,
        'folder_errors': [{
            'path': folder.path,
            'relative_path': folder.relative_path,
            'status': folder.discovery_status,
            'error': folder.last_error,
        } for folder in folder_errors],
        'resumable': resumable,
        'stoppable': job.status in ('pending', 'running', 'stopping'),
        'worker_alive': alive,
        'no_progress_observed': no_progress_observed,
        'worker_pid': job.worker_pid or next(
            (
                event.get('worker_pid')
                for event in reversed(activity)
                if event.get('worker_pid') is not None
            ),
            None,
        ),
        'phase': job.phase or (
            'stopped' if job.status in ('stopped', 'cancelled')
            else 'completed' if job.status in ('completed', 'completed_with_errors')
            else 'failed' if job.status == 'failed'
            else 'waiting'
        ),
        'current_item': job.current_item,
        'last_completed_item': job.last_completed_folder_path,
        'heartbeat_at': (
            job.heartbeat_at.isoformat() if job.heartbeat_at else None
        ),
        'checkpoint_at': (
            job.checkpoint_at.isoformat() if job.checkpoint_at else None
        ),
        'activity': activity,
        'updated_at': job.updated_at.isoformat() if job.updated_at else None,
        'lease_expires_at': (
            job.lease_expires_at.isoformat() if job.lease_expires_at else None
        ),
        'created_at': job.created_at.isoformat() if job.created_at else None,
        'started_at': job.started_at.isoformat() if job.started_at else None,
        'finished_at': job.finished_at.isoformat() if job.finished_at else None,
    }


def get_discovery_job(job_id: int) -> dict | None:
    job = reconcile_discovery_job(job_id)
    return serialize_discovery_job(job) if job else None


def list_discovery_jobs(root_id: int, limit: int = 20) -> list:
    jobs = MultimediaDiscoveryJob.query.filter_by(
        root_id=root_id
    ).order_by(
        MultimediaDiscoveryJob.created_at.desc(),
        MultimediaDiscoveryJob.id.desc(),
    ).limit(limit).all()
    return [serialize_discovery_job(job) for job in jobs]
