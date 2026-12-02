"""Incremental, read-only inventory of registered multimedia files."""
from __future__ import annotations

import hashlib
import logging
import ntpath
import os
import re
import threading
import time
import traceback
import uuid
from datetime import datetime, timedelta
from pathlib import Path, PureWindowsPath
from typing import Callable, Dict, Iterable, Optional

import rawpy
from PIL import Image, UnidentifiedImageError
from sqlalchemy import and_, func, or_
from sqlalchemy.exc import IntegrityError

from app import db
from app.models.database import FileType
from app.models.multimedia import (
    MultimediaDiscoveredFile,
    MultimediaDuplicateReview,
    MultimediaFile,
    MultimediaIndexJob,
    MultimediaRoot,
)
from app.services.multimedia_operation_lock import (
    acquire_operation_lock,
    release_operation_lock,
)
from app.services.multimedia_worker_activity import (
    get_worker_events,
    record_worker_event,
)
from app.services.media_metadata import read_image_metadata

HASH_BLOCK_SIZE = 1024 * 1024
LEASE_SECONDS = 300
HEARTBEAT_INTERVAL = 30
MANIFEST_QUERY_BATCH_SIZE = 200
MANIFEST_FOLDER_BATCH_SIZE = 400
_SHA256_RE = re.compile(r'^[0-9a-f]{64}$')
logger = logging.getLogger(__name__)
_worker_registry_lock = threading.Lock()
_active_worker_ids = set()

RAW_EXTENSIONS = {
    '.3fr', '.arw', '.cr2', '.cr3', '.dcr', '.dng', '.erf', '.fff',
    '.iiq', '.kdc', '.mef', '.mos', '.mrw', '.nef', '.nrw', '.orf',
    '.pef', '.raf', '.raw', '.rw2', '.rwl', '.sr2', '.srf', '.x3f',
}


class FileChangedDuringIndexError(OSError):
    """Raised when a source file changes while its hash is being calculated."""


class WorkerLeaseLost(RuntimeError):
    """Raised when another request has resumed or claimed this indexing job."""


def valid_sha256_condition():
    """SQL predicate shared by exact-duplicate queries."""
    return and_(
        MultimediaFile.sha256.isnot(None),
        func.length(MultimediaFile.sha256) == 64,
        MultimediaFile.sha256.op('GLOB')('[0-9a-f]' * 64),
    )


def normalize_path(path: Path) -> str:
    """Return a canonical absolute path without following the final path again."""
    return os.path.normcase(os.path.normpath(str(path)))


def _validate_root(root: Path) -> Path:
    if not root.is_absolute():
        raise ValueError('La ruta de la carpeta debe ser absoluta.')
    if any(_is_link_or_junction(part) for part in (root, *root.parents)):
        raise ValueError(
            'La carpeta raíz no puede incluir enlaces simbólicos o junctions.'
        )
    resolved = root.resolve(strict=True)
    if not resolved.is_dir():
        raise NotADirectoryError(str(resolved))
    if normalize_path(resolved) != normalize_path(root):
        raise ValueError('La carpeta raíz cambió durante su validación.')
    return resolved


def normalize_root(folder_path: str) -> Path:
    """Validate and resolve a user-supplied root directory."""
    if not isinstance(folder_path, str) or not folder_path.strip():
        raise ValueError('Se requiere una ruta de carpeta.')

    root = Path(folder_path).expanduser()
    return _validate_root(root)


def _stat_signature(stat_result) -> tuple:
    return (
        stat_result.st_size,
        stat_result.st_mtime_ns,
        getattr(stat_result, 'st_ctime_ns', None) if os.name != 'nt' else None,
        getattr(stat_result, 'st_dev', None),
        getattr(stat_result, 'st_ino', None),
    )


def calculate_sha256(
    file_path: Path,
    heartbeat: Optional[Callable[[], None]] = None
) -> str:
    """Hash a file in bounded blocks, optionally renewing the job lease."""
    digest = hashlib.sha256()
    last_heartbeat = time.monotonic()
    bytes_read = 0
    with file_path.open('rb') as source:
        initial_stat = os.fstat(source.fileno())
        while True:
            block = source.read(HASH_BLOCK_SIZE)
            if not block:
                break
            digest.update(block)
            bytes_read += len(block)
            if heartbeat and time.monotonic() - last_heartbeat >= HEARTBEAT_INTERVAL:
                heartbeat()
                last_heartbeat = time.monotonic()
        final_stat = os.fstat(source.fileno())
    path_stat = file_path.stat()
    if (
        _stat_signature(initial_stat) != _stat_signature(final_stat)
        or _stat_signature(final_stat) != _stat_signature(path_stat)
        or bytes_read != initial_stat.st_size
        or bytes_read != final_stat.st_size
    ):
        raise FileChangedDuringIndexError(
            'El archivo cambió o fue sustituido mientras se calculaba su hash.'
        )
    return digest.hexdigest()


def _capture_time(exif: Optional[dict]) -> Optional[datetime]:
    if not exif:
        return None
    for key in ('DateTimeOriginal', 'DateTimeDigitized', 'DateTime'):
        value = exif.get(key)
        if not value:
            continue
        try:
            return datetime.strptime(str(value), '%Y:%m:%d %H:%M:%S')
        except ValueError:
            continue
    return None


