"""Incremental, read-only inventory of registered multimedia files."""
from __future__ import annotations

import hashlib
import logging
import os
import threading
import time
import uuid
from datetime import datetime, timedelta
from pathlib import Path
from typing import Callable, Dict, Iterable, Optional, Tuple

import rawpy
from PIL import Image, UnidentifiedImageError
from sqlalchemy import and_, func, or_
from sqlalchemy.exc import IntegrityError

from app import db
from app.models.database import FileType
from app.models.multimedia import (
    MultimediaDuplicateReview,
    MultimediaFile,
    MultimediaIndexJob,
)
from app.services.multimedia_operation_lock import (
    acquire_operation_lock,
    release_operation_lock,
)
from app.services.media_metadata import read_image_metadata

HASH_BLOCK_SIZE = 1024 * 1024
LEASE_SECONDS = 300
HEARTBEAT_INTERVAL = 30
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


def _is_link_or_junction(path: Path) -> bool:
    is_junction = getattr(path, 'is_junction', None)
    return path.is_symlink() or bool(is_junction and is_junction())


def _iter_files(
    root: Path,
    extension_types: Dict[str, str],
    on_walk_error: Callable[[OSError], None],
    on_directory: Callable[[], None]
) -> Iterable[Tuple[Path, str]]:
    """Walk without following any symbolic-link directory or file."""
    root_path = root.resolve(strict=True)
    canonical_root = os.path.normcase(os.path.normpath(str(root_path)))
    for current, directories, filenames in os.walk(
        str(root),
        topdown=True,
        followlinks=False,
        onerror=on_walk_error
    ):
        current_path = Path(current)
        on_directory()
        directories[:] = sorted(
            name for name in directories
            if not _is_link_or_junction(current_path / name)
        )
        for filename in sorted(filenames):
            file_path = current_path / filename
            if _is_link_or_junction(file_path):
                continue
            try:
                resolved_file = file_path.resolve(strict=True)
                common = os.path.normcase(os.path.commonpath((
                    canonical_root,
                    os.path.normpath(str(resolved_file)),
                )))
                if common != canonical_root:
                    on_walk_error(PermissionError(
                        'Se omitió una ruta que escapa de la carpeta seleccionada.'
                    ))
                    continue
            except (OSError, ValueError) as exc:
                on_walk_error(exc if isinstance(exc, OSError) else OSError(str(exc)))
                continue
            media_type = extension_types.get(file_path.suffix.lower())
            if media_type:
                yield file_path, media_type


def _job_payload(job: MultimediaIndexJob) -> dict:
    def serialize(value):
        return value.isoformat() if value else None

    return {
        'id': job.id,
        'root_path': job.root_path,
        'status': job.status,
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
    }


def get_index_job(job_id: int) -> Optional[dict]:
    recover_expired_index_jobs()
    job = MultimediaIndexJob.query.get(job_id)
    if job is None:
        return None
    return _job_payload(job)


def recover_expired_index_jobs() -> int:
    """Release only jobs whose durable worker lease has expired."""
    now = datetime.utcnow()
    query = MultimediaIndexJob.query.filter(
        MultimediaIndexJob.status.in_(('pending', 'running')),
        MultimediaIndexJob.lease_expires_at.isnot(None),
        MultimediaIndexJob.lease_expires_at <= now,
    )
    with _worker_registry_lock:
        active_worker_ids = tuple(_active_worker_ids)
    if active_worker_ids:
        query = query.filter(~MultimediaIndexJob.id.in_(active_worker_ids))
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


