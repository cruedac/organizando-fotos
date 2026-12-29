"""Incremental, read-only inventory of registered multimedia files."""
from __future__ import annotations

import hashlib
import logging
import ntpath
import os
import re
import time
from datetime import datetime, timedelta
from pathlib import Path, PureWindowsPath
from typing import Callable, Dict, Iterable, Optional
from uuid import uuid4

from sqlalchemy import and_, case, func, or_, tuple_

from app import db
from app.models.database import FileType
from app.models.multimedia import (
    MultimediaDiscoveredFile,
    MultimediaFile,
    MultimediaIndexJob,
    MultimediaMetadata,
)
from app.services.multimedia_diagnostics import describe_error
from app.services.multimedia_index_jobs import (
    INDEX_LEASE, INDEX_RESUMABLE, begin_index_write,
    create_index_job, finish_index_attempt, index_lock, index_worker_state,
    recover_expired_index_jobs, resume_index_job, validate_index_scope,
)
from app.services.multimedia_worker_process import process_start_identity
from app.services.multimedia_worker_activity import (
    get_worker_events,
    record_worker_event,
)

HASH_BLOCK_SIZE = 1024 * 1024
HEARTBEAT_INTERVAL = 30
MANIFEST_QUERY_BATCH_SIZE = 200
MANIFEST_FOLDER_BATCH_SIZE = 400
_SHA256_RE = re.compile(r'^[0-9a-f]{64}$')
logger = logging.getLogger(__name__)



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
    heartbeat: Optional[Callable[[], None]] = None,
    *,
    expected_stat: Optional[os.stat_result] = None,
) -> str:
    """Hash a file in bounded blocks, optionally renewing the job lease."""
    digest = hashlib.sha256()
    last_heartbeat = time.monotonic()
    bytes_read = 0
    with file_path.open('rb') as source:
        initial_stat = os.fstat(source.fileno())
        if (
            expected_stat is not None
            and _stat_signature(initial_stat) != _stat_signature(expected_stat)
        ):
            raise FileChangedDuringIndexError(
                'El archivo cambi? antes de calcular su hash.'
            )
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
    ):
        raise FileChangedDuringIndexError(
            'El archivo cambió o fue sustituido mientras se calculaba su hash.'
        )
    return digest.hexdigest()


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
            for record in batch:
                db.session.expunge(record)
            db.session.rollback()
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
    poll=None,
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
        if poll and manifest_count % MANIFEST_QUERY_BATCH_SIZE == 0:
            poll()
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
        normalize_name = ntpath.normcase if windows_path else os.path.normcase
        expected_relative = _manifest_relative_path(
            record.path,
            source['root'].root_path,
        )
        if (
            _manifest_path(parent_path) != _manifest_path(folder.path)
            or normalize_name(basename) != normalize_name(record.filename)
            or normalize_name(record.relative_path.replace('\\', '/')) != normalize_name(expected_relative)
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

    worker_alive = index_worker_state(job)
    display_status = job.status
    if job.status in ('running', 'stopping') or (job.status == 'pending' and job.worker_pid is not None):
        if worker_alive is None:
            display_status = 'identity_unverified'
        elif not worker_alive:
            display_status = 'worker_lost'
        elif job.status == 'running' and job.lease_expires_at and job.lease_expires_at < datetime.utcnow():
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
        'resumable': job.status in INDEX_RESUMABLE,
        'stoppable': job.status in ('pending', 'running'),
    }