def _extract_image_metadata(file_path: Path) -> Dict[str, object]:
    """Return available image metadata without making it a registration requirement."""
    extension = file_path.suffix.lower()
    try:
        if extension in RAW_EXTENSIONS:
            with rawpy.imread(str(file_path)) as raw_image:
                raw_metadata = getattr(raw_image, 'metadata', None)
                sizes = raw_image.sizes
                captured_at = getattr(raw_metadata, 'timestamp', None)
                if isinstance(captured_at, (int, float)):
                    captured_at = datetime.fromtimestamp(captured_at)
                if not isinstance(captured_at, datetime):
                    captured_at = None
                return {
                    'width': getattr(sizes, 'width', None),
                    'height': getattr(sizes, 'height', None),
                    'format': extension.lstrip('.').upper(),
                    'captured_at': captured_at,
                    'camera_make': getattr(raw_metadata, 'make', None),
                    'camera_model': getattr(raw_metadata, 'model', None),
                }

        image_info, exif, _ = read_image_metadata(file_path)
        if not image_info:
            return {}
        return {
            'width': image_info.get('width'),
            'height': image_info.get('height'),
            'format': image_info.get('format'),
            'captured_at': _capture_time(exif),
            'camera_make': (exif or {}).get('Make'),
            'camera_model': (exif or {}).get('Model'),
        }
    except (
        OSError,
        ValueError,
        TypeError,
        UnidentifiedImageError,
        Image.DecompressionBombError,
        rawpy.LibRawError,
    ) as exc:
        logger.warning('No se pudieron extraer metadatos de %s: %s', file_path, exc)
        return {}


def _media_extensions() -> Dict[str, str]:
    return {
        row.extension.lower(): row.type.lower()
        for row in FileType.query.all()
        if row.type and row.extension
    }


class DiscoveryManifestError(RuntimeError):
    """Raised when an inventory job has no complete current file manifest."""


def _manifest_path(value: str) -> str:
    if PureWindowsPath(value).is_absolute() and not Path(value).is_absolute():
        return ntpath.normcase(ntpath.normpath(value))
    return normalize_path(Path(value))


def _manifest_relative_path(path: str, root_path: str) -> str:
    if PureWindowsPath(path).is_absolute() and not Path(path).is_absolute():
        return ntpath.relpath(path, root_path).replace('\\', '/')
    return os.path.relpath(path, root_path).replace(os.sep, '/')


def _iter_discovered_files(
    root_id: int,
    generation: int,
    folder_ids: Iterable[int],
    extensions: Optional[Iterable[str]] = None,
):
    """Read manifest rows in stable, bounded batches without walking folders."""
    extension_filter = tuple(sorted(set(extensions or ())))
    ordered_folder_ids = sorted(set(folder_ids))
    for offset in range(0, len(ordered_folder_ids), MANIFEST_FOLDER_BATCH_SIZE):
        folder_batch = ordered_folder_ids[
            offset:offset + MANIFEST_FOLDER_BATCH_SIZE
        ]
        last_id = 0
        while True:
            query = MultimediaDiscoveredFile.query.filter_by(
                root_id=root_id,
                discovery_generation=generation,
            ).filter(
                MultimediaDiscoveredFile.folder_id.in_(folder_batch),
                MultimediaDiscoveredFile.id > last_id,
            )
            if extension_filter:
                query = query.filter(
                    MultimediaDiscoveredFile.extension.in_(extension_filter)
                )
            elif extensions is not None:
                return
            batch = query.order_by(
                MultimediaDiscoveredFile.id
            ).limit(MANIFEST_QUERY_BATCH_SIZE).all()
            if not batch:
                break
            for record in batch:
                yield record
            last_id = batch[-1].id


