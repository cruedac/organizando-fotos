"""Read-only exact-duplicate browsing and persisted review decisions."""
from __future__ import annotations

import ctypes
import hashlib
import io
import logging
import os
import re
import tempfile
import threading
import time
from datetime import datetime
from pathlib import Path, PureWindowsPath

from PIL import Image, ImageOps, UnidentifiedImageError
from sqlalchemy import and_, case, func, or_

from app import db
from app.models.multimedia import (
    MultimediaDiscoveredFile, MultimediaDuplicateReview, MultimediaFile,
    MultimediaMetadata, MultimediaRoot,
)
from app.services.multimedia_indexer import valid_sha256_condition
from app.services.multimedia_metadata import PROFILE_VERSION

logger = logging.getLogger(__name__)
_SHA256_RE = re.compile(r'^[0-9a-f]{64}$')
_availability_lock = threading.Lock()
_availability = {}
_availability_workers = set()
_AVAILABILITY_TTL = 15
_RAW_EXTENSIONS = {
    '.3fr', '.arw', '.cr2', '.cr3', '.dcr', '.dng', '.erf', '.fff',
    '.iiq', '.kdc', '.mef', '.mos', '.mrw', '.nef', '.nrw', '.orf',
    '.pef', '.raf', '.raw', '.rw2', '.rwl', '.sr2', '.srf', '.x3f',
}


class DuplicateReviewError(ValueError):
    """A submitted duplicate review does not match the current inventory."""


def _configured_roots(config):
    configured = config.get('MULTIMEDIA_ALLOWED_ROOTS', [])
    if isinstance(configured, str):
        configured = [part for part in configured.split(os.pathsep) if part.strip()]
    roots = []
    for value in configured or []:
        path = os.path.normcase(os.path.abspath(os.path.expanduser(str(value))))
        roots.append((path, Path(path)))
    return roots


def _path_is_within(path: str, root: str) -> bool:
    try:
        normalized_path = os.path.normcase(path)
        normalized_root = os.path.normcase(root)
        return os.path.commonpath((normalized_path, normalized_root)) == normalized_root
    except ValueError:
        return False


def _roots_filter(roots):
    conditions = []
    for normalized, _ in roots:
        prefix = normalized.rstrip(os.sep) + os.sep
        conditions.append(or_(
            MultimediaFile.folder_path == normalized,
            and_(
                MultimediaFile.folder_path >= prefix,
                MultimediaFile.folder_path < prefix + '\uffff',
            ),
        ))
    return or_(*conditions) if conditions else None


def _is_network_path(path: str) -> bool:
    windows_path = PureWindowsPath(path)
    if windows_path.drive.startswith('\\\\'):
        return True
    if os.name == 'nt' and windows_path.drive:
        try:
            drive_root = windows_path.drive + '\\'
            return ctypes.windll.kernel32.GetDriveTypeW(drive_root) == 4
        except (AttributeError, OSError):
            return False
    return False


def _location_for(path: str) -> str:
    return 'nas' if _is_network_path(path) else 'local'


def _root_for_path(path: str, roots):
    matching = [
        item for item in roots
        if _path_is_within(path, item[0])
    ]
    return max(matching, key=lambda item: len(item[0])) if matching else (None, None)


def _probe_root(normalized: str, root_path: Path):
    try:
        available = root_path.is_dir()
    except (OSError, ValueError):
        available = False
    with _availability_lock:
        _availability[normalized] = (available, time.monotonic())
        _availability_workers.discard(normalized)


def _root_availability(normalized: str, root_path: Path) -> str:
    now = time.monotonic()
    with _availability_lock:
        cached = _availability.get(normalized)
        if cached and now - cached[1] < _AVAILABILITY_TTL:
            return 'available' if cached[0] else 'unavailable'
        if normalized not in _availability_workers:
            _availability_workers.add(normalized)
            thread = threading.Thread(
                target=_probe_root,
                args=(normalized, root_path),
                name='duplicate-root-probe',
                daemon=True,
            )
            thread.start()
    return 'checking'


