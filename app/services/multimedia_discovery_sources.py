"""Validated folder scopes backed by a completed multimedia discovery."""
from __future__ import annotations

import os

from sqlalchemy import and_, case, func

from app import db
from app.models.multimedia import (
    MultimediaDiscoveryJob,
    MultimediaDiscoveredFile,
    MultimediaFolder,
    MultimediaFile,
    MultimediaRoot,
)


class DiscoverySourceError(ValueError):
    """Raised when an analysis source is not backed by a valid discovery."""


def _completed_discovery(root_id: int, generation: int | None = None):
    root = MultimediaRoot.query.get(root_id)
    if root is None:
        raise DiscoverySourceError('La carpeta no está registrada.')

    if generation is None:
        generation = root.active_generation
    if generation is None:
        raise DiscoverySourceError(
            'No hay un descubrimiento completo activo para esta carpeta.'
        )

    job = MultimediaDiscoveryJob.query.filter_by(
        root_id=root.id,
        generation=generation,
        status='completed',
        file_manifest_version=1,
    ).order_by(MultimediaDiscoveryJob.id.desc()).first()
    if (
        job is None
        or job.generation != generation
        or job.folders_total < 1
        or job.folders_processed != job.folders_total
        or job.folders_with_errors
    ):
        raise DiscoverySourceError(
            'Completa correctamente el descubrimiento de carpetas antes '
            'de iniciar el análisis.'
        )

    folders = MultimediaFolder.query.filter_by(
        root_id=root.id,
        discovery_generation=job.generation,
    ).all()
    if (
        len(folders) != job.folders_total
        or any(folder.discovery_status != 'completed' for folder in folders)
        or any(folder.error_count for folder in folders)
        or (not job.include_subfolders and len(folders) != 1)
        or job.files_found != sum(folder.direct_file_count for folder in folders)
    ):
        raise DiscoverySourceError(
            'El descubrimiento contiene carpetas incompletas. '
            'Vuelve a completarlo antes de iniciar el análisis.'
        )

    manifest_query = MultimediaDiscoveredFile.query.filter_by(
        root_id=root.id,
        discovery_generation=generation,
    )
    manifest_counts = dict(
        manifest_query.with_entities(
            MultimediaDiscoveredFile.folder_id,
            func.count(MultimediaDiscoveredFile.id),
        ).group_by(
            MultimediaDiscoveredFile.folder_id,
        ).all()
    )
    if (
        manifest_query.count() != job.files_found
        or manifest_query.filter(
            MultimediaDiscoveredFile.stat_error.isnot(None)
        ).count()
        or any(
            manifest_counts.get(folder.id, 0) != folder.direct_file_count
            for folder in folders
        )
    ):
        raise DiscoverySourceError(
            'El manifiesto activo no coincide con sus carpetas. '
            'Completa un nuevo descubrimiento.'
        )

    by_id = {folder.id: folder for folder in folders}
    root_folders = [
        folder for folder in folders
        if folder.parent_id is None
    ]
    if (
        len(root_folders) != 1
        or os.path.normcase(os.path.normpath(root_folders[0].path))
        != os.path.normcase(os.path.normpath(root.root_path))
        or root_folders[0].relative_path not in ('', '.')
    ):
        raise DiscoverySourceError(
            'El árbol descubierto no coincide con la carpeta registrada.'
        )

    children = {}
    for folder in folders:
        if folder.parent_id is not None:
            if folder.parent_id not in by_id:
                raise DiscoverySourceError(
                    'El árbol descubierto contiene una referencia incompleta.'
                )
            parent = by_id[folder.parent_id]
            expected_path = os.path.normcase(os.path.normpath(
                os.path.join(parent.path, folder.name)
            ))
            actual_path = os.path.normcase(os.path.normpath(folder.path))
            try:
                expected_relative = os.path.relpath(
                    folder.path,
                    root.root_path,
                )
            except ValueError as exc:
                raise DiscoverySourceError(
                    'El árbol descubierto contiene una ruta inconsistente.'
                ) from exc
            expected_relative = expected_relative.replace(os.sep, '/')
            actual_relative = folder.relative_path.replace('\\', '/')
            if expected_path != actual_path or expected_relative != actual_relative:
                raise DiscoverySourceError(
                    'El árbol descubierto contiene una ruta inconsistente.'
                )
            children.setdefault(folder.parent_id, []).append(folder)
    if job.include_subfolders and any(
        folder.direct_subfolder_count != len(children.get(folder.id, ()))
        for folder in folders
    ):
        raise DiscoverySourceError(
            'El descubrimiento no contiene todas las subcarpetas confirmadas.'
        )

    visited = set()
    pending = [root_folders[0].id]
    while pending:
        folder_id = pending.pop()
        if folder_id in visited:
            raise DiscoverySourceError(
                'El árbol descubierto contiene una referencia circular.'
            )
        visited.add(folder_id)
        pending.extend(child.id for child in children.get(folder_id, ()))
    if len(visited) != len(folders):
        raise DiscoverySourceError(
            'El árbol descubierto no está completo.'
        )
    return root, job, folders, children, root_folders[0]