def _validate_discovery_manifest(
    root: Path,
    discovery_root_id: Optional[int],
    discovery_generation: Optional[int],
    discovery_folder_id: Optional[int],
    *,
    require_active: bool = True,
) -> dict:
    source_fields = (
        discovery_root_id,
        discovery_generation,
        discovery_folder_id,
    )
    if any(type(value) is not int for value in source_fields):
        raise DiscoveryManifestError(
            'El trabajo SHA-256 debe estar asociado a un descubrimiento '
            'completado y vigente.'
        )

    from app.services.multimedia_discovery_sources import (
        DiscoverySourceError,
        get_discovery_source_by_id,
    )

    try:
        source = get_discovery_source_by_id(*source_fields)
    except DiscoverySourceError as exc:
        raise DiscoveryManifestError(str(exc)) from exc

    discovery = source['job']
    if discovery.status != 'completed':
        raise DiscoveryManifestError(
            'El descubrimiento no terminó correctamente. '
            'Completa un nuevo descubrimiento antes de iniciar SHA-256.'
        )
    if discovery.file_manifest_version != 1:
        raise DiscoveryManifestError(
            'El descubrimiento no contiene un manifiesto compatible '
            '(versión 1). Completa un nuevo descubrimiento.'
        )
    if (
        discovery.generation != discovery_generation
    ):
        raise DiscoveryManifestError(
            'El manifiesto pertenece a una generación antigua. '
            'Selecciona una generación completa.'
        )
    if (
        require_active
        and source['root'].active_generation != discovery_generation
    ):
        raise DiscoveryManifestError(
            'Solo se pueden iniciar análisis nuevos sobre la generación '
            'activa del descubrimiento.'
        )
    if _manifest_path(source['folder'].path) != _manifest_path(str(root)):
        raise DiscoveryManifestError(
            'La carpeta del trabajo no coincide con el alcance del descubrimiento.'
        )

    folders = source['folders']
    folder_by_id = {folder.id: folder for folder in folders}
    folder_ids = sorted(folder_by_id)
    if not folder_ids:
        raise DiscoveryManifestError(
            'El alcance seleccionado no contiene carpetas descubiertas.'
        )

    extension_types = _media_extensions()
    files_per_folder = {folder_id: 0 for folder_id in folder_ids}
    manifest_count = 0
    media_count = 0
    for record in _iter_discovered_files(
        discovery_root_id,
        discovery_generation,
        folder_ids,
    ):
        folder = folder_by_id.get(record.folder_id)
        if folder is None:
            raise DiscoveryManifestError(
                'El manifiesto contiene un archivo fuera del alcance seleccionado.'
            )
        if record.stat_error:
            raise DiscoveryManifestError(
                'El manifiesto contiene archivos sin metadatos verificables. '
                'Completa de nuevo el descubrimiento.'
            )
        if (
            type(record.size_bytes) is not int
            or record.size_bytes < 0
            or type(record.mtime_ns) is not int
            or not record.attempt_token
        ):
            raise DiscoveryManifestError(
                'El manifiesto contiene metadatos incompletos. '
                'Completa de nuevo el descubrimiento.'
            )
        if (
            not isinstance(record.path, str)
            or not record.path
            or not (
                Path(record.path).is_absolute()
                or PureWindowsPath(record.path).is_absolute()
            )
            or not isinstance(record.filename, str)
            or not record.filename
            or not isinstance(record.extension, str)
            or record.extension != record.extension.lower()
        ):
            raise DiscoveryManifestError(
                'El manifiesto contiene una ruta de archivo no válida.'
            )

        windows_path = (
            PureWindowsPath(record.path).is_absolute()
            and not Path(record.path).is_absolute()
        )
        parent_path = (
            ntpath.dirname(record.path)
            if windows_path
            else os.path.dirname(record.path)
        )
        basename = (
            ntpath.basename(record.path)
            if windows_path
            else os.path.basename(record.path)
        )
        expected_relative = _manifest_relative_path(
            record.path,
            source['root'].root_path,
        )
        if (
            _manifest_path(parent_path) != _manifest_path(folder.path)
            or basename != record.filename
            or record.relative_path.replace('\\', '/') != expected_relative
            or PureWindowsPath(record.filename).suffix.lower()
            != record.extension.lower()
        ):
            raise DiscoveryManifestError(
                'El manifiesto contiene rutas o nombres inconsistentes.'
            )

        expected_media_type = extension_types.get(record.extension.lower())
        if record.media_type != expected_media_type:
            raise DiscoveryManifestError(
                'Los tipos multimedia del manifiesto ya no coinciden con '
                'la configuración actual. Completa de nuevo el descubrimiento.'
            )

        files_per_folder[record.folder_id] += 1
        manifest_count += 1
        if expected_media_type:
            media_count += 1

    expected_count = sum(folder.direct_file_count for folder in folders)
    if (
        manifest_count != expected_count
        or any(
            files_per_folder[folder.id] != folder.direct_file_count
            for folder in folders
        )
    ):
        raise DiscoveryManifestError(
            'El manifiesto está incompleto o no coincide con las carpetas '
            'descubiertas. Completa de nuevo el descubrimiento.'
        )

    return {
        'source': source,
        'folder_ids': folder_ids,
        'extension_types': extension_types,
        'files_found': media_count,
    }


def _is_link_or_junction(path: Path) -> bool:
    is_junction = getattr(path, 'is_junction', None)
    return path.is_symlink() or bool(is_junction and is_junction())


def _validate_manifest_file_path(file_path: Path, root: Path) -> None:
    if _is_link_or_junction(file_path):
        raise PermissionError(
            'El archivo descubierto fue sustituido por un enlace.'
        )

    root_path = normalize_path(root.resolve(strict=True))
    parent = file_path.parent
    while True:
        if _is_link_or_junction(parent):
            raise PermissionError(
                'Una carpeta descubierta fue sustituida por un enlace.'
            )
        if normalize_path(parent) == root_path:
            break
        next_parent = parent.parent
        if next_parent == parent:
            raise PermissionError(
                'La ruta del manifiesto está fuera de la carpeta seleccionada.'
            )
        parent = next_parent

    resolved_file = file_path.resolve(strict=True)
    try:
        common_path = normalize_path(Path(os.path.commonpath((
            root_path,
            normalize_path(resolved_file),
        ))))
    except ValueError as exc:
        raise PermissionError(
            'La ruta del manifiesto está fuera de la carpeta seleccionada.'
        ) from exc
    if common_path != root_path:
        raise PermissionError(
            'La ruta del manifiesto está fuera de la carpeta seleccionada.'
        )