def _review_aggregates():
    valid_review = and_(
        MultimediaDuplicateReview.file_id == MultimediaFile.id,
        MultimediaDuplicateReview.sha256 == MultimediaFile.sha256,
        MultimediaDuplicateReview.decision.in_(('keep', 'candidate')),
    )
    query = db.session.query(
        MultimediaFile.sha256.label('digest'),
        func.count(MultimediaFile.id).label('file_count'),
        func.coalesce(func.sum(MultimediaFile.size_bytes), 0).label('total_bytes'),
        func.coalesce(func.max(MultimediaFile.size_bytes), 0).label('largest_file'),
        func.sum(case(
            (MultimediaDuplicateReview.decision.isnot(None), 1),
            else_=0,
        )).label('decided_count'),
        func.sum(case(
            (MultimediaDuplicateReview.decision == 'keep', 1),
            else_=0,
        )).label('keep_count'),
        func.sum(case(
            (MultimediaDuplicateReview.decision == 'candidate', 1),
            else_=0,
        )).label('candidate_count'),
        func.min(MultimediaFile.folder_path).label('first_location'),
    ).outerjoin(MultimediaDuplicateReview, valid_review).filter(
        MultimediaFile.status == 'indexed',
        valid_sha256_condition(),
    )
    return query


def _is_reviewed(group) -> bool:
    return (
        group.decided_count == group.file_count
        and group.keep_count == 1
        and group.candidate_count == group.file_count - 1
    )


def _base_groups(config):
    query = _review_aggregates()
    root_filter = _roots_filter(_configured_roots(config))
    if root_filter is not None:
        query = query.filter(root_filter)
    return query.group_by(MultimediaFile.sha256).having(
        func.count(MultimediaFile.id) > 1
    )


