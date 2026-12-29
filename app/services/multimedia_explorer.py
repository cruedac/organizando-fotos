"""Read-only queries over promoted multimedia manifests."""

import ntpath
import os
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path

from flask import current_app
from sqlalchemy import String, and_, case, cast, false, func, or_, select, tuple_
from sqlalchemy.orm import aliased

from app import db
from app.models.multimedia import (
    MultimediaDiscoveredFile as Entry,
    MultimediaDiscoveryJob as Discovery,
    MultimediaDuplicateReview as Review,
    MultimediaFile as Inventory,
    MultimediaFolder as Folder,
    MultimediaMetadata as Metadata,
    MultimediaRoot as Root,
)
from app.services.duplicate_review import exact_indexed_condition, review_decision_condition
from app.services.multimedia_metadata_view import get_file_metadata, metadata_state
from app.services.multimedia_places import nearby_place
from app.services.multimedia_operation_lock import paths_overlap
from app.services.visual_hashing import VISUAL_HASH_VERSION


MEDIA_TYPES = ('image', 'video', 'audio', 'other')
ANALYSIS_STATES = ('pending', 'current', 'no_metadata', 'outdated', 'error', 'not_applicable')
MAX_ID = 2**63 - 1
METADATA_FIELDS = (
    'file_type', 'camera_make', 'camera_model', 'lens_model', 'width', 'height',
    'orientation', 'iso', 'aperture', 'exposure_seconds', 'focal_length_mm',
    'captured_at', 'captured_at_utc', 'capture_source', 'capture_timezone',
    'capture_offset', 'latitude', 'longitude', 'altitude_m', 'duration_seconds',
    'frame_rate', 'rotation', 'video_codec', 'audio_codec', 'audio_channels',
)


class ExplorerNotFound(LookupError):
    pass


class ExplorerGenerationChanged(ValueError):
    pass


def _snapshots():
    root_folder = select(Folder.id).where(
        Folder.root_id == Root.id, Folder.discovery_generation == Root.active_generation,
        Folder.parent_id.is_(None), Folder.path == Root.root_path,
        Folder.discovery_status == 'completed', Folder.error_count == 0,
    ).correlate(Root).scalar_subquery()
    completed_job = select(func.max(Discovery.id)).where(
        Discovery.root_id == Root.id, Discovery.generation == Root.active_generation,
        Discovery.status == 'completed', Discovery.file_manifest_version == 1,
        Discovery.folders_total > 0, Discovery.folders_processed == Discovery.folders_total,
        Discovery.folders_with_errors == 0, root_folder.is_not(None),
    ).correlate(Root).scalar_subquery()
    return select(
        Root.id.label('root_id'), Root.active_generation.label('generation'),
        Root.root_path, Root.label, Root.location_type, Root.availability_status,
        Root.last_checked_at, Discovery.finished_at.label('discovered_at'),
        Discovery.include_subfolders, Root.include_subfolders.label('registered_subfolders'),
        Discovery.id.label('job_id'),
        case((Discovery.id.is_not(None), root_folder)).label('folder_id'),
    ).outerjoin(Discovery, Discovery.id == completed_job).cte('explorer_roots')


def roots():
    state = _snapshots()
    return [
        {**row, 'consultable': row['job_id'] is not None}
        for row in db.session.execute(
            select(state).order_by(func.lower(state.c.label), state.c.root_id)
        ).mappings()
    ]


def _scope_item(model, item_id, root_id, generation):
    if not 1 <= item_id <= MAX_ID:
        raise ExplorerNotFound()
    item = db.session.get(model, item_id)
    if item is None:
        if root_id is not None and generation is not None:
            root = db.session.get(Root, root_id)
            if root is not None and root.active_generation != generation:
                raise ExplorerGenerationChanged()
        raise ExplorerNotFound()
    if root_id is not None and item.root_id != root_id:
        raise ExplorerNotFound()
    state = _snapshots()
    snapshot = db.session.execute(select(state).where(
        state.c.root_id == item.root_id,
    )).mappings().one_or_none()
    if snapshot is None:
        raise ExplorerNotFound()
    if item.discovery_generation != snapshot['generation'] or (
        generation is not None and generation != snapshot['generation']
    ):
        raise ExplorerGenerationChanged()
    if snapshot['job_id'] is None:
        raise ExplorerNotFound()
    return item, snapshot


def _valid_folder(entry):
    return select(Folder.id).where(
        Folder.id == entry.folder_id, Folder.root_id == entry.root_id,
        Folder.discovery_generation == entry.discovery_generation,
        Folder.discovery_status == 'completed', Folder.error_count == 0,
    ).correlate(entry).exists()


