"""Extract and persist metadata from a validated active manifest."""

from datetime import datetime, timezone
from itertools import islice
import json
import math
import os
from pathlib import Path
import re
import stat
from time import monotonic

from flask import current_app
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from app.services.multimedia_diagnostics import classify_warning
from app.services.multimedia_places import nearby_place

from app import db
from app.models.multimedia import MultimediaDiscoveryJob, MultimediaFile, MultimediaMetadata, MultimediaRoot
from app.services.multimedia_indexer import (
    _iter_discovered_files,
    _manifest_path,
    _validate_discovery_manifest,
    _validate_manifest_file_path,
    valid_sha256_condition,
)
from scripts.diagnostico_exiftool import capture_dates, extract_batch, run_exiftool, tag_name

PROFILE_VERSION = 1
MAX_RECORD_BYTES = 16 * 1024
MAX_BATCH_BYTES = 1024 * 1024
REUSABLE = ('processed', 'no_metadata')
STRING_FIELDS = {
    'file_type': (32, ('FileType',)),
    'camera_make': (128, ('Make',)),
    'camera_model': (128, ('Model',)),
    'lens_model': (256, ('LensModel', 'Lens', 'LensID')),
    'video_codec': (64, ('VideoCodec', 'CompressorID', 'CompressorName')),
    'audio_codec': (64, ('AudioCodec', 'AudioFormat')),
}
NUMBER_FIELDS = {
    'width': ('ImageWidth', 'ExifImageWidth', 'SourceImageWidth'),
    'height': ('ImageHeight', 'ExifImageHeight', 'SourceImageHeight'),
    'orientation': ('Orientation',),
    'iso': ('ISO',),
    'aperture': ('FNumber', 'Aperture'),
    'exposure_seconds': ('ExposureTime', 'ShutterSpeed'),
    'focal_length_mm': ('FocalLength',),
    'latitude': ('GPSLatitude',),
    'longitude': ('GPSLongitude',),
    'altitude_m': ('GPSAltitude',),
    'duration_seconds': ('Duration', 'MediaDuration', 'TrackDuration'),
    'frame_rate': ('VideoFrameRate',),
    'rotation': ('Rotation',),
    'audio_channels': ('AudioChannels',),
}
INTEGER_FIELDS = {'width', 'height', 'orientation', 'iso', 'audio_channels'}
RESULT_FIELDS = (
    *STRING_FIELDS, *NUMBER_FIELDS, 'captured_at', 'captured_at_utc',
    'capture_source', 'capture_timezone', 'capture_offset', 'payload',
)


class MetadataError(RuntimeError):
    """A safe error code that contains no extractor output or personal data."""


def _read_version(executable, timeout, process_options):
    try:
        output, errors = run_exiftool([executable, '-config', '', '-ver'], [], timeout, 128,
                                       **process_options)
        version = output.decode('ascii').strip() if output and not errors else ''
    except (OSError, UnicodeError):
        version = ''
    if not re.fullmatch(r'\d{1,4}(?:\.\d{1,4}){1,3}', version):
        raise MetadataError('exiftool_unavailable')
    return version


def _capture_fields(dates):
    # A modification timestamp is preserved as an alternative, not a capture.
    for date in dates:
        if tag_name(date['source']) == 'ModifyDate':
            continue
        value = date['original']
        if date['original_time']:
            value += ' ' + date['original_time']
        if len(value) < 19:
            continue  # Keep a date without a time in the alternatives.
        if date['timezone'] == 'separate_tag' and not date['original_time']:
            value += date['offset']
        try:
            stamp = datetime.fromisoformat(value[:10].replace(':', '-') + value[10:])
            utc = (
                stamp.astimezone(timezone.utc).replace(tzinfo=None)
                if stamp.tzinfo and date['timezone'] != 'unknown' else None
            )
        except (ValueError, OverflowError):
            continue
        return {
            'captured_at': stamp.replace(tzinfo=None),
            'captured_at_utc': utc,
            'capture_source': date['source'][:128],
            'capture_timezone': date['timezone'] if utc is not None else 'unknown',
            'capture_offset': date['offset'] if utc is not None else None,
        }
    return {}


def _number(value, integer):
    try:
        number = float(value)
    except (OverflowError, TypeError, ValueError):
        return None
    if not math.isfinite(number):
        return None
    if integer:
        return int(number) if number.is_integer() and abs(number) < 2**53 else None
    return number