def get_duplicate_review_page(
    config,
    page: int = 1,
    per_page: int = 20,
    sort: str = 'copies',
    order: str = 'desc',
    location: str = 'all',
    review: str = 'all',
    min_copies: int = 2,
    max_copies: int | None = None,
    min_size: int = 0,
    max_size: int | None = None,
) -> dict:
    """Return one page of exact SHA-256 groups, summary metrics and file details."""
    if page < 1 or not 1 <= per_page <= 50:
        raise ValueError('La paginación debe estar entre 1 y 50 elementos.')
    if sort not in ('copies', 'size', 'location', 'review'):
        raise ValueError('El orden solicitado no es válido.')
    if order not in ('asc', 'desc'):
        raise ValueError('El sentido del orden no es válido.')
    if location not in ('all', 'local', 'nas'):
        raise ValueError('El filtro de ubicación no es válido.')
    if review not in ('all', 'pending', 'reviewed'):
        raise ValueError('El filtro de revisión no es válido.')
    if type(min_copies) is not int or min_copies < 2:
        raise ValueError('El mínimo de copias debe ser al menos 2.')
    if max_copies is not None and (
        type(max_copies) is not int or max_copies < min_copies
    ):
        raise ValueError('El máximo de copias debe ser mayor o igual al mínimo.')
    if type(min_size) is not int or min_size < 0:
        raise ValueError('El tamaño mínimo no puede ser negativo.')
    if max_size is not None and (
        type(max_size) is not int or max_size < min_size
    ):
        raise ValueError('El tamaño máximo debe ser mayor o igual al mínimo.')

    roots = _configured_roots(config)
    base = _base_groups(config).subquery()
    summary_query = db.session.query(
        func.count().label('group_count'),
        func.coalesce(func.sum(base.c.file_count), 0).label('file_count'),
        func.coalesce(func.sum(
            base.c.total_bytes - base.c.largest_file
        ), 0).label('recoverable_bytes'),
        func.coalesce(func.sum(case(
            (
                and_(
                    base.c.decided_count == base.c.file_count,
                    base.c.keep_count == 1,
                    base.c.candidate_count == base.c.file_count - 1,
                ),
                1,
            ),
            else_=0,
        )), 0).label('reviewed_count'),
    ).select_from(base).one()

    query = _base_groups(config).having(
        func.count(MultimediaFile.id) >= min_copies
    )
    if max_copies is not None:
        query = query.having(func.count(MultimediaFile.id) <= max_copies)
    group_recoverable_bytes = (
        func.coalesce(func.sum(MultimediaFile.size_bytes), 0)
        - func.coalesce(func.max(MultimediaFile.size_bytes), 0)
    )
    query = query.having(group_recoverable_bytes >= min_size)
    if max_size is not None:
        query = query.having(group_recoverable_bytes <= max_size)
    if review == 'pending':
        query = query.having(or_(
            func.sum(case(
                (MultimediaDuplicateReview.decision.isnot(None), 1),
                else_=0,
            )) != func.count(MultimediaFile.id),
            func.sum(case(
                (MultimediaDuplicateReview.decision == 'keep', 1),
                else_=0,
            )) != 1,
        ))
    elif review == 'reviewed':
        query = query.having(
            func.sum(case(
                (MultimediaDuplicateReview.decision.isnot(None), 1),
                else_=0,
            )) == func.count(MultimediaFile.id),
            func.sum(case(
                (MultimediaDuplicateReview.decision == 'keep', 1),
                else_=0,
            )) == 1,
        )

    if location != 'all':
        location_roots = [
            normalized for normalized, _ in roots
            if _is_network_path(normalized) == (location == 'nas')
        ]
        if not roots:
            location_roots = [] if location == 'nas' else []
        matching_file_filter = _roots_filter([
            (root, Path(root)) for root in location_roots
        ])
        if matching_file_filter is None:
            return {
                'summary': _summary_result(summary_query),
                'groups': [],
                'page': page,
                'per_page': per_page,
                'total': 0,
            }
        matching_digests = db.session.query(
            MultimediaFile.sha256
        ).filter(
            MultimediaFile.status == 'indexed',
            matching_file_filter,
        ).distinct().subquery()
        query = query.having(
            MultimediaFile.sha256.in_(matching_digests.select())
        )

    ordering = {
        'copies': func.count(MultimediaFile.id),
        'size': (
            group_recoverable_bytes
        ),
        'location': func.min(MultimediaFile.folder_path),
        'review': func.sum(case(
            (
                and_(
                    MultimediaDuplicateReview.decision.isnot(None),
                ),
                1,
            ),
            else_=0,
        )),
    }
    ordering_expr = ordering[sort]
    query = query.order_by(
        ordering_expr.asc() if order == 'asc' else ordering_expr.desc(),
        MultimediaFile.sha256.asc(),
    )
    total = query.count()
    aggregates = query.offset((page - 1) * per_page).limit(per_page).all()
    groups = []
    for summary in aggregates:
        is_reviewed = _is_reviewed(summary)
        groups.append({
            'sha256': summary.digest,
            'file_count': summary.file_count,
            'recoverable_bytes': max(
                0,
                int(summary.total_bytes or 0) - int(summary.largest_file or 0),
            ),
            'reviewed': is_reviewed,
            'review_status': 'reviewed' if is_reviewed else 'pending',
            'recommendation': {
                'type': 'equivalent_exact_copies',
                'file_id': None,
                'reason': 'Mismo SHA-256: todas las copias son idénticas; no se elige una automáticamente.',
            },
        })
    return {
        'summary': {
            'group_count': int(summary_query.group_count or 0),
            'file_count': int(summary_query.file_count or 0),
            'pending_groups': max(
                0,
                int(summary_query.group_count or 0)
                - int(summary_query.reviewed_count or 0),
            ),
            'reviewed_groups': int(summary_query.reviewed_count or 0),
            'recoverable_bytes': int(summary_query.recoverable_bytes or 0),
        },
        'groups': groups,
        'page': page,
        'per_page': per_page,
        'total': total,
    }


