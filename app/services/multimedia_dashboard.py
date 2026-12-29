"""Queries and server-side folder selection for the multimedia dashboard."""
from __future__ import annotations

import os
import re
from datetime import datetime
from pathlib import Path, PurePosixPath, PureWindowsPath

from sqlalchemy import and_, func, or_

from app import db
from app.models.multimedia import (
    MultimediaFile,
    MultimediaIndexJob,
    MultimediaRoot,
    MultimediaVisualJob,
)
from app.services.multimedia_indexer import normalize_path
from app.services.multimedia_worker_activity import get_worker_events


def list_allowed_roots(config) -> list:
    return [{
        'id': root.id,
        'name': root.label,
        'path': root.root_path,
        'available': True,
    } for root in MultimediaRoot.query.order_by(
        MultimediaRoot.label.collate('NOCASE'),
        MultimediaRoot.id,
    ).all()]


def resolve_managed_folder(config, root_id, relative_path='') -> tuple:
    if type(root_id) is not int or root_id < 1:
        raise ValueError('La carpeta seleccionada no está registrada.')
    if not isinstance(relative_path, str):
        raise ValueError('La ruta relativa debe ser texto.')
    if '\x00' in relative_path:
        raise ValueError('La ruta relativa no es válida.')

    relative_windows_path = PureWindowsPath(relative_path)
    relative = Path(relative_path) if relative_path else Path()
    if (
        relative.is_absolute()
        or relative_windows_path.is_absolute()
        or relative_windows_path.drive
        or '..' in relative.parts
        or '..' in relative_windows_path.parts
    ):
        raise ValueError('Solo se permiten carpetas dentro de la raíz permitida.')

    registered_root = MultimediaRoot.query.get(root_id)
    if registered_root is None:
        raise ValueError('La carpeta seleccionada no está registrada.')
    root = Path(registered_root.root_path)
    folder = root.joinpath(*relative.parts)
    current = root
    for part in relative.parts:
        current = current / part
        junction_check = getattr(current, 'is_junction', None)
        if current.is_symlink() or bool(junction_check and junction_check()):
            raise ValueError('No se permiten enlaces simbólicos ni junctions.')

    resolved_folder = folder.resolve(strict=True)
    normalized_root = normalize_path(root)
    normalized_folder = normalize_path(resolved_folder)
    try:
        if os.path.commonpath((normalized_root, normalized_folder)) != normalized_root:
            raise ValueError('La carpeta seleccionada escapa de la raíz permitida.')
    except ValueError as exc:
        raise ValueError('La carpeta seleccionada escapa de la raíz permitida.') from exc
    if not resolved_folder.is_dir():
        raise NotADirectoryError('La selección no es una carpeta.')
    return root, resolved_folder


def is_managed_folder(config, folder_path: str) -> bool:
    target = normalize_path(Path(folder_path))
    for registered_root in MultimediaRoot.query.all():
        try:
            normalized_root = normalize_path(Path(registered_root.root_path))
            if os.path.commonpath((normalized_root, target)) == normalized_root:
                return True
        except ValueError:
            continue
    return False


def folder_access_allowed(config, folder_path: str) -> bool:
    return is_managed_folder(config, folder_path)


def operation_lock_scope(config, folder_path: str) -> str:
    target = normalize_path(Path(folder_path))
    matching_roots = []
    for registered_root in MultimediaRoot.query.all():
        try:
            normalized_root = normalize_path(Path(registered_root.root_path))
            if os.path.commonpath((normalized_root, target)) == normalized_root:
                matching_roots.append(normalized_root)
        except ValueError:
            continue
    return max(matching_roots, key=len) if matching_roots else target


def _folder_filter(
    folder_path: str,
    allowed_directories: list[str] | None = None,
):
    if allowed_directories is not None:
        return MultimediaFile.folder_path.in_(allowed_directories)
    prefix = folder_path.rstrip(os.sep) + os.sep
    return or_(
        MultimediaFile.folder_path == folder_path,
        and_(
            MultimediaFile.folder_path >= prefix,
            MultimediaFile.folder_path < prefix + '\uffff',
        ),
    )


