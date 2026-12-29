"""Export persisted exact-duplicate review decisions as verifiable JSON."""
from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, timezone

from sqlalchemy import text

from app import db


_REVIEW_ROWS = text(
    'SELECT review.file_id AS decision_id, '
    'review.sha256 AS reviewed_sha256, review.decision, review.updated_at, '
    'file.id AS multimedia_file_id, file.path, file.filename, '
    'file.sha256 AS current_sha256, file.status, file.size_bytes, '
    'file.mtime_ns, file.indexed_at '
    'FROM multimedia_duplicate_review AS review '
    'LEFT JOIN multimedia_file AS file ON file.id = review.file_id '
    'ORDER BY review.file_id'
)
_SHA256_RE = re.compile(r'^[0-9a-f]{64}$')
_VALID_DECISIONS = {'keep', 'candidate'}


def _serialize_datetime(value):
    if value is None:
        return None, False
    try:
        parsed = (
            value
            if isinstance(value, datetime)
            else datetime.fromisoformat(str(value).replace('Z', '+00:00'))
        )
    except (TypeError, ValueError):
        return str(value), False
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.isoformat().replace('+00:00', 'Z'), True


def _canonical_json_bytes(document: dict) -> bytes:
    return json.dumps(
        document,
        ensure_ascii=False,
        sort_keys=True,
        separators=(',', ':'),
    ).encode('utf-8')


def export_duplicate_review_json() -> bytes:
    """Return all decisions, retaining invalid relations as explicit errors."""
    with db.engine.connect() as connection:
        connection.exec_driver_sql('BEGIN')
        try:
            database_count = connection.execute(text(
                'SELECT COUNT(*) FROM multimedia_duplicate_review'
            )).scalar()
            rows = connection.execute(_REVIEW_ROWS).mappings().all()
        except Exception:
            connection.rollback()
            raise
        connection.rollback()

    errors = []
    decisions = []
    for row in rows:
        decision_id = row['decision_id']
        updated_at, valid_updated_at = _serialize_datetime(row['updated_at'])
        if not valid_updated_at:
            errors.append({
                'code': 'invalid_updated_at',
                'decision_id': decision_id,
            })
        if (
            not isinstance(row['decision'], str)
            or row['decision'] not in _VALID_DECISIONS
        ):
            errors.append({
                'code': 'invalid_decision',
                'decision_id': decision_id,
            })
        if not isinstance(row['reviewed_sha256'], str) or not _SHA256_RE.fullmatch(
            row['reviewed_sha256']
        ):
            errors.append({
                'code': 'invalid_reviewed_sha256',
                'decision_id': decision_id,
            })

        related_files = []
        if row['multimedia_file_id'] is None:
            errors.append({
                'code': 'missing_multimedia_file',
                'decision_id': decision_id,
                'file_id': decision_id,
            })
        else:
            file_indexed_at, valid_indexed_at = _serialize_datetime(
                row['indexed_at']
            )
            related_file = {
                'id': row['multimedia_file_id'],
                'path': row['path'],
                'filename': row['filename'],
                'current_sha256': row['current_sha256'],
                'status': row['status'],
                'size_bytes': row['size_bytes'],
                'mtime_ns': row['mtime_ns'],
                'indexed_at': file_indexed_at,
            }
            related_files.append(related_file)
            if not row['path']:
                errors.append({
                    'code': 'missing_multimedia_file_path',
                    'decision_id': decision_id,
                    'file_id': row['multimedia_file_id'],
                })
            if row['current_sha256'] != row['reviewed_sha256']:
                errors.append({
                    'code': 'reviewed_digest_differs_from_current_file',
                    'decision_id': decision_id,
                    'file_id': row['multimedia_file_id'],
                })
            if not valid_indexed_at:
                errors.append({
                    'code': 'invalid_file_indexed_at',
                    'decision_id': decision_id,
                    'file_id': row['multimedia_file_id'],
                })

        decisions.append({
            'decision_id': decision_id,
            'file_id': decision_id,
            'reviewed_sha256': row['reviewed_sha256'],
            'decision': row['decision'],
            'updated_at': updated_at,
            'related_multimedia_file_ids': [
                file['id'] for file in related_files
            ],
            'related_files': related_files,
        })

    exported_count = len(decisions)
    count_matches = database_count == exported_count
    if not count_matches:
        errors.append({
            'code': 'decision_count_mismatch',
            'database_count': database_count,
            'exported_count': exported_count,
        })

    document = {
        'format': 'organizando-fotos.multimedia-duplicate-review',
        'format_version': 1,
        'generated_at': datetime.now(timezone.utc).isoformat().replace(
            '+00:00',
            'Z',
        ),
        'decision_id_field': 'file_id',
        'database_decision_count': database_count,
        'exported_decision_count': exported_count,
        'decisions': decisions,
        'integrity': {
            'valid': count_matches and not errors,
            'count_matches': count_matches,
            'errors': errors,
            'payload_sha256': None,
        },
    }
    document['integrity']['payload_sha256'] = hashlib.sha256(
        _canonical_json_bytes(document)
    ).hexdigest()
    return (
        json.dumps(document, ensure_ascii=False, indent=2) + '\n'
    ).encode('utf-8')
