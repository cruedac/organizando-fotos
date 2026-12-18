"""Read-only exact-duplicate browsing and persisted review decisions."""
from __future__ import annotations

import ctypes
import stat
import io
import logging
import os
import re
import tempfile
import threading
import time
from datetime import datetime
from itertools import groupby
from pathlib import Path, PureWindowsPath

from PIL import Image, ImageOps, UnidentifiedImageError
from sqlalchemy import and_, case, func, or_
from sqlalchemy.dialects.sqlite import insert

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


def review_decision_condition():
    return and_(
        MultimediaDuplicateReview.file_id == MultimediaFile.id,
        MultimediaDuplicateReview.sha256 == MultimediaFile.sha256,
        MultimediaDuplicateReview.decision.in_(('keep', 'candidate')),
    )


def exact_indexed_condition():
    return and_(MultimediaFile.status == 'indexed', valid_sha256_condition())


def _review_aggregates():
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
    ).select_from(MultimediaFile).outerjoin(MultimediaDuplicateReview, review_decision_condition())
    return query


def _is_reviewed(group) -> bool:
    return (
        group.decided_count == group.file_count
        and group.keep_count == 1
        and group.candidate_count == group.file_count - 1
    )


def _current_copy():
    """Require a compatible active manifest, even for copies outside the reference."""
    from app.services import multimedia_explorer as explorer

    entry = MultimediaDiscoveredFile
    state = explorer._snapshots().prefix_with('MATERIALIZED')
    # Look up each path by (root, generation, path). A flat join can make
    # SQLite scan the entire manifest once per candidate copy.
    compatible = db.session.query(entry.id).filter(
        explorer._active_entries(entry, state), entry.path == MultimediaFile.path,
        entry.media_type.isnot(None),
        explorer._compatible(entry), ~explorer._conflict(entry, state),
    ).correlate(MultimediaFile, state).exists()
    return db.session.query(state.c.root_id).filter(
        state.c.job_id.isnot(None), compatible,
    ).correlate(MultimediaFile).exists()


def _base_groups(config, reference=None, current=None):
    query = _review_aggregates()
    root_filter = _roots_filter(_configured_roots(config))
    if root_filter is not None:
        query = query.filter(root_filter)
    if reference:
        inside = _roots_filter([(reference, None)])
        # Restrict candidate hashes first, then retain all matching copies.
        candidates = db.session.query(MultimediaFile.sha256).filter(inside).correlate(None)
        # Evaluate status after the selective SHA lookup instead of using the
        # status index to visit every indexed file for a small folder.
        query = query.filter(
            MultimediaFile.sha256.in_(candidates),
            case((exact_indexed_condition(), 1), else_=0) == 1,
            current if current is not None else _current_copy(),
        ).having(
            func.max(case((inside, 1), else_=0)) == 1,
        )
    else:
        query = query.filter(exact_indexed_condition())
    return query.group_by(MultimediaFile.sha256).having(
        func.count(MultimediaFile.id) > 1
    )