def get_index_job(job_id: int) -> Optional[dict]:
    job = db.session.get(MultimediaIndexJob, job_id)
    return _job_payload(job) if job is not None else None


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
    before_write: Optional[Callable[[], None]] = None,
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
        if before_write is not None:
            before_write()
        existing.folder_path = folder_path
        existing.filename = file_path.name
        existing.extension = file_path.suffix.lower()
        existing.media_type = media_type
        existing.last_seen_at = now
        existing.last_seen_token = scan_token
        existing.status = 'indexed'
        existing.error_message = None
        return 'skipped'

    if before_write is not None:
        db.session.rollback()
    digest = calculate_sha256(file_path, heartbeat, expected_stat=initial_stat)
    if before_write is not None:
        before_write()
        existing = MultimediaFile.query.filter_by(path=canonical_path).first()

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
    # Reviews are bound to their digest. A different digest leaves the old
    # decision inactive, without destroying it if the original returns.
    identity_changed = existing.id is not None and existing.sha256 != digest
    if identity_changed:
        existing.last_verified_job_id = None
        existing.visual_phash = None
        existing.visual_dhash = None
        existing.visual_algorithm_version = None
        existing.visual_status = None
        existing.visual_analyzed_at = None
        existing.visual_signature = None
        existing.visual_error = None
    elif existing.visual_status == 'indexed' and existing.visual_signature:
        from app.services.visual_hashing import signature_token
        existing.visual_signature = signature_token(initial_stat)
    metadata_changed = or_(
        MultimediaMetadata.size_bytes != initial_stat.st_size,
        MultimediaMetadata.mtime_ns != initial_stat.st_mtime_ns,
        and_(MultimediaMetadata.sha256.isnot(None), MultimediaMetadata.sha256 != digest),
    )
    if identity_changed and existing.sha256 and existing.sha256 != digest:
        metadata_changed = True
    MultimediaMetadata.query.filter(
        MultimediaMetadata.path == canonical_path,
        MultimediaMetadata.origin == 'embedded',
        metadata_changed,
    ).update({'status': 'outdated'}, synchronize_session=False)
    if existing.id is not None and existing.status != 'indexed':
        # Only a fresh digest can reactivate an archived EXIF result.
        MultimediaMetadata.query.filter_by(
            path=canonical_path, origin='embedded', status='outdated', sha256=digest,
        ).filter(MultimediaMetadata.error_code.in_(
            ('missing_processed', 'missing_no_metadata'),
        )).update({
            'status': case((MultimediaMetadata.error_code == 'missing_processed', 'processed'),
                           else_='no_metadata'),
            'size_bytes': initial_stat.st_size, 'mtime_ns': initial_stat.st_mtime_ns,
            'error_code': None,
        }, synchronize_session=False)
    existing.size_bytes = initial_stat.st_size
    existing.mtime_ns = initial_stat.st_mtime_ns
    existing.sha256 = digest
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
    query.update(
        {'status': 'missing', 'error_message': None},
        synchronize_session=False
    )


class IndexStopRequested(Exception):
    pass


def _sha_entries(root_id, generation, folder_ids, extensions, cursor):
    """Traverse the immutable manifest in (folder_id, id) order."""
    entry = MultimediaDiscoveredFile
    position = tuple_(entry.folder_id, entry.id)
    folders = sorted(folder_ids)
    for offset in range(0, len(folders), MANIFEST_FOLDER_BATCH_SIZE):
        batch = folders[offset:offset + MANIFEST_FOLDER_BATCH_SIZE]
        if batch[-1] < cursor[0]:
            continue
        while True:
            rows = db.session.query(
                entry.folder_id, entry.id, entry.path, entry.extension, entry.size_bytes, entry.mtime_ns,
                MultimediaFile.id.label('cached_id'),
            ).outerjoin(MultimediaFile, and_(
                MultimediaFile.path == entry.path, MultimediaFile.status == 'indexed',
                MultimediaFile.size_bytes == entry.size_bytes, MultimediaFile.mtime_ns == entry.mtime_ns,
                MultimediaFile.media_type == entry.media_type, valid_sha256_condition(),
            )).filter(
                entry.root_id == root_id, entry.discovery_generation == generation,
                entry.folder_id.in_(batch), entry.extension.in_(extensions), position > cursor,
            ).order_by(entry.folder_id, entry.id).limit(MANIFEST_QUERY_BATCH_SIZE).all()
            db.session.rollback()
            if not rows:
                break
            yield from rows
            cursor = rows[-1].folder_id, rows[-1].id


def _sha_batches(entries, root, verification, poll):
    """Keep contiguous cache hits together without advancing past an unconfirmed file."""
    reused = []
    for entry in entries:
        if verification is None and entry.cached_id is not None:
            poll()
            path = Path(entry.path)
            try:
                _validate_manifest_file_path(path, root)
                info = path.stat()
            except OSError:
                pass  # The single-file path records the error or retries the read.
            else:
                if (info.st_size, info.st_mtime_ns) == (entry.size_bytes, entry.mtime_ns):
                    reused.append(entry)
                    if len(reused) == MANIFEST_QUERY_BATCH_SIZE:
                        yield reused[-1], reused
                        reused = []
                    continue
        if reused:
            yield reused[-1], reused
            reused = []
        yield entry, None
    if reused:
        yield reused[-1], reused