def _job_payload(job: MultimediaIndexJob) -> dict:
    def serialize(value):
        return value.isoformat() if value else None

    worker_alive = is_index_worker_active(job.id)
    display_status = job.status
    if job.status == 'running' and not worker_alive:
        display_status = 'worker_lost'
    elif (
        job.status == 'running'
        and worker_alive
        and job.checkpoint_at
        and (datetime.utcnow() - job.checkpoint_at).total_seconds() >= 900
    ):
        display_status = 'stalled'
    elif job.status == 'interrupted':
        display_status = 'worker_lost'
    elif job.status == 'failed':
        display_status = 'error'
    activity = get_worker_events('inventory', job.id)
    return {
        'id': job.id,
        'root_path': job.root_path,
        'status': display_status,
        'persisted_status': job.status,
        'force_rehash': job.force_rehash,
        'files_found': job.files_found,
        'files_processed': job.files_processed,
        'files_skipped': job.files_skipped,
        'files_with_errors': job.files_with_errors,
        'directories_scanned': job.directories_scanned,
        'directories_with_errors': job.directories_with_errors,
        'last_path': job.last_path,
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
        'no_progress_observed': (
            worker_alive
            and job.checkpoint_at is not None
            and (datetime.utcnow() - job.checkpoint_at).total_seconds() >= 120
        ),
        'phase': job.phase,
        'current_item': job.current_item,
        'heartbeat_at': serialize(job.heartbeat_at),
        'checkpoint_at': serialize(job.checkpoint_at),
        'activity': activity,
        'resumable': display_status in ('worker_lost', 'error'),
    }


def get_index_job(job_id: int) -> Optional[dict]:
    recover_expired_index_jobs()
    job = MultimediaIndexJob.query.get(job_id)
    if job is None:
        return None
    return _job_payload(job)


def recover_expired_index_jobs() -> int:
    """Release jobs whose in-process worker is no longer registered."""
    now = datetime.utcnow()
    query = MultimediaIndexJob.query.filter(
        MultimediaIndexJob.status.in_(('pending', 'running')),
    )
    with _worker_registry_lock:
        active_worker_ids = tuple(_active_worker_ids)
    lost_jobs = [
        job for job in query.all()
        if job.id not in active_worker_ids
        and not (
            job.automatic_discovery_job_id is not None
            and job.status == 'pending'
            and job.lease_expires_at and job.lease_expires_at > now
        )
    ]
    for job in lost_jobs:
        release_operation_lock(job.scan_token)
    if lost_jobs:
        lost_ids = [job.id for job in lost_jobs]
        recovered = MultimediaIndexJob.query.filter(
            MultimediaIndexJob.id.in_(lost_ids),
            MultimediaIndexJob.status.in_(('pending', 'running')),
        ).update({
            'status': 'interrupted',
            'active_lock': None,
            'lease_expires_at': None,
            'worker_pid': None,
            'phase': 'worker_lost',
            'updated_at': now,
        }, synchronize_session=False)
    else:
        recovered = 0
    if lost_jobs:
        db.session.commit()
    else:
        db.session.rollback()
    for job in lost_jobs:
        record_worker_event(
            'inventory',
            job.id,
            'worker_lost',
            'worker_lost',
            message='No se encontró el worker registrado; progreso persistido conservado.',
            worker_pid=job.worker_pid,
        )
    return recovered


class IndexJobConflict(RuntimeError):
    """An operation lock or an automatic request already exists."""


def create_index_job(
    root: Path,
    force_rehash: bool = False,
    operation_root: Optional[Path] = None,
    *,
    discovery_root_id: int,
    discovery_generation: int,
    discovery_folder_id: int,
    automatic_discovery_job_id: Optional[int] = None,
) -> MultimediaIndexJob:
    _validate_discovery_manifest(
        root,
        discovery_root_id,
        discovery_generation,
        discovery_folder_id,
    )
    recover_expired_index_jobs()
    canonical_root = normalize_path(root)
    now = datetime.utcnow()
    job = MultimediaIndexJob(
        root_path=canonical_root,
        active_lock='inventory',
        status='pending',
        scan_token=str(uuid.uuid4()),
        force_rehash=force_rehash,
        automatic_discovery_job_id=automatic_discovery_job_id,
        discovery_root_id=discovery_root_id,
        discovery_generation=discovery_generation,
        discovery_folder_id=discovery_folder_id,
        lease_expires_at=now + timedelta(seconds=LEASE_SECONDS),
    )
    db.session.add(job)
    try:
        db.session.flush()
        acquire_operation_lock(
            normalize_path(operation_root or root),
            'inventory',
            job.id,
            job.scan_token,
        )
        if automatic_discovery_job_id is not None:
            db.session.flush()
            active_generation = db.session.query(MultimediaRoot.active_generation).filter_by(
                id=discovery_root_id,
            ).scalar()
            if active_generation != discovery_generation:
                db.session.rollback()
                raise DiscoveryManifestError('La generación del descubrimiento ya no está activa.')
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        raise IndexJobConflict('Ya hay una operación activa para el inventario.')
    return job