def get_duplicate_group_files(
    config,
    digest: str,
    page: int = 1,
    per_page: int = 24,
) -> dict:
    if not isinstance(digest, str) or not _SHA256_RE.fullmatch(digest):
        raise DuplicateReviewError('El SHA-256 del grupo no es válido.')
    if page < 1 or not 1 <= per_page <= 50:
        raise DuplicateReviewError('La paginación de archivos debe estar entre 1 y 50.')

    roots = _configured_roots(config)
    group = _base_groups(config).filter(
        MultimediaFile.sha256 == digest
    ).first()
    if group is None:
        raise DuplicateReviewError('El grupo ya no está disponible en el inventario.')

    query = db.session.query(
        MultimediaFile,
        MultimediaDuplicateReview.decision,
        MultimediaDuplicateReview.updated_at,
    ).outerjoin(
        MultimediaDuplicateReview,
        and_(
            MultimediaDuplicateReview.file_id == MultimediaFile.id,
            MultimediaDuplicateReview.sha256 == MultimediaFile.sha256,
        ),
    ).filter(
        MultimediaFile.sha256 == digest,
        MultimediaFile.status == 'indexed',
    )
    root_filter = _roots_filter(roots)
    if root_filter is not None:
        query = query.filter(root_filter)
    total = query.count()
    entry = MultimediaDiscoveredFile
    metadata = MultimediaMetadata
    # All three tables persist normalized paths. Keep the optional join one-to-one
    # even when several active root manifests cover the same path.
    manifest_conflict = db.session.query(entry.id).join(
        MultimediaRoot,
        and_(
            MultimediaRoot.id == entry.root_id,
            MultimediaRoot.active_generation == entry.discovery_generation,
        ),
    ).filter(
        entry.path == MultimediaFile.path,
        or_(
            entry.stat_error.isnot(None),
            entry.size_bytes.is_distinct_from(MultimediaFile.size_bytes),
            entry.mtime_ns.is_distinct_from(MultimediaFile.mtime_ns),
        ),
    ).exists()
    rows = query.add_columns(
        metadata.width, metadata.height, metadata.captured_at,
    ).outerjoin(
        metadata,
        and_(
            metadata.path == MultimediaFile.path,
            metadata.origin == 'embedded',
            metadata.status == 'processed',
            metadata.profile_version == PROFILE_VERSION,
            metadata.size_bytes == MultimediaFile.size_bytes,
            metadata.mtime_ns == MultimediaFile.mtime_ns,
            or_(metadata.sha256.is_(None), metadata.sha256 == MultimediaFile.sha256),
            ~manifest_conflict,
        ),
    ).order_by(
        MultimediaFile.path
    ).offset((page - 1) * per_page).limit(per_page).all()

    files = []
    for record, decision, decision_updated_at, width, height, captured_at in rows:
        root, root_path = _root_for_path(record.path, roots)
        if roots and root is None:
            continue
        location_kind = _location_for(record.path)
        root_label = (
            root_path.name or root_path.anchor or 'Ubicación registrada'
            if root_path else Path(record.path).anchor or 'Ubicación registrada'
        )
        files.append({
            'id': record.id,
            'filename': record.filename,
            'path': record.path,
            'source': root_label,
            'location': location_kind,
            'location_label': 'NAS / red' if location_kind == 'nas' else 'Disco local',
            'extension': record.extension,
            'media_type': record.media_type,
            'size_bytes': record.size_bytes,
            'width': width,
            'height': height,
            'captured_at': captured_at.isoformat() if captured_at else None,
            'modified_at': datetime.fromtimestamp(
                record.mtime_ns / 1_000_000_000
            ).isoformat() if record.mtime_ns is not None else None,
            'availability': (
                _root_availability(root, root_path)
                if root_path is not None
                else 'available'
            ),
            'decision': decision if decision in ('keep', 'candidate') else 'undecided',
            'decision_updated_at': (
                decision_updated_at.isoformat()
                if decision in ('keep', 'candidate') and decision_updated_at
                else None
            ),
            'sha256': record.sha256,
        })
    return {
        'sha256': digest,
        'file_count': group.file_count,
        'reviewed': _is_reviewed(group),
        'review_status': 'reviewed' if _is_reviewed(group) else 'pending',
        'page': page,
        'per_page': per_page,
        'total': total,
        'files': files,
    }


def _summary_result(summary_query):
    return {
        'group_count': int(summary_query.group_count or 0),
        'file_count': int(summary_query.file_count or 0),
        'pending_groups': max(
            0,
            int(summary_query.group_count or 0)
            - int(summary_query.reviewed_count or 0),
        ),
        'reviewed_groups': int(summary_query.reviewed_count or 0),
        'recoverable_bytes': int(summary_query.recoverable_bytes or 0),
    }