def run_index_job(app, job_id: int, expected_token=None):
    """Execute a verified attempt. A synchronous entry point is retained for fixtures."""
    with app.app_context():
        pid = os.getpid()
        identity = process_start_identity(pid)
        if identity is None:
            return
        if expected_token is None:
            if not app.testing:
                raise RuntimeError('El SHA requiere un intento registrado.')
            begin_index_write()
            fixture = db.session.get(MultimediaIndexJob, job_id)
            if fixture is None or fixture.status != 'pending' or fixture.worker_pid or index_lock(fixture) is None:
                db.session.rollback()
                return
            expected_token = fixture.scan_token
            fixture.worker_pid, fixture.worker_process_started_at = pid, identity
            db.session.commit()

        def owned(states=('running',), expected_cursor=None, *, write=True):
            if write:
                begin_index_write()
            job = db.session.get(MultimediaIndexJob, job_id)
            if (job is None or job.scan_token != expected_token or job.worker_pid != pid
                    or job.worker_process_started_at != identity or index_lock(job) is None):
                raise WorkerLeaseLost()
            try:
                validate_index_scope(job)
            except DiscoveryManifestError as exc:
                raise WorkerLeaseLost() from exc
            if (job.status == 'stopping' or job.cancel_requested_at) and 'stopping' not in states:
                raise IndexStopRequested()
            if job.status not in states:
                raise WorkerLeaseLost()
            if expected_cursor is not None and (job.checkpoint_folder_id or 0, job.checkpoint_file_id or 0) != expected_cursor:
                raise WorkerLeaseLost()
            return job

        def heartbeat(job):
            now = datetime.utcnow()
            job.heartbeat_at = job.updated_at = now
            job.lease_expires_at = now + INDEX_LEASE

        last_poll = time.monotonic()

        def poll():
            nonlocal last_poll
            if time.monotonic() - last_poll < 1:
                return
            try:
                job = owned(write=False)
                due = not job.heartbeat_at or datetime.utcnow() - job.heartbeat_at >= timedelta(
                    seconds=HEARTBEAT_INTERVAL,
                )
            finally:
                db.session.rollback()
            if due:
                job = owned()
                heartbeat(job)
                db.session.commit()
            last_poll = time.monotonic()

        try:
            job = owned(('pending',))
            root = Path(job.root_path)
            scope = job.discovery_root_id, job.discovery_generation, job.discovery_folder_id
            if job.pass_token is None:
                # Historical pending jobs had no separate traversal mark or durable cursor.
                job.pass_token = str(uuid4())
                job.checkpoint_folder_id = job.checkpoint_file_id = None
                job.files_found = job.files_processed = job.files_skipped = job.files_with_errors = 0
                job.last_path = None
            pass_token = job.pass_token
            verification = job.id if job.force_rehash else None
            cursor = job.checkpoint_folder_id or 0, job.checkpoint_file_id or 0
            job.status, job.phase = 'running', 'preparing'
            job.started_at = datetime.utcnow()
            heartbeat(job)
            db.session.commit()
            record_worker_event('inventory', job_id, 'started', 'preparing')

            manifest = _validate_discovery_manifest(root, *scope, poll=poll)
            db.session.rollback()
            _validate_root(root)
            kinds = manifest['extension_types']
            media_extensions = tuple(extension for extension, kind in kinds.items() if kind)
            job = owned(expected_cursor=cursor)
            if job.files_found not in (0, manifest['files_found']):
                raise DiscoveryManifestError('El manifiesto SHA ha cambiado respecto al checkpoint.')
            if cursor != (0, 0):
                entry = db.session.get(MultimediaDiscoveredFile, cursor[1])
                if (entry is None or entry.folder_id != cursor[0] or entry.folder_id not in manifest['folder_ids']
                        or (entry.root_id, entry.discovery_generation) != scope[:2]
                        or entry.extension not in media_extensions):
                    raise DiscoveryManifestError('El checkpoint SHA no pertenece al manifiesto activo.')
            job.files_found = manifest['files_found']
            job.directories_scanned = len(manifest['folder_ids'])
            job.phase = 'reading_manifest'
            heartbeat(job)
            db.session.commit()
            record_worker_event('inventory', job_id, 'phase', 'reading_manifest')
            # The validator's models may expire at a checkpoint. Do not retain them for writes.
            source = manifest['source']
            confirmed_at = source['job'].finished_at
            allowed_directories = tuple(source['paths'])
            db.session.rollback()

            def begin_item_result():
                return owned(expected_cursor=cursor)

            entries = _sha_entries(*scope[:2], manifest['folder_ids'], media_extensions, cursor)
            for entry, reused in _sha_batches(entries, root, verification, poll):
                path = Path(entry.path)
                kind = kinds[entry.extension]
                job = owned(expected_cursor=cursor)
                item_error = None
                if reused:
                    file = MultimediaFile
                    cached = file.query.filter(
                        file.id.in_([row.cached_id for row in reused]),
                        file.status == 'indexed', valid_sha256_condition(),
                    )
                    expected = {(row.cached_id, row.path, row.size_bytes, row.mtime_ns) for row in reused}
                    if set(cached.with_entities(file.id, file.path, file.size_bytes, file.mtime_ns)) != expected:
                        raise DiscoveryManifestError('El inventario cambió al reutilizar los SHA-256.')
                    cached.update({'last_seen_token': pass_token, 'last_seen_at': datetime.utcnow(),
                                   'error_message': None}, synchronize_session=False)
                    job.files_skipped += len(reused)
                else:
                    job.current_item, job.phase = entry.path, 'indexing_file'
                    heartbeat(job)
                    db.session.commit()
                    try:
                        _validate_manifest_file_path(path, root)
                        result = _index_file(path, kind, pass_token, poll, verification, entry,
                                             before_write=begin_item_result)
                        job = db.session.get(MultimediaIndexJob, job_id)
                        if result == 'skipped':
                            job.files_skipped += 1
                        else:
                            job.files_processed += 1
                    except OSError as exc:
                        job = begin_item_result()
                        _file_error_record(path, kind, pass_token, exc)
                        job.files_with_errors += 1
                        item_error = job.error_message = str(exc)[:4000]
                cursor = entry.folder_id, entry.id
                job.checkpoint_folder_id, job.checkpoint_file_id = cursor
                job.last_path, job.current_item, job.phase = entry.path, None, 'checkpoint'
                heartbeat(job)
                job.checkpoint_at = job.heartbeat_at
                confirmed = job.files_processed + job.files_skipped + job.files_with_errors
                db.session.commit()
                if item_error:
                    record_worker_event('inventory', job_id, 'item_error', 'checkpoint',
                                        item=entry.path, message=item_error[:900])
                elif confirmed % 25 == 0:
                    record_worker_event('inventory', job_id, 'checkpoint', 'checkpoint', item=entry.path)

            job = owned(expected_cursor=cursor)
            if job.files_processed + job.files_skipped + job.files_with_errors != job.files_found:
                raise DiscoveryManifestError('El recorrido SHA quedó incompleto.')
            if not job.files_with_errors:
                _mark_missing(normalize_path(root), pass_token,
                              allowed_directories=allowed_directories,
                              allowed_extensions=media_extensions, confirmed_at=confirmed_at)
            status = 'completed_with_errors' if job.files_with_errors else 'completed'
            finish_index_attempt(job, status, 'completed', job.error_message)
            db.session.commit()
            record_worker_event('inventory', job_id, 'completed', 'completed')
        except WorkerLeaseLost:
            db.session.rollback()
        except IndexStopRequested:
            try:
                job = owned(('stopping',))
                finish_index_attempt(job, 'stopped', 'stopped')
                db.session.commit()
                record_worker_event('inventory', job_id, 'stopped', 'stopped')
            except WorkerLeaseLost:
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
                finish_index_attempt(job, 'stopped' if stopped else 'failed',
                                     'stopped' if stopped else 'worker_exception',
                                     None if stopped else message)
                db.session.commit()
                if not stopped:
                    record_worker_event('inventory', job_id, 'error', error['phase'], message=message)
            except WorkerLeaseLost:
                db.session.rollback()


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