def resume_index_job(
    job_id: int,
    operation_root: Optional[Path] = None,
) -> Optional[MultimediaIndexJob]:
    recover_expired_index_jobs()
    with _worker_registry_lock:
        if job_id in _active_worker_ids:
            raise RuntimeError('El trabajador de esta indexación sigue activo.')
    job = MultimediaIndexJob.query.get(job_id)
    if job is None:
        return None

    _validate_discovery_manifest(
        Path(job.root_path),
        job.discovery_root_id,
        job.discovery_generation,
        job.discovery_folder_id,
        require_active=False,
    )

    now = datetime.utcnow()
    if job.status in ('pending', 'running') and job.lease_expires_at and job.lease_expires_at > now:
        raise RuntimeError('La indexación sigue activa o está a punto de iniciarse.')
    if job.status not in ('interrupted', 'failed', 'running', 'pending'):
        raise RuntimeError('El trabajo no está disponible para reanudarse.')
    root = Path(job.root_path)
    try:
        _validate_root(root)
    except (OSError, ValueError):
        raise RuntimeError('La carpeta que se estaba indexando no está disponible.')

    previous_token = job.scan_token
    job.status = 'pending'
    job.active_lock = 'inventory'
    job.scan_token = str(uuid.uuid4())
    job.files_found = 0
    job.files_processed = 0
    job.files_skipped = 0
    job.files_with_errors = 0
    job.directories_scanned = 0
    job.directories_with_errors = 0
    job.last_path = None
    job.error_message = None
    job.lease_expires_at = now + timedelta(seconds=LEASE_SECONDS)
    job.phase = 'waiting_for_worker'
    job.current_item = None
    job.worker_pid = None
    job.heartbeat_at = now
    job.started_at = None
    job.finished_at = None
    job.updated_at = now
    try:
        release_operation_lock(previous_token)
        acquire_operation_lock(
            normalize_path(operation_root or root),
            'inventory',
            job.id,
            job.scan_token,
        )
        db.session.commit()
        record_worker_event(
            'inventory',
            job.id,
            'resumed',
            'waiting_for_worker',
            message='Se conserva el último checkpoint confirmado.',
        )
    except IntegrityError:
        db.session.rollback()
        raise IndexJobConflict('Ya hay una operación activa para el inventario.')
    return job


def _renew_lease(job_id: int, scan_token: str) -> None:
    job = MultimediaIndexJob.query.filter_by(
        id=job_id,
        scan_token=scan_token,
        status='running'
    ).first()
    if job is None:
        raise WorkerLeaseLost('El trabajo fue reclamado por otro proceso.')
    now = datetime.utcnow()
    job.lease_expires_at = now + timedelta(seconds=LEASE_SECONDS)
    job.heartbeat_at = now
    db.session.commit()
    record_worker_event(
        'inventory',
        job_id,
        'heartbeat',
        job.phase or 'working',
        item=job.current_item,
    )


def is_index_worker_active(job_id: int) -> bool:
    with _worker_registry_lock:
        return job_id in _active_worker_ids


def _file_error_record(
    file_path: Path,
    media_type: str,
    scan_token: str,
    error: OSError
) -> None:
    canonical_path = normalize_path(file_path)
    now = datetime.utcnow()
    record = MultimediaFile.query.filter_by(path=canonical_path).first()
    if record is None:
        record = MultimediaFile(
            path=canonical_path,
            folder_path=normalize_path(file_path.parent),
            filename=file_path.name,
            extension=file_path.suffix.lower(),
            media_type=media_type,
        )
        db.session.add(record)
    record.last_seen_at = now
    record.last_seen_token = scan_token
    record.status = 'error'
    record.error_message = str(error)[:4000]


def _index_file(
    file_path: Path,
    media_type: str,
    scan_token: str,
    heartbeat: Callable[[], None],
    verification_job_id: Optional[int] = None,
    manifest_record: Optional[MultimediaDiscoveredFile] = None,
) -> str:
    """Hash a manifested file; size and mtime are change indicators, not proof."""
    canonical_path = normalize_path(file_path)
    folder_path = normalize_path(file_path.parent)
    initial_stat = file_path.stat()
    now = datetime.utcnow()
    existing = MultimediaFile.query.filter_by(path=canonical_path).first()

    snapshot_matches = (
        manifest_record is None
        or (
            manifest_record.size_bytes == initial_stat.st_size
            and manifest_record.mtime_ns == initial_stat.st_mtime_ns
        )
    )
    if (
        existing
        and (
            existing.last_verified_job_id == verification_job_id
            if verification_job_id is not None else snapshot_matches
        )
        and existing.status == 'indexed'
        and existing.size_bytes == initial_stat.st_size
        and existing.mtime_ns == initial_stat.st_mtime_ns
        and isinstance(existing.sha256, str)
        and _SHA256_RE.fullmatch(existing.sha256)
    ):
        existing.folder_path = folder_path
        existing.filename = file_path.name
        existing.extension = file_path.suffix.lower()
        existing.media_type = media_type
        existing.last_seen_at = now
        existing.last_seen_token = scan_token
        existing.status = 'indexed'
        existing.error_message = None
        return 'skipped'

    digest = calculate_sha256(file_path, heartbeat)
    final_stat = file_path.stat()
    if _stat_signature(final_stat) != _stat_signature(initial_stat):
        raise FileChangedDuringIndexError(
            'El archivo cambió mientras se calculaba su hash.'
        )

    metadata = (
        _extract_image_metadata(file_path)
        if media_type == 'image'
        else {}
    )
    final_stat = file_path.stat()
    if _stat_signature(final_stat) != _stat_signature(initial_stat):
        raise FileChangedDuringIndexError(
            'El archivo cambió mientras se extraían sus metadatos.'
        )

    if existing is None:
        existing = MultimediaFile(
            path=canonical_path,
            folder_path=folder_path,
            filename=file_path.name,
            extension=file_path.suffix.lower(),
            media_type=media_type,
        )
        db.session.add(existing)

    existing.folder_path = folder_path
    existing.filename = file_path.name
    existing.extension = file_path.suffix.lower()
    existing.media_type = media_type
    identity_changed = (
        existing.id is not None
        and (
            existing.sha256 != digest
            or existing.size_bytes != final_stat.st_size
            or existing.mtime_ns != final_stat.st_mtime_ns
        )
    )
    if identity_changed:
        existing.last_verified_job_id = None
        MultimediaDuplicateReview.query.filter_by(file_id=existing.id).delete(
            synchronize_session=False
        )
        existing.visual_phash = None
        existing.visual_dhash = None
        existing.visual_algorithm_version = None
        existing.visual_status = None
        existing.visual_analyzed_at = None
        existing.visual_signature = None
        existing.visual_error = None
    existing.size_bytes = final_stat.st_size
    existing.mtime_ns = final_stat.st_mtime_ns
    existing.sha256 = digest
    existing.width = metadata.get('width')
    existing.height = metadata.get('height')
    existing.format = metadata.get('format')
    existing.captured_at = metadata.get('captured_at')
    existing.camera_make = metadata.get('camera_make')
    existing.camera_model = metadata.get('camera_model')
    existing.indexed_at = now
    existing.last_seen_at = now
    existing.last_seen_token = scan_token
    if verification_job_id is not None:
        existing.last_verified_job_id = verification_job_id
    existing.status = 'indexed'
    existing.error_message = None
    return 'processed'