def save_file_decision(config, digest: str, file_id: int, state: str) -> dict:
    if not isinstance(digest, str) or not _SHA256_RE.fullmatch(digest):
        raise DuplicateReviewError('El SHA-256 del grupo no es válido.')
    if type(file_id) is not int or state not in ('undecided', 'keep', 'candidate'):
        raise DuplicateReviewError('El identificador o estado de revisión no es válido.')
    roots = _configured_roots(config)
    query = MultimediaFile.query.filter_by(sha256=digest, status='indexed')
    root_filter = _roots_filter(roots)
    if root_filter is not None:
        query = query.filter(root_filter)
    files = query.order_by(MultimediaFile.id).all()
    if len(files) < 2:
        raise DuplicateReviewError('El grupo ya no está disponible en el inventario.')
    if file_id not in {item.id for item in files}:
        raise DuplicateReviewError('El archivo no pertenece al grupo indicado.')

    file_ids = [item.id for item in files]
    rows = MultimediaDuplicateReview.query.filter(
        MultimediaDuplicateReview.file_id.in_(file_ids),
    ).all()
    current = {row.file_id: row for row in rows}
    existing_states = {
        existing_id: row.decision
        for existing_id, row in current.items()
        if row.sha256 == digest
    }
    if state == 'candidate' and not any(
        value == 'keep' and existing_id != file_id
        for existing_id, value in existing_states.items()
    ):
        raise DuplicateReviewError(
            'Debe seleccionarse una copia para conservar antes de marcar candidatas.'
        )
    if (
        state == 'undecided'
        and existing_states.get(file_id) == 'keep'
        and any(value == 'candidate' for value in existing_states.values())
    ):
        raise DuplicateReviewError(
            'Mantén una copia elegida antes de retirar la última decisión de conservación.'
        )

    try:
        if state == 'keep':
            for existing_id, row in current.items():
                if existing_id != file_id and row.decision == 'keep':
                    db.session.delete(row)
                    existing_states.pop(existing_id, None)

        row = current.get(file_id)
        if state == 'undecided':
            if row is not None:
                db.session.delete(row)
            existing_states.pop(file_id, None)
        elif row is None:
            db.session.add(MultimediaDuplicateReview(
                file_id=file_id,
                sha256=digest,
                decision=state,
                updated_at=datetime.utcnow(),
            ))
            existing_states[file_id] = state
        else:
            row.sha256 = digest
            row.decision = state
            row.updated_at = datetime.utcnow()
            existing_states[file_id] = state
        db.session.commit()
    except Exception:
        db.session.rollback()
        raise
    keep_count = list(existing_states.values()).count('keep')
    candidate_count = list(existing_states.values()).count('candidate')
    return {
        'saved': True,
        'reviewed': keep_count == 1 and candidate_count == len(files) - 1,
    }


