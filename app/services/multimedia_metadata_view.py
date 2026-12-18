"""Read coverage and individual results from the persisted active manifest."""

import os
from pathlib import Path

from flask import current_app
from sqlalchemy import and_, case, func, or_, select

from app import db
from app.models.multimedia import (
    MultimediaDiscoveredFile, MultimediaFolder, MultimediaMetadata,
    MultimediaMetadataJob, MultimediaOperationLock, MultimediaRoot,
)
from app.services.multimedia_metadata import PROFILE_VERSION
from app.services.multimedia_metadata_jobs import ACTIVE, serialize_metadata_job
from app.services.multimedia_operation_lock import paths_overlap

PAGE_SIZE = 20
STATUS_LABELS = {
    'current': 'Vigente', 'pending': 'Pendiente', 'outdated': 'Desactualizado',
    'no_metadata': 'Sin metadatos relevantes', 'error': 'Error',
}


def metadata_state(file, incompatible=False):
    metadata = MultimediaMetadata
    return case(
        (file.media_type.is_(None), 'not_applicable'),
        (metadata.id.is_(None), 'pending'),
        (or_(metadata.status == 'outdated', metadata.profile_version != PROFILE_VERSION,
             metadata.size_bytes != file.size_bytes, metadata.mtime_ns != file.mtime_ns,
             incompatible), 'outdated'),
        (metadata.status == 'processed', 'current'),
        (metadata.status == 'no_metadata', 'no_metadata'),
        (metadata.status == 'error', 'error'),
        else_='pending',
    ).label('state')


def _result_query():
    file = MultimediaDiscoveredFile
    metadata = MultimediaMetadata
    state = metadata_state(file)
    query = db.session.query(file, metadata, state).outerjoin(
        metadata, and_(metadata.path == file.path, metadata.origin == 'embedded'),
    ).filter(file.media_type.isnot(None))
    return query, state


def metadata_blocker(registered_path):
    labels = {
        'discovery': 'descubrimiento', 'inventory': 'SHA-256',
        'visual': 'análisis visual', 'metadata': 'metadatos',
    }
    for lock in MultimediaOperationLock.query.order_by(MultimediaOperationLock.job_id):
        if paths_overlap(registered_path, lock.root_path):
            return {
                'type': lock.job_type, 'job_id': lock.job_id,
                'message': (
                    f'Hay un trabajo de {labels.get(lock.job_type, "inventario")} '
                    f'#{lock.job_id} en un ámbito que se solapa.'
                ),
            }
    return None


def _exiftool_available():
    executable = current_app.config.get('MULTIMEDIA_EXIFTOOL')
    if not executable:
        return False
    path = Path(executable)
    if not path.is_absolute() or (os.name == 'nt' and path.suffix.lower() != '.exe'):
        return False
    try:
        return path.is_file()
    except OSError:
        return False


def metadata_overview(source, page, *, totals=None, scoped_folders=None):
    root, discovery, folder = (source[key] for key in ('root', 'job', 'folder'))
    scope = select(MultimediaFolder.id).where(MultimediaFolder.id == folder.id).cte(
        'metadata_scope', recursive=True,
    )
    if discovery.include_subfolders:
        scope = scope.union_all(select(MultimediaFolder.id).join(
            scope, MultimediaFolder.parent_id == scope.c.id,
        ).where(
            MultimediaFolder.root_id == root.id,
            MultimediaFolder.discovery_generation == discovery.generation,
        ))
    file = MultimediaDiscoveredFile
    query, state = _result_query()
    query = query.filter(
        file.root_id == root.id, file.discovery_generation == discovery.generation,
        file.folder_id.in_(scoped_folders if scoped_folders is not None else select(scope.c.id)),
    )
    if totals is None:
        registered = MultimediaMetadata.processed_at
        groups = query.with_entities(state, func.count(), func.max(registered)).group_by(state).all()
        counts = dict.fromkeys(STATUS_LABELS, 0)
        for key, count, _ in groups:
            counts[key] = count
        last = max((stamp for _, _, stamp in groups if stamp is not None), default=None)
    else:
        counts = {key: totals['coverage']['metadata'][key] for key in STATUS_LABELS}
        last = totals['metadata_last_processed']
    total = sum(counts.values())
    pages = max(1, (total + PAGE_SIZE - 1) // PAGE_SIZE)
    page = min(page, pages)
    order = (file.folder_id, file.id) if scoped_folders is not None else (file.id,)
    files = query.with_entities(file.id, file.filename, file.relative_path, state).order_by(
        *order,
    ).offset((page - 1) * PAGE_SIZE).limit(PAGE_SIZE).all()

    job = MultimediaMetadataJob.query.filter_by(
        discovery_root_id=root.id, discovery_generation=discovery.generation,
        discovery_folder_id=folder.id,
    ).order_by(
        MultimediaMetadataJob.status.in_(ACTIVE).desc(), MultimediaMetadataJob.id.desc(),
    ).first()
    return {
        'generation': discovery.generation, 'total': total, 'counts': counts,
        'coverage_percent': round(100 * (counts['current'] + counts['no_metadata']) / total, 1)
        if total else 0,
        'last_extraction_at': last.isoformat() + 'Z' if last else None,
        'exiftool_available': _exiftool_available(), 'blocker': metadata_blocker(root.root_path),
        'job': serialize_metadata_job(job) if job else None,
        'page': page, 'pages': pages,
        'files': [{'id': row.id, 'name': row.filename, 'relative_path': row.relative_path,
                   'status': row.state} for row in files],
    }


def get_file_metadata(file_id):
    """Only show results for a multimedia entry of an active generation."""
    file = MultimediaDiscoveredFile
    query, _ = _result_query()
    return query.join(MultimediaRoot, MultimediaRoot.id == file.root_id).filter(
        file.id == file_id, MultimediaRoot.active_generation == file.discovery_generation,
    ).one_or_none()