def _mark_missing(
    root_path: str,
    scan_token: str,
    allowed_directories: Optional[Iterable[str]] = None,
    allowed_extensions: Optional[Iterable[str]] = None,
    confirmed_at: Optional[datetime] = None,
) -> None:
    extension_filter = (
        tuple(set(allowed_extensions))
        if allowed_extensions is not None
        else None
    )
    unseen = or_(
        MultimediaFile.last_seen_token.is_(None),
        MultimediaFile.last_seen_token != scan_token
    )
    if confirmed_at is not None:
        unseen = and_(unseen, MultimediaFile.last_seen_at <= confirmed_at)
    if allowed_directories is not None:
        paths = list(dict.fromkeys(allowed_directories))
        for offset in range(0, len(paths), 500):
            scope = MultimediaFile.folder_path.in_(paths[offset:offset + 500])
            query = MultimediaFile.query.filter(scope, unseen)
            if extension_filter is not None:
                query = query.filter(
                    MultimediaFile.extension.in_(extension_filter)
                )
            missing_ids = [
                record_id
                for (record_id,) in query.with_entities(MultimediaFile.id).all()
            ]
            for id_offset in range(0, len(missing_ids), 500):
                MultimediaDuplicateReview.query.filter(
                    MultimediaDuplicateReview.file_id.in_(
                        missing_ids[id_offset:id_offset + 500]
                    )
                ).delete(synchronize_session=False)
            query.update(
                {'status': 'missing', 'error_message': None},
                synchronize_session=False
            )
        return

    separator = os.sep
    prefix = root_path.rstrip(separator) + separator
    in_root = or_(
        MultimediaFile.folder_path == root_path,
        and_(
            MultimediaFile.folder_path >= prefix,
            MultimediaFile.folder_path < prefix + '\uffff'
        )
    )
    query = MultimediaFile.query.filter(in_root, unseen)
    if extension_filter is not None:
        query = query.filter(MultimediaFile.extension.in_(extension_filter))
    missing_ids = [
        record_id
        for (record_id,) in query.with_entities(MultimediaFile.id).all()
    ]
    for offset in range(0, len(missing_ids), 500):
        MultimediaDuplicateReview.query.filter(
            MultimediaDuplicateReview.file_id.in_(
                missing_ids[offset:offset + 500]
            )
        ).delete(synchronize_session=False)
    query.update(
        {'status': 'missing', 'error_message': None},
        synchronize_session=False
    )