def _filtered_groups(config, reference, location, review, min_copies, max_copies, min_size, max_size, current=None):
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
    scoped_groups = _base_groups(config, reference, current)
    query = scoped_groups.having(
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
            return scoped_groups, query.having(False), group_recoverable_bytes
        matching_digests = db.session.query(
            MultimediaFile.sha256
        ).filter(
            MultimediaFile.status == 'indexed',
            matching_file_filter,
        ).distinct().subquery()
        query = query.having(
            MultimediaFile.sha256.in_(matching_digests.select())
        )

    return scoped_groups, query, group_recoverable_bytes


def mark_location_candidates(config, reference, target, **filters):
    if not reference or target not in ('reference', 'other'):
        raise DuplicateReviewError('Selecciona una carpeta de referencia y una ubicación válida.')
    current = _current_copy()
    _, groups, _ = _filtered_groups(config, reference, current=current, **filters)
    file = MultimediaFile
    review = MultimediaDuplicateReview
    copies = db.session.query(file.sha256, file.id, file.folder_path, review.decision).outerjoin(
        review, review_decision_condition()
    ).filter(
        file.sha256.in_(groups.with_entities(file.sha256).correlate(None)),
        exact_indexed_condition(), current,
    )
    allowed = _roots_filter(_configured_roots(config))
    if allowed is not None:
        copies = copies.filter(allowed)
    # A previous digest can still occupy the primary key for this file.
    statement = insert(review)
    statement = statement.on_conflict_do_update(
        index_elements=[review.file_id],
        set_={key: statement.excluded[key] for key in ('sha256', 'decision', 'updated_at')},
        where=review.sha256 != statement.excluded.sha256,
    )
    pending = []
    marked = skipped = kept = 0
    try:
        db.session.connection().exec_driver_sql('BEGIN IMMEDIATE')
        rows = copies.order_by(file.sha256).yield_per(1000)
        for digest, items in groupby(rows, key=lambda row: row.sha256):
            selected, opposite = [], []
            for item in items:
                inside = _path_is_within(item.folder_path, reference)
                (selected if inside == (target == 'reference') else opposite).append(item)
            # Never replace a manual choice or pick arbitrarily between copies.
            available = [item for item in opposite if item.decision != 'candidate']
            chosen = [item for item in available if item.decision == 'keep']
            if (not selected or any(item.decision == 'keep' for item in selected)
                    or len(chosen or available) != 1):
                skipped += 1
                continue
            if not chosen:
                pending.append(dict(file_id=available[0].id, sha256=digest, decision='keep'))
                kept += 1
            for item in selected:
                if not item.decision:
                    pending.append(dict(file_id=item.id, sha256=digest, decision='candidate'))
                    marked += 1
            if len(pending) >= 500:
                db.session.connection().execute(statement, pending)
                pending.clear()
        if pending:
            db.session.connection().execute(statement, pending)
        db.session.commit()
    except Exception:
        db.session.rollback()
        raise
    return {'marked': marked, 'kept': kept, 'skipped': skipped}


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
    reference: str | None = None,
) -> dict:
    """Return one page of exact SHA-256 groups, summary metrics and file details."""
    if page < 1 or not 1 <= per_page <= 50:
        raise ValueError('La paginación debe estar entre 1 y 50 elementos.')
    if sort not in ('copies', 'size', 'location', 'review'):
        raise ValueError('El orden solicitado no es válido.')
    if order not in ('asc', 'desc'):
        raise ValueError('El sentido del orden no es válido.')
    scoped_groups, query, group_recoverable_bytes = _filtered_groups(
        config, reference, location, review, min_copies, max_copies, min_size, max_size,
    )
    base = scoped_groups.subquery()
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
        'summary': _summary_result(summary_query),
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
    reference: str | None = None,
) -> dict:
    if not isinstance(digest, str) or not _SHA256_RE.fullmatch(digest):
        raise DuplicateReviewError('El SHA-256 del grupo no es válido.')
    if page < 1 or not 1 <= per_page <= 50:
        raise DuplicateReviewError('La paginación de archivos debe estar entre 1 y 50.')

    roots = _configured_roots(config)
    group = _base_groups(config, reference).filter(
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
    if reference:
        query = query.filter(_current_copy()).order_by(_roots_filter([(reference, None)]).desc())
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
            'in_reference': bool(reference and _path_is_within(record.folder_path, reference)),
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


def validated_duplicate_source(config, file_id: int):
    record = MultimediaFile.query.filter_by(id=file_id, status='indexed').first()
    if record is None:
        raise FileNotFoundError('El archivo no está disponible en el inventario.')
    return validated_media_path(config, record), record.sha256


def validated_media_path(config, record):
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
    if not stat.S_ISREG(current_stat.st_mode):
        raise FileNotFoundError('El original ya no está disponible.')
    return source


_preview_locks = [threading.Lock() for _ in range(32)]


def get_thumbnail_path(config, file_id: int) -> Path:
    source, digest = validated_duplicate_source(config, file_id)
    if not digest:
        raise ValueError('El archivo no tiene un SHA-256 válido.')
    return media_thumbnail(config, source, digest, file_id)


def media_thumbnail(config, source, digest, file_id):
    if digest is None:
        return _create_preview(source, None, file_id)
    if source.suffix.lower() in {'.mp4', '.avi', '.mov', '.wmv', '.flv', '.mkv'}:
        raise ValueError('No se generan miniaturas para vídeos en esta fase.')

    cache_dir = Path(config.get(
        'MULTIMEDIA_THUMBNAIL_CACHE_DIR',
        Path(config.get('BASEDIR', Path.cwd())) / 'data' / 'thumbnails',
    ))
    cache_dir.mkdir(parents=True, exist_ok=True)
    if not digest or not _SHA256_RE.fullmatch(digest):
        raise ValueError('El archivo no tiene un SHA-256 válido.')
    cached = cache_dir / ('preview-' + digest + '.jpg')
    # Concurrent requests for identical copies share one decode.
    with _preview_locks[int(digest[:2], 16) % len(_preview_locks)]:
        if cached.is_file():
            return cached
        return _create_preview(source, cached, file_id)


def _create_preview(source, cached, file_id):

    try:
        if source.suffix.lower() in _RAW_EXTENSIONS:
            import rawpy

            with rawpy.imread(str(source)) as raw_image:
                raw_thumbnail = raw_image.extract_thumb()
            if raw_thumbnail.format == rawpy.ThumbFormat.JPEG:
                with Image.open(io.BytesIO(raw_thumbnail.data)) as image:
                    image.thumbnail((320, 240))
                    preview = image.copy()
            elif raw_thumbnail.format == rawpy.ThumbFormat.BITMAP:
                preview = Image.fromarray(raw_thumbnail.data)
            else:
                raise ValueError('El formato RAW no contiene una miniatura compatible.')
        else:
            with Image.open(source) as image:
                # Let Pillow use reduced JPEG decoding before EXIF rotation.
                rotated = image.getexif().get(274) in (5, 6, 7, 8)
                image.thumbnail((240, 320) if rotated else (320, 240))
                preview = ImageOps.exif_transpose(image)
        preview.thumbnail((320, 240))
        if preview.mode != 'RGB':
            preview = preview.convert('RGB')
        try:
            if cached is None:
                output = io.BytesIO()
                preview.save(output, format='JPEG', quality=82)
                output.seek(0)
                return output
            temporary_name = None
            try:
                with tempfile.NamedTemporaryFile(
                    prefix='thumb-',
                    suffix='.jpg',
                    dir=str(cached.parent),
                    delete=False,
                ) as temporary:
                    temporary_name = temporary.name
                preview.save(temporary_name, format='JPEG', quality=82)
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