def get_inventory_overview(
    folder_path: str,
    allowed_directories: list[str] | None = None,
) -> dict:
    scope = _folder_filter(folder_path, allowed_directories)
    totals = (
        MultimediaFile.query.with_entities(
            MultimediaFile.media_type,
            func.count(MultimediaFile.id),
        )
        .filter(scope, MultimediaFile.status != 'missing')
        .group_by(MultimediaFile.media_type)
        .all()
    )
    by_type = {media_type: count for media_type, count in totals}
    total = sum(by_type.values())
    errors = MultimediaFile.query.filter(
        scope,
        MultimediaFile.status == 'error',
    ).count()
    visual_scope = (
        scope,
        MultimediaFile.media_type == 'image',
        MultimediaFile.status == 'indexed',
    )
    visual_total = MultimediaFile.query.filter(*visual_scope).count()
    visual_indexed = MultimediaFile.query.filter(
        *visual_scope,
        MultimediaFile.visual_status == 'indexed',
    ).count()
    visual_errors = MultimediaFile.query.filter(
        *visual_scope,
        MultimediaFile.visual_status == 'error',
    ).count()
    recent = MultimediaFile.query.filter(
        scope,
        MultimediaFile.status != 'missing',
    ).order_by(
        MultimediaFile.indexed_at.desc(),
        MultimediaFile.id.desc(),
    ).limit(10).all()
    return {
        'total_files': total,
        'by_type': by_type,
        'files_with_errors': errors,
        'visual_hashes_calculated': visual_indexed,
        'visual_errors': visual_errors,
        'visual_pending': max(visual_total - visual_indexed - visual_errors, 0),
        'recent_files': [{
            'id': item.id,
            'filename': item.filename,
            'media_type': item.media_type,
            'status': item.status,
            'size_bytes': item.size_bytes,
            'indexed_at': item.indexed_at.isoformat() if item.indexed_at else None,
            'visual_status': item.visual_status,
        } for item in recent],
    }


def _safe_error(message, folder_path: str):
    if not message:
        return None
    return re.sub(
        re.escape(folder_path),
        '[carpeta]',
        str(message),
        flags=re.IGNORECASE,
    )[:1000]


def list_inventory_files(
    folder_path: str,
    page: int,
    per_page: int,
    allowed_directories: list[str] | None = None,
) -> dict:
    query = MultimediaFile.query.filter(
        _folder_filter(folder_path, allowed_directories), MultimediaFile.status != 'missing',
    )
    total = query.count()
    rows = query.order_by(
        MultimediaFile.filename.collate('NOCASE'),
        MultimediaFile.id,
    ).offset((page - 1) * per_page).limit(per_page).all()
    return {
        'total': total,
        'page': page,
        'per_page': per_page,
        'files': [{
            'id': item.id,
            'filename': item.filename,
            'media_type': item.media_type,
            'extension': item.extension,
            'size_bytes': item.size_bytes,
            'status': item.status,
            'error': _safe_error(item.error_message, folder_path),
            'sha256': item.sha256,
            'visual_status': item.visual_status,
            'visual_error': _safe_error(item.visual_error, folder_path),
            'visual_phash': item.visual_phash,
            'visual_dhash': item.visual_dhash,
            'visual_analyzed_at': (
                item.visual_analyzed_at.isoformat()
                if item.visual_analyzed_at
                else None
            ),
        } for item in rows],
    }