def _scope_for_folder(folder, children, include_subfolders):
    scope = []
    pending = [folder]
    while pending:
        current = pending.pop()
        scope.append(current)
        if include_subfolders:
            pending.extend(children.get(current.id, ()))
    return scope


def _get_discovery_source(
    root_id: int,
    relative_path: str,
    generation: int | None,
) -> dict:
    root, job, folders, children, root_folder = _completed_discovery(
        root_id,
        generation,
    )
    if not isinstance(relative_path, str) or '\x00' in relative_path:
        raise DiscoverySourceError('La carpeta seleccionada no es válida.')
    normalized_relative = relative_path.replace('\\', '/').strip('/')
    folder = next(
        (
            item for item in folders
            if item.relative_path.replace('\\', '/').strip('/')
            == normalized_relative
        ),
        None,
    )
    if folder is None:
        raise DiscoverySourceError(
            'La carpeta seleccionada no forma parte del último '
            'descubrimiento completado.'
        )
    if folder.discovery_status != 'completed':
        raise DiscoverySourceError(
            'La carpeta seleccionada no se descubrió completamente.'
        )

    scope = _scope_for_folder(folder, children, job.include_subfolders)
    return {
        'root': root,
        'job': job,
        'folder': folder,
        'folders': scope,
        'paths': [item.path for item in scope],
        'root_folder': root_folder,
    }


def get_discovery_source(root_id: int, relative_path: str = '') -> dict:
    return _get_discovery_source(root_id, relative_path, None)


def get_discovery_source_by_id(
    root_id: int,
    generation: int,
    folder_id: int,
) -> dict:
    folder = MultimediaFolder.query.filter_by(
        id=folder_id,
        root_id=root_id,
        discovery_generation=generation,
    ).first()
    if folder is None:
        raise DiscoverySourceError(
            'El descubrimiento asociado al trabajo ya no está vigente.'
        )
    source = _get_discovery_source(root_id, folder.relative_path, generation)
    if source['folder'].id != folder_id:
        raise DiscoverySourceError(
            'El descubrimiento asociado al trabajo ya no está vigente.'
        )
    return source


def list_discovery_analysis_sources() -> list:
    sources = []
    roots = MultimediaRoot.query.order_by(
        MultimediaRoot.label.collate('NOCASE'),
        MultimediaRoot.id,
    ).all()
    for candidate in roots:
        try:
            root, job, folders, children, _ = _completed_discovery(candidate.id)
        except DiscoverySourceError:
            continue
        totals = {}

        def aggregate(folder):
            if folder.id not in totals:
                child_totals = [
                    aggregate(child)
                    for child in children.get(folder.id, ())
                ] if job.include_subfolders else []
                totals[folder.id] = (
                    1 + sum(item[0] for item in child_totals),
                    folder.direct_file_count + sum(
                        item[1] for item in child_totals
                    ),
                    folder.direct_media_file_count + sum(
                        item[2] for item in child_totals
                    ),
                )
            return totals[folder.id]

        for folder in folders:
            relative = folder.relative_path.replace('\\', '/').strip('/')
            label = root.label if not relative else '{} / {}'.format(
                root.label,
                relative.replace('/', ' / '),
            )
            folder_total, files_total, media_total = aggregate(folder)
            sources.append({
                'root_id': root.id,
                'generation': job.generation,
                'folder_id': folder.id,
                'relative_path': relative,
                'label': label,
                'path': folder.path,
                'status': folder.discovery_status,
                'files_found': files_total,
                'media_files_found': media_total,
                'folders_processed': folder_total,
                'include_subfolders': job.include_subfolders,
            })
    return sources