def run_index_job(app, job_id: int) -> None:
    """Execute a durable inventory job in its own Flask application context."""
    with app.app_context():
        now = datetime.utcnow()
        claimed = MultimediaIndexJob.query.filter_by(
            id=job_id,
            status='pending'
        ).update({
            'status': 'running',
            'started_at': now,
            'updated_at': now,
            'lease_expires_at': now + timedelta(seconds=LEASE_SECONDS),
        }, synchronize_session=False)
        db.session.commit()
        if not claimed:
            return

        job = MultimediaIndexJob.query.get(job_id)
        root = Path(job.root_path)
        scan_token = job.scan_token
        verification_job_id = job.id if job.force_rehash else None
        job.worker_pid = os.getpid()
        job.phase = 'preparing'
        job.current_item = None
        job.heartbeat_at = now
        job.checkpoint_at = now
        db.session.commit()
        record_worker_event('inventory', job_id, 'started', 'preparing')
        last_heartbeat = time.monotonic()

        def require_lease() -> MultimediaIndexJob:
            current_job = MultimediaIndexJob.query.get(job_id)
            if (
                current_job is None
                or current_job.status != 'running'
                or current_job.scan_token != scan_token
            ):
                raise WorkerLeaseLost('El trabajo fue reclamado por otro proceso.')
            return current_job

        def renew_if_needed(force: bool = False) -> None:
            nonlocal last_heartbeat
            if force or time.monotonic() - last_heartbeat >= HEARTBEAT_INTERVAL:
                _renew_lease(job_id, scan_token)
                last_heartbeat = time.monotonic()

        try:
            current_job = require_lease()
            manifest = _validate_discovery_manifest(
                root,
                current_job.discovery_root_id,
                current_job.discovery_generation,
                current_job.discovery_folder_id,
                require_active=False,
            )
            _validate_root(root)
            source = manifest['source']
            extension_types = manifest['extension_types']
            media_extensions = tuple(
                extension for extension, media_type in extension_types.items()
                if media_type
            )
            current_job.files_found = manifest['files_found']
            current_job.files_processed = 0
            current_job.files_skipped = 0
            current_job.files_with_errors = 0
            current_job.directories_scanned = len(source['folders'])
            current_job.directories_with_errors = 0
            current_job.last_path = None
            current_job.phase = 'reading_manifest'
            current_job.heartbeat_at = datetime.utcnow()
            current_job.checkpoint_at = current_job.heartbeat_at
            db.session.commit()
            record_worker_event(
                'inventory',
                job_id,
                'phase',
                'reading_manifest',
                message='Procesando el manifiesto del descubrimiento.',
            )

            for discovered_file in _iter_discovered_files(
                current_job.discovery_root_id,
                current_job.discovery_generation,
                manifest['folder_ids'],
                extensions=media_extensions,
            ):
                current_job = require_lease()
                file_path = Path(discovered_file.path)
                media_type = extension_types.get(
                    discovered_file.extension.lower()
                )
                if not media_type:
                    continue
                current_job.current_item = normalize_path(file_path)
                current_job.phase = 'indexing_file'
                current_job.heartbeat_at = datetime.utcnow()
                db.session.commit()
                if current_job.files_found == 1 or current_job.files_found % 25 == 0:
                    record_worker_event(
                        'inventory',
                        job_id,
                        'item_started',
                        'indexing_file',
                        item=current_job.current_item,
                    )
                try:
                    _validate_manifest_file_path(file_path, root)
                    result = _index_file(
                        file_path,
                        media_type,
                        scan_token,
                        lambda: renew_if_needed(force=True),
                        verification_job_id=verification_job_id,
                        manifest_record=discovered_file,
                    )
                    if result == 'skipped':
                        current_job.files_skipped += 1
                    else:
                        current_job.files_processed += 1
                except FileNotFoundError as exc:
                    require_lease()
                    _file_error_record(file_path, media_type, scan_token, exc)
                    current_job.files_with_errors += 1
                    current_job.error_message = (
                        'No se pudo acceder a un archivo del manifiesto: '
                        + str(exc)
                    )[:4000]
                    app.logger.warning(
                        'No se pudo acceder a un archivo del manifiesto %s: %s',
                        file_path,
                        exc,
                    )
                    record_worker_event(
                        'inventory',
                        job_id,
                        'item_error',
                        'indexing_file',
                        item=normalize_path(file_path),
                        message='Archivo no disponible: {}'.format(str(exc)[:900]),
                    )
                except PermissionError as exc:
                    require_lease()
                    _file_error_record(file_path, media_type, scan_token, exc)
                    current_job.files_with_errors += 1
                    current_job.error_message = (
                        'No hay permisos para leer un archivo del manifiesto: '
                        + str(exc)
                    )[:4000]
                    app.logger.warning(
                        'No se pudo acceder al archivo %s: %s',
                        file_path,
                        exc,
                    )
                    record_worker_event(
                        'inventory',
                        job_id,
                        'item_error',
                        'indexing_file',
                        item=normalize_path(file_path),
                        message='Error de acceso: {}'.format(str(exc)[:900]),
                    )
                except OSError as exc:
                    require_lease()
                    _file_error_record(file_path, media_type, scan_token, exc)
                    current_job.files_with_errors += 1
                    current_job.error_message = (
                        'No se pudo leer un archivo del manifiesto: ' + str(exc)
                    )[:4000]
                    app.logger.warning(
                        'No se pudo leer el archivo %s: %s',
                        file_path,
                        exc,
                    )
                    record_worker_event(
                        'inventory',
                        job_id,
                        'item_error',
                        'indexing_file',
                        item=normalize_path(file_path),
                        message='Error de lectura o conectividad: {}'.format(
                            str(exc)[:850]
                        ),
                    )

                current_job = require_lease()
                current_job.last_path = normalize_path(file_path)
                current_job.current_item = None
                current_job.phase = 'checkpoint'
                current_job.updated_at = datetime.utcnow()
                current_job.heartbeat_at = current_job.updated_at
                current_job.checkpoint_at = current_job.updated_at
                current_job.lease_expires_at = (
                    current_job.updated_at + timedelta(seconds=LEASE_SECONDS)
                )
                db.session.commit()
                if current_job.files_found == 1 or current_job.files_found % 25 == 0:
                    record_worker_event(
                        'inventory',
                        job_id,
                        'checkpoint',
                        'checkpoint',
                        item=current_job.last_path,
                        message='{} elementos revisados'.format(
                            current_job.files_processed + current_job.files_skipped
                        ),
                    )
                last_heartbeat = time.monotonic()

            current_job = require_lease()
            current_job.phase = 'finalizing'
            current_job.current_item = None
            current_job.heartbeat_at = datetime.utcnow()
            db.session.commit()
            record_worker_event('inventory', job_id, 'phase', 'finalizing')
            if (
                source['root'].active_generation == current_job.discovery_generation
                and current_job.files_with_errors == 0
                and current_job.files_processed + current_job.files_skipped
                == current_job.files_found
            ):
                _mark_missing(
                    current_job.root_path,
                    scan_token,
                    allowed_directories=source['paths'],
                    allowed_extensions=media_extensions,
                    confirmed_at=source['job'].finished_at,
                )

            current_job = require_lease()
            has_errors = bool(
                current_job.files_with_errors
                or current_job.directories_with_errors
            )
            current_job.status = 'completed_with_errors' if has_errors else 'completed'
            current_job.active_lock = None
            current_job.lease_expires_at = None
            current_job.finished_at = datetime.utcnow()
            current_job.updated_at = current_job.finished_at
            current_job.phase = 'completed'
            current_job.current_item = None
            current_job.checkpoint_at = current_job.finished_at
            current_job.heartbeat_at = current_job.finished_at
            current_job.worker_pid = None
            release_operation_lock(scan_token)
            db.session.commit()
            record_worker_event('inventory', job_id, 'completed', 'completed')
        except WorkerLeaseLost as exc:
            db.session.rollback()
            app.logger.info(
                'Se detuvo el trabajador del inventario %s: %s',
                job_id,
                exc
            )
        except Exception as exc:
            record_worker_event(
                'inventory',
                job_id,
                'error',
                'worker_exception',
                message=traceback.format_exc()[-12000:],
            )
            db.session.rollback()
            app.logger.exception('Error ejecutando el trabajo de inventario %s', job_id)
            failed_job = MultimediaIndexJob.query.get(job_id)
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
                failed_job.phase = 'failed'
                failed_job.heartbeat_at = failed_job.finished_at
                failed_job.worker_pid = None
                failed_job.error_message = str(exc)[:4000]
                release_operation_lock(scan_token)
                db.session.commit()
                record_worker_event(
                    'inventory',
                    job_id,
                    'error',
                    failed_job.phase,
                    item=failed_job.current_item,
                    message=failed_job.error_message,
                )