def _job_result(job, job_type: str, folder_path: str, *, technical=True) -> dict:
    from app.services.multimedia_index_jobs import INDEX_RESUMABLE, index_worker_state
    from app.services.visual_indexer import is_visual_worker_active

    visual = job_type == 'visual'
    total = job.files_total if visual else job.files_found
    processed = job.files_processed
    skipped = job.files_skipped
    errors = job.files_with_errors
    activity = get_worker_events(job_type, job.id) if technical else []
    completed = job.status in ('completed', 'completed_with_errors')
    worker_alive = (
        is_visual_worker_active(job.id)
        if visual
        else index_worker_state(job)
    )
    display_status = job.status
    if (worker_alive is None
            and (job.status in ('running', 'stopping') or (job.status == 'pending' and job.worker_pid))):
        display_status = 'identity_unverified'
    elif job.status == 'running' and worker_alive is False:
        display_status = 'worker_lost'
    elif job.status == 'interrupted':
        display_status = 'worker_lost'
    elif job.status == 'failed':
        display_status = 'error'
    elif (
        job.status == 'running'
        and worker_alive
        and (
            (not visual and job.lease_expires_at and job.lease_expires_at < datetime.utcnow())
            or (job.checkpoint_at and (datetime.utcnow() - job.checkpoint_at).total_seconds() >= 900)
        )
    ):
        display_status = 'stalled'
    considered = processed + skipped + errors
    percent = 100 if completed else (
        min(99, round(considered * 100 / total)) if total else 0
    )
    end = job.finished_at or datetime.utcnow()
    elapsed = max(0, int((end - job.created_at).total_seconds()))
    return {
        'id': job.id,
        'type': job_type,
        'generation': job.discovery_generation,
        'status': display_status,
        'persisted_status': job.status,
        'force_rehash': getattr(job, 'force_rehash', None),
        'force_reanalysis': getattr(job, 'force_reanalysis', None),
        'files_found': total,
        'files_processed': processed,
        'files_skipped': skipped,
        'files_with_errors': errors,
        'files_pending': max(total - considered, 0),
        'percent': percent,
        'last_filename': (
            job.last_filename if visual
            else Path(job.last_path).name if job.last_path
            else None
        ),
        'error_message': _safe_error(job.error_message, folder_path),
        'created_at': job.created_at.isoformat() if job.created_at else None,
        'started_at': job.started_at.isoformat() if job.started_at else None,
        'finished_at': job.finished_at.isoformat() if job.finished_at else None,
        'elapsed_seconds': elapsed,
        'stoppable': job.status in ('pending', 'running'),
        'resumable': job.status in INDEX_RESUMABLE,
        'worker_alive': worker_alive,
        'worker_pid': (
            job.worker_pid
            or next(
                (
                    event.get('worker_pid')
                    for event in reversed(activity)
                    if event.get('worker_pid') is not None
                ),
                None,
            )
        ),
        'phase': job.phase or ('visual_analysis' if visual else 'indexing'),
        'current_item': job.current_item,
        'last_completed_item': (
            job.last_filename if visual
            else Path(job.last_path).name if job.last_path
            else None
        ),
        'last_activity_at': (
            job.heartbeat_at.isoformat()
            if job.heartbeat_at
            else job.updated_at.isoformat() if job.updated_at else None
        ),
        'last_checkpoint_at': (
            job.checkpoint_at.isoformat() if job.checkpoint_at else None
        ),
        'no_progress_observed': (
            worker_alive
            and job.checkpoint_at is not None
            and (datetime.utcnow() - job.checkpoint_at).total_seconds() >= 120
        ),
        'activity': activity,
    }


def list_inventory_jobs(folder_path: str, limit: int = 20) -> list:
    index_jobs = MultimediaIndexJob.query.filter_by(
        root_path=folder_path
    ).order_by(MultimediaIndexJob.created_at.desc()).limit(limit).all()
    visual_jobs = MultimediaVisualJob.query.filter_by(
        root_path=folder_path
    ).order_by(MultimediaVisualJob.created_at.desc()).limit(limit).all()
    jobs = [
        _job_result(job, 'inventory', folder_path) for job in index_jobs
    ] + [
        _job_result(job, 'visual', folder_path) for job in visual_jobs
    ]
    return sorted(
        jobs,
        key=lambda job: job['created_at'] or '',
        reverse=True,
    )[:limit]