def get_thumbnail_path(config, file_id: int) -> Path:
    record = MultimediaFile.query.filter_by(id=file_id, status='indexed').first()
    if record is None:
        raise FileNotFoundError('El archivo no está disponible en el inventario.')
    roots = _configured_roots(config)
    root, root_path = _root_for_path(record.path, roots)
    if roots and root is None:
        raise PermissionError('El archivo está fuera de las ubicaciones autorizadas.')
    if root_path is None:
        root_path = Path(record.path).anchor and Path(Path(record.path).anchor)
        if not root_path:
            raise PermissionError('No se pudo validar la ubicación del archivo.')
        root = os.path.normcase(os.path.abspath(str(root_path)))

    source = Path(record.path)
    root_junction_check = getattr(root_path, 'is_junction', None)
    if root_path.is_symlink() or bool(
        root_junction_check and root_junction_check()
    ):
        raise PermissionError('No se permiten enlaces simbólicos ni junctions.')
    try:
        resolved_root = root_path.resolve(strict=True)
        resolved_source = source.resolve(strict=True)
    except FileNotFoundError as exc:
        raise FileNotFoundError('El original ya no está disponible.') from exc
    if not _path_is_within(str(resolved_source), str(resolved_root)):
        raise PermissionError('El archivo escapa de su ubicación autorizada.')
    junction_check = getattr(source, 'is_junction', None)
    if source.is_symlink() or bool(junction_check and junction_check()):
        raise PermissionError('No se permiten enlaces simbólicos ni junctions.')
    relative_parts = source.relative_to(root_path).parts
    current = root_path
    for part in relative_parts:
        current = current / part
        junction_check = getattr(current, 'is_junction', None)
        if current.is_symlink() or bool(junction_check and junction_check()):
            raise PermissionError('No se permiten enlaces simbólicos ni junctions.')
    current_stat = source.stat()
    if (
        record.size_bytes is not None
        and current_stat.st_size != record.size_bytes
    ) or (
        record.mtime_ns is not None
        and current_stat.st_mtime_ns != record.mtime_ns
    ):
        raise FileNotFoundError('El original cambió desde su última indexación.')
    if source.suffix.lower() in {'.mp4', '.avi', '.mov', '.wmv', '.flv', '.mkv'}:
        raise ValueError('No se generan miniaturas para vídeos en esta fase.')

    cache_dir = Path(config.get(
        'MULTIMEDIA_THUMBNAIL_CACHE_DIR',
        Path(config.get('BASEDIR', Path.cwd())) / 'data' / 'thumbnails',
    ))
    cache_dir.mkdir(parents=True, exist_ok=True)
    signature = '{}:{}:{}:{}:{}'.format(
        record.id,
        record.path,
        record.sha256,
        current_stat.st_size,
        current_stat.st_mtime_ns,
    )
    cache_name = hashlib.sha256(signature.encode('utf-8')).hexdigest() + '.jpg'
    cached = cache_dir / cache_name
    if cached.is_file():
        return cached

    try:
        if source.suffix.lower() in _RAW_EXTENSIONS:
            import rawpy

            with rawpy.imread(str(source)) as raw_image:
                raw_thumbnail = raw_image.extract_thumb()
            if raw_thumbnail.format == rawpy.ThumbFormat.JPEG:
                with Image.open(io.BytesIO(raw_thumbnail.data)) as image:
                    preview = image.copy()
            elif raw_thumbnail.format == rawpy.ThumbFormat.BITMAP:
                preview = Image.fromarray(raw_thumbnail.data)
            else:
                raise ValueError('El formato RAW no contiene una miniatura compatible.')
        else:
            with Image.open(source) as image:
                preview = ImageOps.exif_transpose(image).copy()
        preview.thumbnail((320, 240))
        if preview.mode not in ('RGB', 'L'):
            preview = preview.convert('RGB')
        elif preview.mode == 'L':
            preview = preview.convert('RGB')
        try:
            temporary_name = None
            try:
                with tempfile.NamedTemporaryFile(
                    prefix='thumb-',
                    suffix='.jpg',
                    dir=str(cache_dir),
                    delete=False,
                ) as temporary:
                    temporary_name = temporary.name
                preview.save(temporary_name, format='JPEG', quality=82, optimize=True)
                os.replace(temporary_name, cached)
            finally:
                if temporary_name and os.path.exists(temporary_name):
                    os.unlink(temporary_name)
        finally:
            preview.close()
    except (
        OSError,
        ValueError,
        UnidentifiedImageError,
        Image.DecompressionBombError,
    ) as exc:
        logger.info('No se pudo generar miniatura para el registro %s: %s', file_id, exc)
        raise ValueError('El archivo no admite una miniatura o está dañado.') from exc
    except Exception as exc:
        try:
            import rawpy

            is_raw_error = isinstance(exc, rawpy.LibRawError)
        except ImportError:
            is_raw_error = False
        if not is_raw_error:
            raise
        logger.info('No se pudo generar miniatura RAW para el registro %s: %s', file_id, exc)
        raise ValueError('El archivo RAW no admite una miniatura o está dañado.') from exc
    return cached


def recommend_visual_keep(files: list) -> dict:
    """Future visual-only policy; exact SHA-256 groups must not use this ranking."""
    trusted_originals = [
        item for item in files if item.get('trusted_original') is True
    ]
    if len(trusted_originals) == 1:
        return {
            'file_id': trusted_originals[0]['id'],
            'reason': 'trusted_original',
        }
    if len(trusted_originals) > 1:
        return {'file_id': None, 'reason': 'tie'}
    if not files:
        return {'file_id': None, 'reason': 'insufficient_information'}

    def resolution(item):
        width, height = item.get('width'), item.get('height')
        return width * height if isinstance(width, int) and isinstance(height, int) else -1

    resolutions = [resolution(item) for item in files]
    if any(value < 0 for value in resolutions):
        return {'file_id': None, 'reason': 'insufficient_information'}
    best_resolution = max(resolutions)
    resolution_winners = [
        item for item, value in zip(files, resolutions)
        if value == best_resolution
    ]
    if len(resolution_winners) == 1:
        return {'file_id': resolution_winners[0]['id'], 'reason': 'higher_resolution'}

    size_values = [item.get('size_bytes') for item in resolution_winners]
    if any(not isinstance(size, int) or size < 0 for size in size_values):
        return {'file_id': None, 'reason': 'insufficient_information'}
    best_size = max(size_values) if size_values else -1
    size_winners = [
        item for item, size in zip(resolution_winners, size_values)
        if size == best_size
    ]
    if len(size_winners) == 1:
        return {'file_id': size_winners[0]['id'], 'reason': 'larger_size'}
    return {'file_id': None, 'reason': 'tie'}