def get_duplicate_groups(
    limit: int = 100,
    root_path: Optional[str] = None,
    include_paths: bool = True,
    allowed_directories: Optional[Iterable[str]] = None,
) -> list:
    """Return exact duplicate groups identified by equal SHA-256 digests."""
    query = db.session.query(
        MultimediaFile.sha256,
        func.count(MultimediaFile.id).label('file_count')
    ).filter(
        MultimediaFile.status == 'indexed',
        valid_sha256_condition(),
    )
    if allowed_directories is not None:
        folder_scope = MultimediaFile.folder_path.in_(
            list(allowed_directories)
        )
        query = query.filter(folder_scope)
    elif root_path is not None:
        prefix = root_path.rstrip(os.sep) + os.sep
        query = query.filter(or_(
            MultimediaFile.folder_path == root_path,
            and_(
                MultimediaFile.folder_path >= prefix,
                MultimediaFile.folder_path < prefix + '\uffff',
            ),
        ))
    groups = (
        query
        .group_by(MultimediaFile.sha256)
        .having(func.count(MultimediaFile.id) > 1)
        .order_by(MultimediaFile.sha256)
        .limit(limit)
        .all()
    )
    results = []
    for digest, count in groups:
        files_query = MultimediaFile.query.filter_by(
            sha256=digest,
            status='indexed'
        )
        if allowed_directories is not None:
            files_query = files_query.filter(
                MultimediaFile.folder_path.in_(list(allowed_directories))
            )
        elif root_path is not None:
            files_query = files_query.filter(or_(
                MultimediaFile.folder_path == root_path,
                and_(
                    MultimediaFile.folder_path >= prefix,
                    MultimediaFile.folder_path < prefix + '\uffff',
                ),
            ))
        files = files_query.order_by(MultimediaFile.path).all()
        results.append({
            'sha256': digest,
            'file_count': count,
            'files': [{
                **({'path': file.path} if include_paths else {}),
                'filename': file.filename,
                'size_bytes': file.size_bytes,
                'media_type': file.media_type,
            } for file in files]
        })
    return results


def start_index_thread(app, job_id: int) -> None:
    with _worker_registry_lock:
        if job_id in _active_worker_ids:
            return
        _active_worker_ids.add(job_id)

    def run_registered_worker():
        try:
            run_index_job(app, job_id)
        finally:
            with _worker_registry_lock:
                _active_worker_ids.discard(job_id)
        from app.services.multimedia_automatic_sha import recover_automatic_sha
        with app.app_context():
            recover_automatic_sha(app)

    worker = threading.Thread(
        target=run_registered_worker,
        name='multimedia-index-{}'.format(job_id),
        daemon=True
    )
    try:
        worker.start()
    except Exception:
        with _worker_registry_lock:
            _active_worker_ids.discard(job_id)
        raise