def _bounded_payload(tags, dates, location=None):
    payload = {'groups': {}, 'date_candidates': [], 'warning_count': 0, 'truncated': False}
    if location:
        payload['location_name'] = location
    for date in dates:
        if len(payload['date_candidates']) >= 12:
            payload['truncated'] = True
            break
        payload['date_candidates'].append({
            key: value[:128] if isinstance(value, str) else value for key, value in date.items()
        })
        if len(json.dumps(payload, ensure_ascii=True)) > MAX_RECORD_BYTES - 768:
            payload['date_candidates'].pop()
            payload['truncated'] = True
            break
    for key, value in tags.items():
        group, _, name = key.rpartition(':')
        if name == 'Warning':
            payload['warning_count'] += 1
            warnings = payload.setdefault('warning_categories', {})
            category, example = classify_warning(value)
            warnings[category] = warnings.get(category, 0) + 1
            if example:
                payload.setdefault('warning_examples', {}).setdefault(category, example)
        if name in ('Warning', 'Error') or not group or group.startswith('System'):
            continue
        try:
            size = len(json.dumps(value, ensure_ascii=False, allow_nan=False).encode('utf-8'))
        except (ValueError, UnicodeError, RecursionError):
            payload['truncated'] = True
            continue
        if size > 4096 or len(key) > 160:
            payload['truncated'] = True
            continue
        group_tags = payload['groups'].setdefault(group, {})
        group_tags[name] = value
        if len(json.dumps(payload, ensure_ascii=True)) > MAX_RECORD_BYTES - 768:
            del group_tags[name]
            if not group_tags:
                del payload['groups'][group]
            payload['truncated'] = True
    return payload


def _normalize_record(tags):
    by_name = {}
    for key, value in tags.items():
        by_name.setdefault(tag_name(key), value)

    def first(names):
        return next((by_name[name] for name in names if by_name.get(name) is not None), None)

    fields = {}
    for field, (limit, names) in STRING_FIELDS.items():
        value = first(names)
        fields[field] = str(value)[:limit] if isinstance(value, (str, int)) else None
    for field, names in NUMBER_FIELDS.items():
        fields[field] = _number(first(names), field in INTEGER_FIELDS)
    coordinates = by_name.get('GPSCoordinates')
    if isinstance(coordinates, str) and (fields['latitude'] is None or fields['longitude'] is None):
        parts = coordinates.split()
        if len(parts) >= 2:
            fields['latitude'] = _number(parts[0], False)
            fields['longitude'] = _number(parts[1], False)
    for field, ref, negative, maximum in (
        ('latitude', 'GPSLatitudeRef', 'S', 90),
        ('longitude', 'GPSLongitudeRef', 'W', 180),
    ):
        value = fields[field]
        if value is not None:
            fields[field] = (
                None if abs(value) > maximum else -abs(value) if by_name.get(ref) == negative else value
            )
    if fields['altitude_m'] is not None and by_name.get('GPSAltitudeRef') in (1, '1'):
        fields['altitude_m'] = -abs(fields['altitude_m'])
    dates = capture_dates(tags)
    fields.update(_capture_fields(dates))
    parts = [first(names) for names in (
        ('Location', 'Sub-location'), ('City',), ('State', 'Province-State'),
        ('Country', 'Country-PrimaryLocationName'),
    )]
    names = dict.fromkeys(part.strip() for part in parts if isinstance(part, str) and part.strip())
    location = ', '.join(names)[:240] if names and any(isinstance(p, str) and p.strip() for p in parts[:2]) else None
    location = location or nearby_place(fields['latitude'], fields['longitude']) or ', '.join(names)[:240]
    fields['payload'] = _bounded_payload(tags, dates, location)
    meaningful = location or dates or any(value is not None for key, value in fields.items()
                              if key not in ('file_type', 'payload'))
    meaningful = meaningful or any(
        key.startswith(('XMP:', 'IPTC:')) for key in tags
    )
    return fields, 'processed' if meaningful else 'no_metadata'