def _folders(folder, include_descendants):
    scope = select(Folder.id).where(Folder.id == folder.id)
    if not include_descendants:
        return scope
    tree = scope.cte('explorer_subtree', recursive=True)
    # UNION also terminates if a manually damaged tree contains a cycle.
    tree = tree.union(select(Folder.id).select_from(tree).join(Folder, and_(
        Folder.parent_id == tree.c.id, Folder.root_id == folder.root_id,
        Folder.discovery_generation == folder.discovery_generation,
    )).where(
        # Evaluate status after the (root, generation, parent) index lookup.
        case((Folder.discovery_status == 'completed', Folder.error_count), else_=1) == 0,
    ))
    return select(tree.c.id)


def _folder_dict(folder):
    return {
        'id': folder.id, 'root_id': folder.root_id, 'generation': folder.discovery_generation,
        'parent_id': folder.parent_id, 'name': folder.name,
        'path': folder.path, 'relative_path': folder.relative_path,
        'files_direct': folder.direct_file_count, 'media_direct': folder.direct_media_file_count,
        'subfolders_direct': folder.direct_subfolder_count,
        'has_children': folder.direct_subfolder_count > 0,
        'discovered_at': folder.last_discovered_at,
    }


def _page(query, sort, id_column, limit, marker, descending):
    if marker is not None:
        value, previous_id = marker
        if value is None:
            query = query.where(sort.is_(None), id_column > previous_id)
        else:
            later = sort < value if descending else sort > value
            query = query.where(or_(sort.is_(None), later, and_(sort == value, id_column > previous_id)))
    return db.session.execute(query.order_by(
        sort.is_(None), sort.desc() if descending else sort.asc(), id_column,
    ).limit(limit + 1)).all()


def children(folder, limit, marker):
    sort = func.lower(Folder.name)
    query = select(Folder, sort).where(
        Folder.parent_id == folder.id, Folder.root_id == folder.root_id,
        Folder.discovery_generation == folder.discovery_generation,
        Folder.discovery_status == 'completed', Folder.error_count == 0,
    )
    rows = _page(query, sort, Folder.id, limit, marker, False)
    next_marker = [rows[limit - 1][1], rows[limit - 1][0].id] if len(rows) > limit else None
    return [_folder_dict(row[0]) for row in rows[:limit]], next_marker


def folder_scope(folder_id, root_id, generation):
    folder, snapshot = _scope_item(Folder, folder_id, root_id, generation)
    if folder.discovery_status != 'completed' or folder.error_count:
        raise ExplorerNotFound()
    return folder, snapshot


def find_active_folder(root_id, generation, relative_path):
    root = db.session.get(Root, root_id) if root_id else None
    if root is None:
        raise ExplorerNotFound()
    if generation is None or generation != root.active_generation:
        raise ExplorerGenerationChanged()
    folder_id = db.session.scalar(select(Folder.id).where(
        Folder.root_id == root_id, Folder.discovery_generation == generation,
        Folder.relative_path == relative_path,
    ))
    if folder_id is None:
        raise ExplorerNotFound()
    folder, _ = folder_scope(folder_id, root_id, generation)
    return _folder_dict(folder)


def folder_ids(folder, snapshot, descendants=True):
    return _folders(folder, descendants and snapshot['include_subfolders'])


def folder_paths(folder, snapshot):
    return list(db.session.scalars(select(Folder.path).where(
        Folder.id.in_(folder_ids(folder, snapshot)),
    )))


def _active_entries(entry, state):
    return and_(
        entry.root_id == state.c.root_id, entry.discovery_generation == state.c.generation,
        state.c.job_id.is_not(None), _valid_folder(entry),
    )


def _conflict(entry, state):
    other = aliased(Entry)
    # Probe the unique (root, generation, path) key for each other active root.
    # Joining first lets SQLite scan that root's entire manifest per entry.
    different_observation = select(other.id).where(
        _active_entries(other, state), other.path == entry.path,
        or_(other.stat_error.is_not(None), other.size_bytes.is_distinct_from(entry.size_bytes),
            other.mtime_ns.is_distinct_from(entry.mtime_ns),
            other.media_type.is_distinct_from(entry.media_type)),
    ).correlate(entry, state).exists()
    return select(state.c.root_id).where(
        state.c.root_id != entry.root_id, state.c.job_id.is_not(None), different_observation,
    ).correlate(entry).exists()


def _compatible(entry):
    return and_(
        entry.stat_error.is_(None), entry.size_bytes == Inventory.size_bytes,
        entry.mtime_ns == Inventory.mtime_ns,
    )