def create_index_job(
    root: Path,
    force_rehash: bool = False,
    operation_root: Optional[Path] = None,
) -> MultimediaIndexJob:
    recover_expired_index_jobs()
    canonical_root = normalize_path(root)
    now = datetime.utcnow()
    job = MultimediaIndexJob(
        root_path=canonical_root,
        active_lock='inventory',
        status='pending',
        scan_token=str(uuid.uuid4()),
        force_rehash=force_rehash,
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
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        raise RuntimeError('Ya hay una indexación activa para esta carpeta.')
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
    except IntegrityError:
        db.session.rollback()
        raise RuntimeError('Ya hay una indexación activa para esta carpeta.')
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
    job.updated_at = now
    db.session.commit()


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
    force_rehash: bool = False
) -> str:
    canonical_path = normalize_path(file_path)
    folder_path = normalize_path(file_path.parent)
    initial_stat = file_path.stat()
    now = datetime.utcnow()
    existing = MultimediaFile.query.filter_by(path=canonical_path).first()

    if (
        existing
        and not force_rehash
        and existing.size_bytes == initial_stat.st_size
        and existing.mtime_ns == initial_stat.st_mtime_ns
        and existing.sha256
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
        MultimediaDuplicateReview.query.filter_by(file_id=existing.id).delete(
            synchronize_session=False
        )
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
    existing.status = 'indexed'
    existing.error_message = None
    return 'processed'


def _mark_missing(root_path: str, scan_token: str) -> None:
    separator = os.sep
    prefix = root_path.rstrip(separator) + separator
    in_root = or_(
        MultimediaFile.folder_path == root_path,
        and_(
            MultimediaFile.folder_path >= prefix,
            MultimediaFile.folder_path < prefix + '\uffff'
        )
    )
    unseen = or_(
        MultimediaFile.last_seen_token.is_(None),
        MultimediaFile.last_seen_token != scan_token
    )
    missing_ids = db.session.query(MultimediaFile.id).filter(
        in_root,
        unseen,
    ).all()
    if missing_ids:
        MultimediaDuplicateReview.query.filter(
            MultimediaDuplicateReview.file_id.in_(
                [record_id for (record_id,) in missing_ids]
            )
        ).delete(synchronize_session=False)
    MultimediaFile.query.filter(in_root, unseen).update(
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
        force_rehash = job.force_rehash
        traversal_errors = []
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

        def on_walk_error(error: OSError) -> None:
            current_job = require_lease()
            traversal_errors.append(error)
            app.logger.warning(
                'Error recorriendo un directorio de %s: %s',
                root,
                error
            )
            current_job.directories_with_errors += 1
            current_job.error_message = str(error)[:4000]
            current_job.updated_at = datetime.utcnow()
            current_job.lease_expires_at = (
                current_job.updated_at + timedelta(seconds=LEASE_SECONDS)
            )
            db.session.commit()

        try:
            require_lease()
            _validate_root(root)
            extension_types = _media_extensions()

            def on_directory() -> None:
                current_job = require_lease()
                current_job.directories_scanned += 1
                renew_if_needed()

            for file_path, media_type in _iter_files(
                root, extension_types, on_walk_error, on_directory
            ):
                current_job = require_lease()
                current_job.files_found += 1
                current_job.last_path = normalize_path(file_path)
                try:
                    result = _index_file(
                        file_path,
                        media_type,
                        scan_token,
                        lambda: renew_if_needed(force=True),
                        force_rehash=force_rehash,
                    )
                    if result == 'skipped':
                        current_job.files_skipped += 1
                    else:
                        current_job.files_processed += 1
                except OSError as exc:
                    require_lease()
                    _file_error_record(file_path, media_type, scan_token, exc)
                    current_job.files_with_errors += 1
                    current_job.error_message = str(exc)[:4000]
                    app.logger.warning('No se pudo indexar %s: %s', file_path, exc)

                current_job = require_lease()
                current_job.updated_at = datetime.utcnow()
                current_job.lease_expires_at = (
                    current_job.updated_at + timedelta(seconds=LEASE_SECONDS)
                )
                db.session.commit()
                last_heartbeat = time.monotonic()

            current_job = require_lease()
            if not traversal_errors:
                _mark_missing(current_job.root_path, scan_token)

            current_job = require_lease()
            has_errors = bool(
                traversal_errors
                or current_job.files_with_errors
                or current_job.directories_with_errors
            )
            current_job.status = 'completed_with_errors' if has_errors else 'completed'
            current_job.active_lock = None
            current_job.lease_expires_at = None
            current_job.finished_at = datetime.utcnow()
            current_job.updated_at = current_job.finished_at
            release_operation_lock(scan_token)
            db.session.commit()
        except WorkerLeaseLost as exc:
            db.session.rollback()
            app.logger.info(
                'Se detuvo el trabajador del inventario %s: %s',
                job_id,
                exc
            )
        except Exception as exc:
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
                failed_job.error_message = str(exc)[:4000]
                release_operation_lock(scan_token)
                db.session.commit()


def get_duplicate_groups(
    limit: int = 100,
    root_path: Optional[str] = None,
    include_paths: bool = True,
) -> list:
    """Return exact duplicate groups identified by equal SHA-256 digests."""
    query = db.session.query(
        MultimediaFile.sha256,
        func.count(MultimediaFile.id).label('file_count')
    ).filter(
        MultimediaFile.status == 'indexed',
        valid_sha256_condition(),
    )
    if root_path is not None:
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
        if root_path is not None:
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