def _extract_paths(executable, paths, timeout, process_options, deadline=None):
    """Keep good responses and bisect only paths that could not be associated."""
    if deadline is None:
        deadline = monotonic() + 3 * timeout
    available = min(timeout, deadline - monotonic())
    if available <= 0:
        return {str(path): (None, 'batch_timeout') for path in paths}
    try:
        records, errors = extract_batch(executable, paths, available, MAX_BATCH_BYTES,
                                        **process_options)
    except OSError:
        return {str(path): (None, 'exiftool_unavailable') for path in paths}
    expected = {_manifest_path(str(path)): path for path in paths}
    matches = {}
    duplicates = set()
    for record in records:
        source = record.get('SourceFile')
        if not isinstance(source, str) or not Path(source).is_absolute():
            continue
        key = _manifest_path(source)
        if key in expected:
            if key in matches:
                duplicates.add(key)
            matches[key] = record

    results = {}
    retry = []
    for key, path in expected.items():
        if key not in matches or key in duplicates:
            retry.append(path)
            continue
        record = matches[key]
        failed = any(tag_name(tag) == 'Error' for tag in record)
        results[str(path)] = (None, 'file_extraction_error') if failed else (record, None)
    if retry and len(paths) > 1:
        middle = max(1, len(retry) // 2)
        for half in (retry[:middle], retry[middle:]):
            if half:
                results.update(_extract_paths(executable, half, timeout, process_options, deadline))
    else:
        for path in retry:
            results[str(path)] = (None, errors[0] if errors else 'unmatched_response')
    return results


def _snapshot(path, root):
    _validate_manifest_file_path(path, root)
    info = path.stat()
    if not stat.S_ISREG(info.st_mode):
        raise OSError
    return info.st_size, info.st_mtime_ns


def _known_hashes(records):
    paths = [record.path for record in records]
    return {
        row.path: (row.size_bytes, row.mtime_ns, row.sha256)
        for row in db.session.query(
            MultimediaFile.path, MultimediaFile.size_bytes,
            MultimediaFile.mtime_ns, MultimediaFile.sha256,
        ).filter(
            MultimediaFile.path.in_(paths), MultimediaFile.status == 'indexed',
            valid_sha256_condition(),
        ).all()
    }


def _fill_missing_place(row):
    payload = row.payload or {}
    if row.status == 'processed' and not payload.get('location_name'):
        name = nearby_place(row.latitude, row.longitude)
        if name:
            row.payload = dict(payload, location_name=name)
            return True
    return False


def _save(row, record, version, status, sha=None, error=None, fields=None):
    row.status = status
    row.error_code = error
    row.sha256 = sha
    row.exiftool_version = version
    row.profile_version = PROFILE_VERSION
    row.size_bytes = record.size_bytes
    row.mtime_ns = record.mtime_ns
    row.processed_at = datetime.utcnow()
    for field in RESULT_FIELDS:
        setattr(row, field, (fields or {}).get(field))
    _fill_missing_place(row)


def _reuse_content(sha, version):
    if sha:
        return MultimediaMetadata.query.filter_by(
            origin='embedded', sha256=sha, profile_version=PROFILE_VERSION,
            exiftool_version=version,
        ).filter(MultimediaMetadata.status.in_(REUSABLE)).first()
    return None


def _process_batch(records, root, version, executable, timeout, force, process_options, control=None):
    rows = {row.path: row for row in MultimediaMetadata.query.filter(
        MultimediaMetadata.origin == 'embedded',
        MultimediaMetadata.path.in_([record.path for record in records]),
    ).all()}
    hashes = _known_hashes(records)
    cached_by_sha = {}
    for row in rows.values():
        db.session.expunge(row)
    db.session.rollback()
    updates = []
    ready = {}
    counts = {'processed': 0, 'no_metadata': 0, 'outdated': 0, 'error': 0, 'reused': 0}
    outcomes = []
    for record in records:
        if control:
            control.current_file_id = record.id
        path = Path(record.path)
        row = rows.get(record.path)
        if row is None:
            row = MultimediaMetadata(path=record.path, origin='embedded')
        expected = (record.size_bytes, record.mtime_ns)
        indexed = hashes.get(record.path)
        sha = indexed[2] if indexed and indexed[:2] == expected else None
        try:
            if any(char in record.path for char in '\r\n\x00'):
                raise ValueError
            observed = _snapshot(path, root)
        except (OSError, RuntimeError, ValueError):
            _save(row, record, version, 'error', error='file_unavailable')
            updates.append(row)
            counts['error'] += 1
            outcomes.append((record.id, 'error', 'file_unavailable', 0))
            continue
        if observed != expected:
            _save(row, record, version, 'outdated', error='manifest_changed')
            updates.append(row)
            counts['outdated'] += 1
            outcomes.append((record.id, 'error', 'manifest_changed', 0))
            continue
        if not force and (
            row.status in REUSABLE and row.profile_version == PROFILE_VERSION
            and row.exiftool_version == version and (row.size_bytes, row.mtime_ns) == expected
            and (row.sha256 is None or sha == row.sha256)
        ):
            if _fill_missing_place(row):
                updates.append(row)
            counts['reused'] += 1
            outcomes.append((record.id, 'reused', None, (row.payload or {}).get('warning_count', 0)))
            continue
        if not force and sha and sha not in cached_by_sha:
            candidate = _reuse_content(sha, version)
            cached_by_sha[sha] = None if candidate is None else (
                candidate.status, {field: getattr(candidate, field) for field in RESULT_FIELDS})
            db.session.rollback()
        cached = cached_by_sha.get(sha)
        if cached is not None:
            status, fields = cached
            _save(row, record, version, status, sha=sha, fields=fields)
            updates.append(row)
            counts['reused'] += 1
            outcomes.append((record.id, 'reused', None, (row.payload or {}).get('warning_count', 0)))
            continue
        ready[record.path] = (record, row, sha)

    if control:
        control.phase = 'exiftool'
        control.current_file_id = None
    extracted = (
        _extract_paths(executable, [Path(path) for path in ready], timeout, process_options)
        if ready else {}
    )
    if control:
        control.phase = 'normalize_results'
    for path, (record, row, sha) in ready.items():
        if control:
            control.current_file_id = record.id
        tags, error = extracted[path]
        fields = {}
        try:
            observed = _snapshot(Path(path), root)
        except (OSError, RuntimeError, ValueError):
            status, error = 'error', 'file_unavailable'
        else:
            if observed != (record.size_bytes, record.mtime_ns):
                status, error = 'outdated', 'file_changed_during_extraction'
            elif error:
                status = 'error'
            else:
                fields, status = _normalize_record(tags)
        if force and not (
            row.sha256 == sha and row.profile_version == PROFILE_VERSION
            and row.exiftool_version == version and row.status == status
            and all(getattr(row, field) == fields.get(field) for field in RESULT_FIELDS)
        ):
            # A force-read can expose changes the file's size and mtime hid.
            # Keep its result for this path, without claiming the old SHA.
            sha = None
        _save(row, record, version, status, sha if status in REUSABLE else None, error, fields)
        updates.append(row)
        counts[status] += 1
        outcome = 'error' if status == 'outdated' else status
        outcomes.append((record.id, outcome, error, (row.payload or {}).get('warning_count', 0)))
    return counts, hashes, outcomes, updates



def extract_indexed_photo(photo, previous):
    """Extrae una sola imagen indexada sin mantener SQLite abierto durante la lectura."""
    import hashlib
    from app.models.multimedia import MultimediaOperationLock
    from app.services.multimedia_operation_lock import paths_overlap
    from app.services.duplicate_review import validated_media_path

    def check_busy(path):
        if any(paths_overlap(path, lock.root_path) for lock in MultimediaOperationLock.query):
            raise MetadataError('busy')

    def revision(row):
        return (row.id, row.processed_at, row.status) if row else None

    config = current_app.config
    executable = Path(config['MULTIMEDIA_EXIFTOOL'])
    timeout = config['MULTIMEDIA_METADATA_BATCH_TIMEOUT']
    if not executable.is_absolute() or (os.name == 'nt' and executable.suffix.lower() != '.exe'):
        raise MetadataError('exiftool_unavailable')
    if type(timeout) is not int or not 1 <= timeout <= 120:
        raise MetadataError('invalid_extractor_limits')
    path = validated_media_path(config, photo)
    check_busy(str(path))
    ident, digest = photo.id, photo.sha256
    expected = (photo.size_bytes, photo.mtime_ns)
    old = revision(previous)
    db.session.remove()
    version = _read_version(executable, timeout, {})
    tags, error = _extract_paths(executable, [path], timeout, {})[str(path)]
    if error:
        raise MetadataError(error)
    fields, status = _normalize_record(tags)
    with path.open('rb') as stream:
        if hashlib.file_digest(stream, 'sha256').hexdigest() != digest:
            raise MetadataError('changed')

    # Serializar solo la comprobación final y la escritura con los demás trabajos.
    db.session.execute(db.text('BEGIN IMMEDIATE'))
    check_busy(str(path))
    current = MultimediaFile.query.filter_by(id=ident, path=str(path), sha256=digest,
                                             status='indexed', media_type='image').first()
    if not current or (current.size_bytes, current.mtime_ns) != expected:
        raise MetadataError('changed')
    validated_media_path(config, current)
    row = MultimediaMetadata.query.filter_by(path=str(path), origin='embedded').first()
    if revision(row) != old:
        raise MetadataError('updated')
    if row is None:
        row = MultimediaMetadata(path=str(path), origin='embedded')
    _save(row, current, version, status, sha=digest, fields=fields)
    db.session.add(row)
    db.session.commit()
    return status


def extract_metadata(discovery_root_id, discovery_generation, discovery_folder_id, *, force=False,
                     control=None):
    """Process a scope synchronously. Each batch commits only to the same active manifest."""
    from app.models.multimedia import MultimediaFolder

    folder = db.session.get(MultimediaFolder, discovery_folder_id)
    if folder is None:
        raise MetadataError('invalid_discovery_scope')
    root = Path(folder.path)
    if control:
        control.poll()
    manifest = _validate_discovery_manifest(
        root, discovery_root_id, discovery_generation, discovery_folder_id,
        poll=control.poll if control else None,
    )
    discovery = manifest['source']['job']
    identity = (discovery.id, discovery.scan_token)
    batch_size = current_app.config['MULTIMEDIA_METADATA_BATCH_SIZE']
    timeout = current_app.config['MULTIMEDIA_METADATA_BATCH_TIMEOUT']
    if (
        type(batch_size) is not int or not 1 <= batch_size <= 100
        or type(timeout) is not int or not 1 <= timeout <= 120
    ):
        raise MetadataError('invalid_extractor_limits')
    executable = Path(current_app.config['MULTIMEDIA_EXIFTOOL'])
    if not executable.is_absolute() or (os.name == 'nt' and executable.suffix.lower() != '.exe'):
        raise MetadataError('exiftool_unavailable')
    if control:
        control.initialize(root, manifest['files_found'])
    process_options = (
        {'poll': control.poll, 'process_options': control.process_options,
         'abort_worker': control.abort_worker} if control else {}
    )
    db.session.rollback()
    version = _read_version(executable, timeout, process_options)
    records = _iter_discovered_files(
        discovery_root_id, discovery_generation, manifest['folder_ids'],
        manifest['extension_types'],
    )
    summary = {'processed': 0, 'no_metadata': 0, 'outdated': 0, 'error': 0, 'reused': 0}
    try:
        while batch := list(islice(records, batch_size)):
            if control:
                batch = control.prepare(batch)
                if not batch:
                    continue
            if control:
                control.phase = 'extraction'
                control.current_file_id = batch[0].id
            counts, hashes, outcomes, updates = _process_batch(
                batch, root, version, executable, timeout, force, process_options, control,
            )
            if control:
                control.phase = 'checkpoint'
                control.before_commit()
            # Serialize the write against promotion and reset without holding a
            # write lock while the external process is running.
            with db.session.no_autoflush:
                db.session.connection().exec_driver_sql('BEGIN IMMEDIATE')
                active = db.session.execute(select(MultimediaDiscoveryJob.id).join(
                    MultimediaRoot, MultimediaRoot.id == MultimediaDiscoveryJob.root_id,
                ).where(
                    MultimediaRoot.id == discovery_root_id,
                    MultimediaRoot.active_generation == discovery_generation,
                    MultimediaDiscoveryJob.id == identity[0],
                    MultimediaDiscoveryJob.scan_token == identity[1],
                    MultimediaDiscoveryJob.status == 'completed',
                )).scalar_one_or_none()
                if active is not None and _known_hashes(batch) != hashes:
                    raise MetadataError('inventory_changed_during_extraction')
            if active is None:
                raise MetadataError('active_manifest_changed')
            db.session.add_all(updates)
            if control:
                control.phase = 'write_checkpoint'
                control.checkpoint(outcomes)
                control.phase = 'commit'
            db.session.commit()
            for status, count in counts.items():
                summary[status] += count
    except SQLAlchemyError as exc:
        db.session.rollback()
        raise MetadataError('metadata_persistence_error') from exc
    except Exception:
        db.session.rollback()
        raise
    return summary