def _observations(entry, state, *, check_conflict=True):
    conflict = (_conflict(entry, state) if check_conflict else false()).label('conflict')
    valid_snapshot = and_(
        entry.stat_error.is_(None), entry.size_bytes.is_not(None), entry.mtime_ns.is_not(None),
        ~conflict,
    )
    sha_current = and_(_compatible(entry), exact_indexed_condition(), valid_snapshot)
    sha = case(
        (entry.media_type.is_(None), 'not_applicable'),
        (Inventory.id.is_(None), 'pending'),
        (sha_current, 'current'),
        (and_(Inventory.status == 'error', ~conflict), 'error'),
        else_='outdated',
    ).label('sha_state')
    meta = metadata_state(entry, or_(~valid_snapshot, and_(
        Metadata.sha256.is_not(None),
        or_(~func.coalesce(sha_current, False), Metadata.sha256 != Inventory.sha256),
    )))
    # The visual signature starts with size and mtime, followed by device identity.
    signature = cast(entry.size_bytes, String) + ':' + cast(entry.mtime_ns, String) + ':%'
    visual = case(
        (entry.media_type.is_distinct_from('image'), 'not_applicable'),
        (Inventory.visual_status.is_(None), 'pending'),
        (or_(~valid_snapshot, ~func.coalesce(_compatible(entry), False)), 'outdated'),
        (Inventory.visual_status == 'error', 'error'),
        (and_(Inventory.visual_status == 'indexed', Inventory.visual_algorithm_version == VISUAL_HASH_VERSION,
              Inventory.visual_phash.op('GLOB')('[0-9a-f]' * 16),
              Inventory.visual_dhash.op('GLOB')('[0-9a-f]' * 16),
              Inventory.visual_signature.like(signature)), 'current'),
        else_='outdated',
    ).label('visual_state')
    return sha, meta, visual, conflict


def _joined(query, entry):
    return query.outerjoin(Inventory, Inventory.path == entry.path).outerjoin(Metadata, and_(
        Metadata.path == entry.path, Metadata.origin == 'embedded',
    ))


def _scoped_entries(folder, descendants, state):
    if folder is not None:
        return Entry, select(Entry).where(
            Entry.root_id == folder.root_id, Entry.discovery_generation == folder.discovery_generation,
            Entry.folder_id.in_(_folders(folder, descendants)),
        )
    ranked = select(
        Entry.id, Entry.root_id, Entry.discovery_generation, Entry.folder_id,
        Entry.filename, Entry.extension, Entry.path, Entry.media_type,
        Entry.size_bytes, Entry.mtime_ns, Entry.stat_error,
        func.row_number().over(
            partition_by=Entry.path,
            order_by=(Entry.stat_error.is_not(None), state.c.discovered_at.desc(),
                      func.length(state.c.root_path).desc(), Entry.id),
        ).label('path_rank'),
    ).join(state, _active_entries(Entry, state)).subquery()
    entry = aliased(Entry, ranked)
    return entry, select(entry).where(ranked.c.path_rank == 1)