def list_scoped_inventory_jobs(folder, generation, *, root=None, descendants=True):
    from app.models.multimedia import MultimediaDiscoveryJob, MultimediaMetadataJob
    from app.services.multimedia_metadata_jobs import serialize_metadata_job

    root = root or db.session.get(MultimediaRoot, folder.root_id)
    path = folder.path if folder is not None else root.root_path
    library = folder is None or folder.path == root.root_path
    windows = PureWindowsPath(path).is_absolute()
    path_type = PureWindowsPath if windows else PurePosixPath
    selected = path_type(path)
    ancestors = [str(parent) for parent in selected.parents if parent.is_relative_to(path_type(root.root_path))]
    separator = '\\' if windows else '/'
    prefix = path.rstrip('/\\') + separator
    upper = prefix[:-1] + chr(ord(separator) + 1)
    direct = not descendants and folder is not None and folder.direct_subfolder_count > 0
    jobs = []
    active = ('pending', 'running', 'stopping')
    for kind, model in (('inventory', MultimediaIndexJob), ('visual', MultimediaVisualJob),
                        ('metadata', MultimediaMetadataJob)):
        query = model.query.filter(or_(
            model.discovery_root_id == root.id,
            and_(model.discovery_root_id.is_(None), model.root_path == path),
        ))
        if not library:
            query = query.filter(or_(
                model.root_path.in_([path, *ancestors]),
                and_(model.root_path >= prefix, model.root_path < upper),
            ))
        for item in query.order_by(model.status.in_(active).desc(), model.id.desc()).limit(25):
            if kind == 'metadata':
                data = serialize_metadata_job(item)
                diagnostic = data.get('diagnostic') or {}
                job = {
                    'id': item.id, 'type': kind, 'generation': item.discovery_generation,
                    'status': item.status, 'files_found': item.files_found, 'files_processed': item.files_processed,
                    'files_reused': item.files_skipped,
                    'files_calculated': item.files_extracted + item.files_without_metadata,
                    'files_pending': data['files_pending'], 'files_with_errors': item.files_with_errors,
                    'percent': data['percent'], 'error_message': diagnostic.get('message') or (
                        data['reason'] if data['reason'] != 'requested_stop' else None
                    ),
                    'elapsed_seconds': data['elapsed_seconds'], 'speed': data['files_per_second'],
                    'eta_seconds': data['eta_seconds'], 'stoppable': item.status in ('pending', 'running'),
                    'resumable': data['resumable'],
                }
            else:
                job = _job_result(item, kind, path, technical=False)
                job['files_calculated'] = job['files_processed']
                job['files_reused'] = job.pop('files_skipped')
                # Processed, reused and errored files all advance the checkpoint.
                job['files_processed'] += job['files_reused'] + job['files_with_errors']
            job.update(path=item.root_path, created_at=item.created_at.isoformat(),
                       last_activity_at=(item.heartbeat_at or item.updated_at).isoformat())
            if kind != 'metadata':
                elapsed = ((item.finished_at or datetime.utcnow()) - item.started_at).total_seconds() if item.started_at else 0
                job['elapsed_seconds'] = max(0, elapsed)
            jobs.append(job)
    for item in MultimediaDiscoveryJob.query.filter_by(root_id=root.id).order_by(
        MultimediaDiscoveryJob.status.in_(active).desc(), MultimediaDiscoveryJob.id.desc(),
    ).limit(25):
        elapsed = ((item.finished_at or datetime.utcnow()) - item.started_at).total_seconds() if item.started_at else 0
        jobs.append({
            'id': item.id, 'type': 'discovery', 'generation': item.generation, 'path': root.root_path,
            'status': item.status, 'files_found': item.folders_total, 'files_processed': item.folders_processed,
            'files_pending': max(0, item.folders_total - item.folders_processed),
            'files_with_errors': item.folders_with_errors, 'elapsed_seconds': max(0, elapsed),
            'percent': round(100 * item.folders_processed / item.folders_total) if item.folders_total else 0,
            'error_message': _safe_error(item.error_message, root.root_path),
            'created_at': item.created_at.isoformat(),
            'last_activity_at': (item.heartbeat_at or item.updated_at).isoformat(),
            'stoppable': item.status in ('pending', 'running'),
            'resumable': item.generation == root.candidate_generation and item.status in (
                'interrupted', 'failed', 'completed_with_errors', 'stopped', 'cancelled',
            ),
        })
    for job in jobs:
        job_path = path_type(job['path'])
        job['scope_relation'] = (
            'ancestor' if job_path in selected.parents or (direct and job_path == selected)
            else 'descendant' if job_path != selected and job_path.is_relative_to(selected)
            else 'exact'
        )
        job['generation_scope'] = (
            'active' if job['generation'] is not None and job['generation'] == generation else
            'candidate' if job['type'] == 'discovery' and job['generation'] == root.candidate_generation else
            'historical'
        )
        if job['generation_scope'] == 'historical':
            job['resumable'] = False
        if job['type'] != 'metadata':
            elapsed = job['elapsed_seconds']
            work = job['files_processed'] - (job['files_reused'] if job['type'] == 'visual' else 0)
            speed = work / elapsed if elapsed > 0 else None
            job['speed'] = round(speed, 2) if speed is not None else None
            job['eta_seconds'] = round(job['files_pending'] / speed) if speed and job['status'] == 'running' else None
    return sorted(jobs, key=lambda job: job['created_at'] or '', reverse=True)