def find_discovery_source_for_path(path: str) -> dict:
    canonical_path = os.path.normcase(os.path.normpath(path))
    matches = [
        item for item in list_discovery_analysis_sources()
        if os.path.normcase(os.path.normpath(item['path'])) == canonical_path
    ]
    if len(matches) != 1:
        raise DiscoverySourceError(
            'No existe un descubrimiento completado y único para esta carpeta.'
        )
    source = matches[0]
    return get_discovery_source_by_id(
        source['root_id'],
        source['generation'],
        source['folder_id'],
    )


def inventory_selection(path: str, *, compact=False) -> dict:
    """Resolve the selected scope and its inventory counters from SQLite."""
    from app.services.multimedia_folder_discovery import (
        _normalize_configured_path,
        registered_roots_for_path,
    )
    from app.services.multimedia_indexer import _media_extensions, valid_sha256_condition

    path = _normalize_configured_path(path)
    roots = registered_roots_for_path(path)
    root, relative_path = roots[0] if roots else (None, '')
    source = None
    for candidate, relative in (() if compact else roots):
        try:
            source = get_discovery_source(candidate.id, relative)
        except DiscoverySourceError:
            continue
        root, relative_path = candidate, relative
        break

    candidate_job = None
    if root and root.candidate_generation is not None:
        candidate_job = MultimediaDiscoveryJob.query.filter_by(
            root_id=root.id, generation=root.candidate_generation,
        ).order_by(MultimediaDiscoveryJob.id.desc()).first()
    result = {
        'path': path,
        'registered_root_id': root.id if root else None,
        'registered_root_label': root.label if root else None,
        'relative_path': relative_path,
        'active': None,
        'candidate': ({
            'id': candidate_job.id,
            'status': candidate_job.status,
            'errors': candidate_job.folders_with_errors,
            'resumable': candidate_job.status in (
                'interrupted', 'failed', 'completed_with_errors', 'stopped', 'cancelled',
            ),
        } if candidate_job else None),
    }
    if compact:
        from app.services.multimedia_explorer import ExplorerNotFound, ExplorerGenerationChanged, folder_scope

        if root:
            result['availability_status'] = root.availability_status
            result['generation'] = root.active_generation
            result['include_subfolders'] = root.include_subfolders
        for candidate, relative in roots:
            folder_id = db.session.query(MultimediaFolder.id).filter_by(
                root_id=candidate.id, discovery_generation=candidate.active_generation, path=path,
            ).scalar()
            if folder_id is None:
                continue
            try:
                _, snapshot = folder_scope(folder_id, candidate.id, candidate.active_generation)
            except (ExplorerNotFound, ExplorerGenerationChanged):
                continue
            result['active'] = {
                'generation': snapshot['generation'], 'folder_id': folder_id,
                'discovered_at': snapshot['discovered_at'].isoformat() + 'Z' if snapshot['discovered_at'] else None,
                'include_subfolders': snapshot['include_subfolders'],
            }
            break
        return result
    if source is None:
        return result

    job = source['job']
    folder_ids = [folder.id for folder in source['folders']]
    media = valid = errors = 0
    valid_hash = and_(
        valid_sha256_condition(),
        MultimediaFile.status == 'indexed',
        MultimediaFile.size_bytes == MultimediaDiscoveredFile.size_bytes,
        MultimediaFile.mtime_ns == MultimediaDiscoveredFile.mtime_ns,
    )
    extensions = tuple(_media_extensions())
    for offset in range(0, len(folder_ids), 500):
        counts = db.session.query(
            func.count(MultimediaDiscoveredFile.id),
            func.coalesce(func.sum(case((valid_hash, 1), else_=0)), 0),
            func.coalesce(func.sum(case((MultimediaFile.status == 'error', 1), else_=0)), 0),
        ).select_from(MultimediaDiscoveredFile).outerjoin(
            MultimediaFile, MultimediaFile.path == MultimediaDiscoveredFile.path,
        ).filter(
            MultimediaDiscoveredFile.folder_id.in_(folder_ids[offset:offset + 500]),
            MultimediaDiscoveredFile.extension.in_(extensions),
        ).one()
        media += counts[0]
        valid += counts[1]
        errors += counts[2]
    result['active'] = {
        'generation': job.generation,
        'folder_id': source['folder'].id,
        'discovered_at': job.finished_at.isoformat() + 'Z' if job.finished_at else None,
        'include_subfolders': job.include_subfolders,
        'media_files': media,
        'valid_sha256': valid,
        'pending': media - valid - errors,
        'errors': errors,
    }
    return result