def _modified_at(mtime_ns):
    if mtime_ns is None:
        return None
    seconds, nanos = divmod(mtime_ns, 1_000_000_000)
    return datetime.fromtimestamp(seconds, timezone.utc).replace(microsecond=nanos // 1000).isoformat()


def _file_dict(row):
    fields = dict(row._mapping)
    lat, lon = fields.pop('gps_lat'), fields.pop('gps_lon')
    if fields['has_gps'] and not fields['location_name']:
        fields['location_name'] = nearby_place(lat, lon)
    fields['media_type'] = fields['media_type'] or 'other'
    fields['modified_at'] = _modified_at(fields.pop('mtime_ns'))
    return fields


def _file_projection(entry, sha, meta, visual, conflict):
    return (
        entry.id, entry.root_id, entry.discovery_generation.label('generation'), entry.folder_id,
        entry.filename.label('name'), entry.extension, entry.path, entry.media_type,
        entry.size_bytes, entry.mtime_ns, sha, meta.label('metadata_state'), visual, conflict,
        case((meta == 'current', Metadata.captured_at)).label('captured_at'),
        case((meta == 'current', Metadata.width)).label('width'),
        case((meta == 'current', Metadata.height)).label('height'),
        case((meta == 'current', func.json_extract(Metadata.payload, '$.location_name'))).label('location_name'),
        Metadata.latitude.label('gps_lat'), Metadata.longitude.label('gps_lon'),
        case((and_(meta == 'current', Metadata.latitude.between(-90, 90),
                   Metadata.longitude.between(-180, 180)), True), else_=False).label('has_gps'),
    )


def files(folder, descendants, filters, order, descending, limit, marker):
    state = _snapshots()
    entry, scope = _scoped_entries(folder, descendants, state)
    sha, meta, visual, conflict = _observations(entry, state)
    order_columns = {
        'name': func.lower(entry.filename), 'extension': entry.extension,
        'type': func.coalesce(entry.media_type, 'other'), 'size': entry.size_bytes,
        'modified': entry.mtime_ns, 'sha': sha, 'metadata': meta, 'visual': visual,
    }
    sort = order_columns[order]
    query = _joined(scope.with_only_columns(
        *_file_projection(entry, sha, meta, visual, conflict), sort.label('sort_value'),
    ), entry)
    if filters.get('q'):
        query = query.where(entry.filename.icontains(filters['q'], autoescape=True))
    for key, column in (
        ('type', order_columns['type']), ('sha', sha), ('metadata', meta), ('visual', visual),
    ):
        if key in filters:
            query = query.where(column == filters[key])
    rows = _page(query, sort, entry.id, limit, marker, descending)
    next_marker = [rows[limit - 1].sort_value, rows[limit - 1].id] if len(rows) > limit else None
    items = [_file_dict(row) for row in rows[:limit]]
    for item in items:
        item.pop('sort_value')
    return items, next_marker


def snapshot_key():
    state = _snapshots()
    return [list(row) for row in db.session.execute(
        select(state.c.root_id, state.c.generation).where(
            state.c.job_id.is_not(None),
        ).order_by(state.c.root_id)
    )]


def analysis_sources():
    state = _snapshots()
    rows = db.session.execute(select(
        Folder.id, Folder.root_id, Folder.discovery_generation, Folder.path,
        state.c.root_path, state.c.label, state.c.include_subfolders,
    ).join(state, and_(Folder.root_id == state.c.root_id,
                       Folder.discovery_generation == state.c.generation)).where(
        state.c.job_id.is_not(None),
    ))
    sources = []
    for row in rows:
        relative = row.path[len(row.root_path):].replace('\\', '/').strip('/')
        sources.append({
            'folder_id': row.id, 'root_id': row.root_id, 'generation': row.discovery_generation,
            'relative_path': relative, 'path': row.path, 'include_subfolders': row.include_subfolders,
            'label': row.label + (' / ' + relative.replace('/', ' / ') if relative else ''),
        })
    return sorted(sources, key=lambda source: source['label'].casefold())


def scan_inventory(paths, *, descendants, sha_only=False):
    """Match saved scan paths to promoted folders, reading each selected folder once."""
    def key(path):
        if not path:
            return None
        if ntpath.splitdrive(path)[0] or '\\' in path:
            return ntpath.normcase(ntpath.normpath(path))
        return os.path.normcase(os.path.normpath(path))

    wanted = {key(path) for path in paths.values()}
    if not wanted:
        return {}
    state = _snapshots().prefix_with('MATERIALIZED')
    folders = db.session.execute(select(
        Folder.id, Folder.parent_id, Folder.path, Folder.root_id, Folder.discovery_generation,
        Folder.direct_file_count, state.c.include_subfolders, state.c.root_path,
    ).join(state, and_(Folder.root_id == state.c.root_id,
                       Folder.discovery_generation == state.c.generation)).where(
        state.c.job_id.is_not(None), Folder.discovery_status == 'completed', Folder.error_count == 0,
    ).order_by(state.c.discovered_at.desc(), Folder.root_id)).all()
    matches, roots_by_id = {}, {}
    for folder in folders:
        # Rows are newest first. Count a folder only once across overlapping libraries.
        matches.setdefault(key(folder.path), folder)
        roots_by_id[folder.root_id] = (folder.discovery_generation, folder.root_path)

    totals = {}
    targets = defaultdict(list)
    batches = defaultdict(list)
    for path, folder in matches.items():
        module = ntpath if ntpath.splitdrive(path)[0] else os.path
        current = path
        while current:
            if current in wanted:
                if current not in totals:
                    exact = matches.get(current)
                    totals[current] = Counter(
                        files=0, media=0, sha=0, exif=0, images=0, visual=0,
                        partial=exact is None, direct_only=bool(descendants and exact and not exact.include_subfolders),
                    )
                counts = totals[current]
                if current != path and counts['direct_only']:
                    counts['partial'] = True
                    counts['direct_only'] = False
                counts['files'] += folder.direct_file_count
                if not targets[folder.id]:
                    batches[folder.root_id].append(folder.id)
                targets[folder.id].append(counts)
            parent = module.dirname(current)
            if not descendants or parent == current:
                break
            current = parent

    for root_id, ids in batches.items():
        generation, root_path = roots_by_id[root_id]
        overlap = any(other != root_id and paths_overlap(root_path, path)
                      for other, (_, path) in roots_by_id.items())
        sha, meta, visual, _ = _observations(Entry, state, check_conflict=overlap)
        for offset in range(0, len(ids), 400):
            scope = (
                Entry.root_id == root_id, Entry.discovery_generation == generation,
                Entry.folder_id.in_(ids[offset:offset + 400]), Entry.media_type.is_not(None),
            )
            if sha_only:
                query = select(Entry.folder_id, func.count(), func.count().filter(sha == 'current')).select_from(Entry).outerjoin(
                    Inventory, Inventory.path == Entry.path,
                ).where(*scope).group_by(Entry.folder_id)
                for fid, media, valid in db.session.execute(query):
                    for counts in targets[fid]:
                        counts.update(media=media, sha=valid)
                continue
            observed = _joined(select(
                Entry.folder_id, Entry.media_type, sha, meta, visual,
            ), Entry).where(*scope).cte('scan_results').prefix_with('MATERIALIZED').c
            image = and_(observed.media_type == 'image', observed.sha_state == 'current')
            query = select(
                observed.folder_id, func.count().label('media'),
                func.count().filter(observed.sha_state == 'current').label('sha'),
                func.count().filter(observed.state.in_(('current', 'no_metadata'))).label('exif'),
                func.count().filter(image).label('images'),
                func.count().filter(image, observed.visual_state == 'current').label('visual'),
            ).group_by(observed.folder_id)
            for row in db.session.execute(query).mappings():
                for counts in targets[row.folder_id]:
                    counts.update({k: row[k] for k in ('media', 'sha', 'exif', 'images', 'visual')})
    if descendants and not sha_only:
        for path, counts in totals.items():
            exact = matches.get(path)
            if exact:
                counts.update(folder_id=exact.id, root_id=exact.root_id, generation=exact.discovery_generation)
    return {ident: totals.get(key(path)) for ident, path in paths.items()}


def inventory_changes(folder, snapshot, descendants):
    """Compare directory entries with the active manifest without opening files."""
    from app.services import multimedia_folder_discovery as discovery

    base, root_id, generation = folder.path, folder.root_id, folder.discovery_generation
    recursive = descendants and snapshot['include_subfolders']
    ids = folder_ids(folder, snapshot, recursive)
    scope = select(Folder.id, Folder.path).where(Folder.id.in_(ids))
    folders = {os.path.normcase(os.path.normpath(path)): key for key, path in db.session.execute(scope)}
    manifest = select(Entry.folder_id, Entry.filename, Entry.size_bytes, Entry.mtime_ns).where(
        Entry.root_id == root_id, Entry.discovery_generation == generation)
    # The generation index already covers the entire library. For a subtree,
    # reuse the resolved IDs instead of walking the recursive CTE again.
    if not recursive or folder.id != snapshot['folder_id']:
        # Keep large subtrees below SQLite's parameter limit.
        manifest = manifest.where(Entry.folder_id.in_(folders.values() if len(folders) <= 900 else ids))
    files = {key: {} for key in folders.values()}
    for key, name, size, stamp in db.session.connection().execute(manifest):
        if key in files:
            files[key][name] = (size, stamp)
    db.session.rollback()

    changes = {kind: dict(count=0, paths=[]) for kind in (
        'new_files', 'new_folders', 'modified', 'missing_files', 'missing_folders')}

    def record(kind, path):
        group = changes[kind]
        group['count'] += 1
        if len(group['paths']) < 20:
            group['paths'].append(os.path.relpath(path, base))

    if discovery._root_contains_link(Path(base)):
        raise OSError()
    pending = [base]
    scanned = checked = 0
    while pending:
        path = pending.pop()
        # Ancestors were checked on descent. Check each child just before opening it.
        if path != base and discovery._is_link_or_junction(Path(path)):
            continue
        key = folders.pop(os.path.normcase(os.path.normpath(path)), None)
        if key is None:
            record('new_folders', path)
        known = files.pop(key, {})
        with os.scandir(path) as entries:
            for entry in entries:
                if entry.is_dir(follow_symlinks=False):
                    if recursive and not discovery.is_excluded_directory(entry.name):
                        pending.append(entry.path)
                elif entry.is_file(follow_symlinks=False) and not discovery.is_excluded_file(entry.name):
                    previous = known.pop(entry.name, None)
                    if previous is None:
                        record('new_files', entry.path)
                    else:
                        stat = discovery._stat_discovered_file(entry)
                        if previous != (stat.st_size, stat.st_mtime_ns):
                            record('modified', entry.path)
                    checked += 1
                    if checked % 4096 == 0:
                        yield dict(scanned=scanned, checked=checked)
        for name in known:
            record('missing_files', os.path.join(path, name))
        scanned += 1
        if scanned % 100 == 0:
            yield dict(scanned=scanned, checked=checked)

    if not os.path.isdir(base):
        raise OSError()
    if db.session.scalar(select(Root.active_generation).where(Root.id == root_id)) != generation:
        raise ExplorerGenerationChanged()
    for path, key in folders.items():
        record('missing_folders', path)
        for name in files.get(key, {}):
            record('missing_files', os.path.join(path, name))
    yield dict(scanned=scanned, checked=checked, changes=changes, recursive=recursive)


def inventory_coverage(folder, snapshot, *, descendants=True, page_size=4096):
    for update in inventory_updates(folder, snapshot, descendants=descendants, page_size=page_size):
        if 'accumulated' in update:
            return update


def inventory_updates(folder, snapshot, *, descendants=True, page_size=4096):
    """Read each scoped manifest page once, including image counts and analysis states."""
    state = _snapshots().prefix_with('MATERIALIZED')
    root_id, generation, folder_id, path = (
        folder.root_id, folder.discovery_generation, folder.id, folder.path,
    )
    folders = db.session.execute(select(
        Folder.id, Folder.direct_file_count, Folder.direct_media_file_count,
    ).where(Folder.id.in_(folder_ids(folder, snapshot, descendants))).order_by(Folder.id)).all()
    scoped = [row.id for row in folders]
    totals = dict(folders=len(scoped), files=sum(row.direct_file_count for row in folders),
                  media=sum(row.direct_media_file_count for row in folders))
    other_roots = db.session.execute(select(state.c.root_path).where(
        state.c.root_id != root_id, state.c.job_id.is_not(None),
    )).scalars()
    check_conflict = any(paths_overlap(path, other) for other in other_roots)
    db.session.rollback()
    coverage = {key: dict.fromkeys(ANALYSIS_STATES, 0) for key in ('sha', 'metadata', 'visual')}
    yield dict(totals, processed=0)
    files = images = warning_count = 0
    latest = dict.fromkeys(coverage)
    visual_eligible = dict.fromkeys(ANALYSIS_STATES, 0)
    visual_outside_scope = 0
    # Limit the indexed manifest read before joining results. Release the SQLite
    # reader between pages so a writer can commit in rollback-journal mode.
    for offset in range(0, len(scoped), 256):
        batch = scoped[offset:offset + 256]
        last_id = 0
        while batch:
            page = select(
                Entry.id, Entry.folder_id, Entry.root_id, Entry.path, Entry.media_type,
                Entry.stat_error, Entry.size_bytes, Entry.mtime_ns,
            ).where(Entry.root_id == root_id, Entry.discovery_generation == generation)
            if last_id:
                # Finish the split folder with an index seek, even for very large folders.
                page = page.where(Entry.folder_id == batch[0], Entry.id > last_id)
            else:
                page = page.where(Entry.folder_id.in_(batch))
            page = page.order_by(Entry.folder_id, Entry.id).limit(page_size)
            entry = aliased(Entry, page.cte('manifest_page').prefix_with('MATERIALIZED'))
            sha, meta, visual, _ = _observations(entry, state, check_conflict=check_conflict)
            observed = _joined(select(
                entry.folder_id, entry.id, entry.media_type, sha, meta, visual,
                Metadata.processed_at, Inventory.indexed_at, Inventory.visual_analyzed_at,
                Inventory.visual_status.is_not(None).label('has_visual'),
                func.json_extract(Metadata.payload, '$.warning_count').label('warnings'),
            ), entry).cte('observed').prefix_with('MATERIALIZED').c
            fields = (observed.folder_id, observed.media_type, observed.sha_state,
                      observed.state, observed.visual_state, observed.has_visual)
            groups = db.session.execute(select(
                *fields, func.max(observed.id), func.count(), func.sum(observed.warnings),
                func.max(observed.processed_at), func.max(observed.indexed_at),
                func.max(observed.visual_analyzed_at),
            ).group_by(*fields)).all()
            db.session.rollback()
            count = 0
            end = (0, 0)
            for fid, kind, sha_state, meta_state, visual_state, stored, row_id, items, notices, processed, indexed, analyzed in groups:
                end = max(end, (fid, row_id))
                count += items
                images += items if kind == 'image' else 0
                if kind == 'image' and sha_state == 'current':
                    visual_eligible[visual_state] += items
                elif kind == 'image' and stored:
                    visual_outside_scope += items
                else:
                    visual_state = 'not_applicable'
                for key, status in zip(coverage, (sha_state, meta_state, visual_state)):
                    coverage[key][status] += items
                if kind is None:
                    continue
                if meta_state in ('current', 'no_metadata', 'error'):
                    warning_count += notices or 0
                for key, stamp in (('sha', indexed), ('metadata', processed), ('visual', analyzed)):
                    if stamp is not None and (latest[key] is None or stamp > latest[key]):
                        latest[key] = stamp
            files += count
            if count:
                yield dict(totals, processed=files)
            if count == page_size:
                batch = batch[batch.index(end[0]):]
                last_id = end[1]
            elif last_id:
                batch = batch[1:]
                last_id = 0
            else:
                break

    # Coverage is read in short pages, but can never represent a superseded generation.
    folder_scope(folder_id, root_id, generation)
    db.session.rollback()
    yield {
        'root': dict(snapshot),
        'accumulated': {
            'subfolders': len(scoped) - 1, 'files': files, 'types': {'other': coverage['sha']['not_applicable'], 'image': images},
            'coverage': coverage, 'metadata_warnings': warning_count,
            'metadata_last_processed': latest['metadata'], 'last_result_at': latest,
            'visual_applicable': sum(visual_eligible.values()),
            'visual_eligible_coverage': visual_eligible, 'visual_outside_scope': visual_outside_scope,
        },
        'read_at': datetime.now(timezone.utc),
    }


def inventory_image_count(folder, snapshot, *, descendants=True):
    """Count immutable manifest image types in bounded reads."""
    from app import cache

    root_id, generation, folder_id = folder.root_id, folder.discovery_generation, folder.id
    key = f"inventory-images:{db.engine.url.database}:{snapshot['job_id']}:{folder_id}:{descendants}"
    cached = cache.get(key) if 'cache' in current_app.extensions else None
    if cached is not None:
        return cached
    scoped = sorted(db.session.scalars(folder_ids(folder, snapshot, descendants)))
    db.session.rollback()
    position = tuple_(Entry.folder_id, Entry.id)
    total = 0
    page_size = 4096
    for offset in range(0, len(scoped), 256):
        cursor = (0, 0)
        while True:
            rows = db.session.execute(select(Entry.folder_id, Entry.id, Entry.media_type).where(
                Entry.root_id == root_id, Entry.discovery_generation == generation,
                Entry.folder_id.in_(scoped[offset:offset + 256]), position > cursor,
            ).order_by(Entry.folder_id, Entry.id).limit(page_size)).all()
            db.session.rollback()
            total += sum(row.media_type == 'image' for row in rows)
            if len(rows) < page_size:
                break
            cursor = rows[-1].folder_id, rows[-1].id
    folder_scope(folder_id, root_id, generation)
    if 'cache' in current_app.extensions:
        cache.set(key, total, timeout=3600)
    return total


def folder_summary(folder, snapshot):
    state = _snapshots().prefix_with('MATERIALIZED')
    entry, scope = _scoped_entries(folder, snapshot['include_subfolders'], state)
    other_roots = db.session.execute(select(state.c.root_path).where(
        state.c.root_id != folder.root_id, state.c.job_id.is_not(None),
    )).scalars()
    sha, meta, visual, _ = _observations(
        entry, state, check_conflict=any(paths_overlap(folder.path, other) for other in other_roots),
    )
    observations = _joined(scope.with_only_columns(
        (entry.folder_id == folder.id).label('direct'),
        func.coalesce(entry.media_type, 'other').label('kind'),
        sha, meta, visual, entry.size_bytes,
    ), entry).cte('folder_observations').prefix_with('MATERIALIZED')
    columns = observations.c
    groups = (columns.direct, columns.kind, columns.sha_state, columns.state, columns.visual_state)
    rows = db.session.execute(select(
        *groups, func.count(), func.sum(columns.size_bytes),
        func.count() - func.count(columns.size_bytes),
    ).group_by(*groups))
    def totals():
        return {
            'files': 0, 'size_bytes': 0, 'unknown_sizes': 0,
            'types': dict.fromkeys(MEDIA_TYPES, 0),
            'coverage': {key: dict.fromkeys(ANALYSIS_STATES, 0) for key in ('sha', 'metadata', 'visual')},
        }
    summary = {'direct': totals(), 'accumulated': totals()}
    for is_direct, kind, sha_state, meta_state, visual_state, count, size, unknown in rows:
        for bucket in summary.values() if is_direct else (summary['accumulated'],):
            bucket['files'] += count
            bucket['size_bytes'] += size or 0
            bucket['unknown_sizes'] += unknown
            bucket['types'][kind] += count
            for key, status in zip(('sha', 'metadata', 'visual'), (sha_state, meta_state, visual_state)):
                bucket['coverage'][key][status] += count
    summary['direct']['subfolders'] = folder.direct_subfolder_count
    summary['accumulated']['subfolders'] = db.session.scalar(
        select(func.count()).select_from(_folders(folder, snapshot['include_subfolders']).subquery())
    ) - 1
    ancestors = select(Folder.id, Folder.parent_id).where(Folder.id == folder.id).cte('ancestors', recursive=True)
    ancestors = ancestors.union(select(Folder.id, Folder.parent_id).join(
        ancestors, Folder.id == ancestors.c.parent_id,
    ).where(Folder.root_id == folder.root_id, Folder.discovery_generation == folder.discovery_generation))
    crumbs = {item.id: item for item in db.session.scalars(
        select(Folder).where(Folder.id.in_(select(ancestors.c.id)))
    )}
    trail = []
    current = folder
    while current is not None and current.id in crumbs:
        trail.append(_folder_dict(crumbs.pop(current.id)))
        current = crumbs.get(current.parent_id)
    return {'folder': _folder_dict(folder), 'breadcrumbs': trail[::-1], 'root': dict(snapshot), **summary}


def _exact_count(digest):
    state = _snapshots()
    member = select(Entry.id).join(state, _active_entries(Entry, state)).where(
        Entry.path == Inventory.path, Entry.media_type.is_not(None),
        _compatible(Entry), ~_conflict(Entry, state),
    ).correlate(Inventory).exists()
    return db.session.scalar(select(func.count()).select_from(Inventory).where(
        Inventory.sha256 == digest, exact_indexed_condition(), member,
    ))


def image_source(file_id, root_id, generation):
    from app.services.duplicate_review import validated_media_path

    entry, snapshot = _scope_item(Entry, file_id, root_id, generation)
    if entry.media_type != 'image' or entry.stat_error or entry.size_bytes is None or entry.mtime_ns is None:
        raise ExplorerNotFound()
    folder_scope(entry.folder_id, entry.root_id, entry.discovery_generation)
    if not Path(entry.path).is_relative_to(Path(snapshot['root_path'])):
        raise ExplorerNotFound()
    digest = db.session.scalar(select(Inventory.sha256).where(
        Inventory.path == entry.path, Inventory.size_bytes == entry.size_bytes,
        Inventory.mtime_ns == entry.mtime_ns, exact_indexed_condition(),
    ))
    db.session.expunge(entry)
    db.session.rollback()
    return validated_media_path(current_app.config, entry), digest


def render_original(source):
    """Render formats without native browser support at full resolution in memory."""
    from io import BytesIO
    from PIL import Image, ImageOps
    from config import RAW_EXTENSIONS

    output = BytesIO()
    limit = int(current_app.config.get('VISUAL_MAX_IMAGE_PIXELS', 40000000))
    if source.suffix.lower() in RAW_EXTENSIONS:
        import rawpy
        try:
            with rawpy.imread(str(source)) as raw:
                if raw.sizes.width * raw.sizes.height > limit:
                    raise ValueError('image_too_large')
                with Image.fromarray(raw.postprocess(use_camera_wb=True, output_bps=8)) as image:
                    image.save(output, 'PNG', compress_level=1)
        except rawpy.LibRawError as exc:
            raise ValueError('invalid_raw') from exc
    else:
        with Image.open(source) as image:
            if image.width * image.height > limit:
                raise ValueError('image_too_large')
            ImageOps.exif_transpose(image).convert('RGB').save(output, 'PNG', compress_level=1)
    output.seek(0)
    return output


def file_detail(file_id, root_id, generation, folder_id, descendants):
    item, snapshot = _scope_item(Entry, file_id, root_id, generation)
    if folder_id is not None:
        folder, _ = folder_scope(folder_id, item.root_id, snapshot['generation'])
        allowed = _folders(folder, descendants and snapshot['include_subfolders'])
    else:
        allowed = select(Folder.id).where(Folder.id == item.folder_id)
    sha, meta, visual, conflict = _observations(Entry, _snapshots())
    query = _joined(select(
        *_file_projection(Entry, sha, meta, visual, conflict),
        Inventory.sha256, Inventory.indexed_at, Inventory.error_message,
        Inventory.visual_phash, Inventory.visual_dhash, Inventory.visual_analyzed_at,
        Inventory.visual_algorithm_version, Inventory.visual_error,
        Review.decision, Review.updated_at.label('reviewed_at'),
    ).where(Entry.id == file_id, Entry.folder_id.in_(allowed), _valid_folder(Entry)), Entry)
    row = db.session.execute(query.outerjoin(Review, review_decision_condition())).one_or_none()
    if row is None:
        raise ExplorerNotFound()
    result = _file_dict(row)
    digest = result.pop('sha256')
    if row.sha_state != 'current':
        digest = None
    count = _exact_count(digest) if digest else 0
    sha_error = result.pop('error_message')
    result['sha'] = {
        'digest': digest, 'indexed_at': result.pop('indexed_at'),
        'error': sha_error if row.sha_state == 'error' else None,
    }
    phash, dhash, visual_error = (result.pop(key) for key in ('visual_phash', 'visual_dhash', 'visual_error'))
    result['visual'] = {
        'phash': phash if row.visual_state == 'current' else None,
        'dhash': dhash if row.visual_state == 'current' else None,
        'version': result.pop('visual_algorithm_version'),
        'analyzed_at': result.pop('visual_analyzed_at'),
        'error': visual_error if row.visual_state == 'error' else None,
    }
    decision, reviewed_at = result.pop('decision'), result.pop('reviewed_at')
    result['duplicates'] = {
        'file_count': count, 'has_duplicates': count > 1,
        'decision': decision if digest else None,
        'decision_updated_at': reviewed_at if digest else None,
    }
    result['availability'] = snapshot['availability_status']
    result['last_checked_at'] = snapshot['last_checked_at']
    result['stat_error'] = item.stat_error
    result['discovered_at'] = item.created_at
    result['metadata'] = None
    stored = get_file_metadata(file_id) if row.metadata_state in ('current', 'no_metadata', 'error') else None
    if stored is not None:
        metadata = stored[1]
        result['metadata'] = {
            'processed_at': metadata.processed_at, 'profile_version': metadata.profile_version,
            'exiftool_version': metadata.exiftool_version, 'error_code': metadata.error_code,
            'warning_count': (metadata.payload or {}).get('warning_count', 0),
        }
        if row.metadata_state == 'current':
            result['metadata'].update({key: getattr(metadata, key) for key in METADATA_FIELDS})
            if not row.has_gps:
                result['metadata'].update(latitude=None, longitude=None, altitude_m=None)
            result['metadata']['payload'] = metadata.payload
    return result
