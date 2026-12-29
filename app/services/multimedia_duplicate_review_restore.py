"""Resolve exported duplicate-review decisions against a rebuilt inventory."""
from __future__ import annotations

import hashlib
import json
import re
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path, PureWindowsPath
from typing import Any

from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app import db
from app.models.multimedia import MultimediaDuplicateReview, MultimediaFile
from app.services.multimedia_indexer import (
    FileChangedDuringIndexError,
    _stat_signature,
    calculate_sha256,
    normalize_path,
)


_FORMAT = 'organizando-fotos.multimedia-duplicate-review'
_FORMAT_VERSION = 1
_VALID_DECISIONS = {'keep', 'candidate'}
_SHA256_RE = re.compile(r'^[0-9a-f]{64}$')
_QUERY_BATCH_SIZE = 400


class DuplicateReviewRestoreInputError(ValueError):
    """Raised when the supplied payload is not a JSON object."""


def _canonical_json_bytes(document: dict) -> bytes:
    return json.dumps(
        document,
        ensure_ascii=False,
        sort_keys=True,
        separators=(',', ':'),
    ).encode('utf-8')


def _parse_datetime(value: Any) -> bool:
    if (
        not isinstance(value, str)
        or not value
        or ('T' not in value and ' ' not in value)
    ):
        return False
    try:
        parsed = datetime.fromisoformat(value.replace('Z', '+00:00'))
    except ValueError:
        return False
    return parsed.tzinfo is not None


def _is_absolute_path(value: str) -> bool:
    return Path(value).is_absolute() or PureWindowsPath(value).is_absolute()


def _normalized_path(value: str) -> str:
    return normalize_path(Path(value))


def _chunks(values: list, size: int = _QUERY_BATCH_SIZE):
    for offset in range(0, len(values), size):
        yield values[offset:offset + size]


def _decision_shell(raw: Any) -> dict:
    entry = raw if isinstance(raw, dict) else {}
    related_files = entry.get('related_files')
    related_file = (
        related_files[0]
        if isinstance(related_files, list)
        and related_files
        and isinstance(related_files[0], dict)
        else {}
    )
    return {
        'decision_id': entry.get('decision_id'),
        'file_id': entry.get('file_id'),
        'original_path': related_file.get('path'),
        'reviewed_sha256': entry.get('reviewed_sha256'),
        'decision': entry.get('decision'),
        'updated_at': entry.get('updated_at'),
        'proposed_file': None,
        'candidate_files': [],
        'classification': 'invalid',
        'match_classification': None,
        'reason': '',
        'requires_human_intervention': True,
        'recoverable_automatically': False,
        'existing_decision': None,
    }


def _validate_decision(raw: Any) -> tuple[list[str], str | None]:
    if not isinstance(raw, dict):
        return ['decision_entry_not_object'], None

    errors = []
    decision_id = raw.get('decision_id')
    file_id = raw.get('file_id')
    if type(decision_id) is not int or decision_id < 1:
        errors.append('invalid_decision_id')
    if type(file_id) is not int or file_id < 1:
        errors.append('invalid_file_id')
    if type(decision_id) is int and type(file_id) is int:
        if decision_id != file_id:
            errors.append('decision_file_id_mismatch')

    decision = raw.get('decision')
    if not isinstance(decision, str) or decision not in _VALID_DECISIONS:
        errors.append('invalid_decision')
    if not _parse_datetime(raw.get('updated_at')):
        errors.append('invalid_updated_at')

    digest = raw.get('reviewed_sha256')
    if not isinstance(digest, str) or not _SHA256_RE.fullmatch(digest):
        errors.append('invalid_reviewed_sha256')

    related_ids = raw.get('related_multimedia_file_ids')
    related_files = raw.get('related_files')
    if type(file_id) is int:
        if (
            not isinstance(related_ids, list)
            or len(related_ids) != 1
            or type(related_ids[0]) is not int
            or related_ids[0] != file_id
        ):
            errors.append('related_file_ids_mismatch')
    if not isinstance(related_files, list) or len(related_files) != 1:
        errors.append('invalid_related_files')
        return errors, None

    related_file = related_files[0]
    if not isinstance(related_file, dict):
        errors.append('related_file_not_object')
        return errors, None

    related_file_id = related_file.get('id')
    if (
        type(file_id) is int
        and (
            type(related_file_id) is not int
            or related_file_id != file_id
        )
    ):
        errors.append('related_file_id_mismatch')

    path = related_file.get('path')
    if not isinstance(path, str) or not path or not _is_absolute_path(path):
        errors.append('invalid_related_file_path')
        return errors, None

    if not isinstance(related_file.get('filename'), str) or not related_file['filename']:
        errors.append('invalid_related_file_name')

    current_sha256 = related_file.get('current_sha256')
    if (
        not isinstance(current_sha256, str)
        or not _SHA256_RE.fullmatch(current_sha256)
    ):
        errors.append('invalid_current_sha256')
    elif isinstance(digest, str) and current_sha256 != digest:
        errors.append('reviewed_current_sha256_mismatch')

    if related_file.get('status') != 'indexed':
        errors.append('source_file_not_indexed')
    if not _parse_datetime(related_file.get('indexed_at')):
        errors.append('invalid_file_indexed_at')

    size_bytes = related_file.get('size_bytes')
    if size_bytes is not None and (type(size_bytes) is not int or size_bytes < 0):
        errors.append('invalid_size_bytes')
    mtime_ns = related_file.get('mtime_ns')
    if mtime_ns is not None and type(mtime_ns) is not int:
        errors.append('invalid_mtime_ns')

    try:
        normalized = _normalized_path(path)
    except (TypeError, ValueError, OSError):
        errors.append('invalid_related_file_path')
        normalized = None
    return errors, normalized


def _read_payload(payload: bytes | str) -> dict:
    if not isinstance(payload, (bytes, str)):
        raise DuplicateReviewRestoreInputError(
            'El contenido de entrada debe ser JSON en bytes o texto.'
        )
    try:
        document = json.loads(payload)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise DuplicateReviewRestoreInputError(
            'El contenido de entrada no es JSON válido.'
        ) from exc
    if not isinstance(document, dict):
        raise DuplicateReviewRestoreInputError(
            'La raíz del JSON debe ser un objeto.'
        )
    return document


def _validate_header(document: dict) -> tuple[list[dict], list[Any]]:
    errors = []
    integrity = document.get('integrity')

    if document.get('format') != _FORMAT:
        errors.append({
            'code': 'unsupported_format',
            'message': 'El archivo no es una exportación de decisiones reconocida.',
        })
    if type(document.get('format_version')) is not int:
        errors.append({
            'code': 'invalid_format_version',
            'message': 'La versión del formato no es válida.',
        })
    elif document['format_version'] != _FORMAT_VERSION:
        errors.append({
            'code': 'unsupported_format_version',
            'message': 'La versión del formato no está soportada.',
        })
    if document.get('decision_id_field') != 'file_id':
        errors.append({
            'code': 'invalid_decision_id_field',
            'message': 'El campo de identidad de decisión no coincide.',
        })
    if not _parse_datetime(document.get('generated_at')):
        errors.append({
            'code': 'invalid_generated_at',
            'message': 'La fecha de generación no es válida.',
        })

    decisions = document.get('decisions')
    if not isinstance(decisions, list):
        errors.append({
            'code': 'invalid_decisions',
            'message': 'La lista de decisiones no es válida.',
        })
        decisions = []

    database_count = document.get('database_decision_count')
    exported_count = document.get('exported_decision_count')
    counts_match = (
        type(database_count) is int
        and type(exported_count) is int
        and database_count == exported_count == len(decisions)
    )
    if not counts_match:
        errors.append({
            'code': 'decision_count_mismatch',
            'message': 'Los recuentos del JSON no coinciden con sus entradas.',
        })

    if not isinstance(integrity, dict):
        errors.append({
            'code': 'invalid_integrity',
            'message': 'Falta el bloque de integridad.',
        })
        return errors, decisions

    payload_sha256 = integrity.get('payload_sha256')
    checksum_valid = (
        isinstance(payload_sha256, str)
        and _SHA256_RE.fullmatch(payload_sha256) is not None
    )
    if checksum_valid:
        checksum_document = dict(document)
        checksum_integrity = dict(integrity)
        checksum_integrity['payload_sha256'] = None
        checksum_document['integrity'] = checksum_integrity
        checksum_valid = hashlib.sha256(
            _canonical_json_bytes(checksum_document)
        ).hexdigest() == payload_sha256
    if not checksum_valid:
        errors.append({
            'code': 'checksum_mismatch',
            'message': 'El checksum del archivo no es válido.',
        })

    integrity_errors = integrity.get('errors')
    if not isinstance(integrity_errors, list):
        errors.append({
            'code': 'invalid_integrity_errors',
            'message': 'La lista de errores de integridad no es válida.',
        })
        integrity_errors = []
    if integrity.get('count_matches') is not counts_match:
        errors.append({
            'code': 'integrity_count_mismatch',
            'message': 'El indicador de recuentos contradice los datos.',
        })
    integrity_valid = integrity.get('valid')
    if type(integrity_valid) is not bool:
        errors.append({
            'code': 'invalid_integrity_status',
            'message': 'El estado de integridad no es booleano.',
        })
    elif integrity_valid and integrity_errors:
        errors.append({
            'code': 'integrity_summary_inconsistent',
            'message': 'El JSON se declara válido pero contiene errores.',
        })
    elif not integrity_valid and not integrity_errors:
        errors.append({
            'code': 'integrity_summary_inconsistent',
            'message': 'El JSON se declara inválido sin indicar errores.',
        })
    elif integrity_errors:
        if not all(isinstance(item, dict) for item in integrity_errors):
            errors.append({
                'code': 'invalid_integrity_error_entry',
                'message': 'Hay errores de integridad con formato incorrecto.',
            })
        elif any(
            item.get('code') == 'decision_count_mismatch'
            for item in integrity_errors
        ):
            errors.append({
                'code': 'decision_count_mismatch',
                'message': 'El archivo de origen reporta recuentos diferentes.',
            })

    return errors, decisions


def _load_inventory_candidates(
    paths: list[str],
    digests: list[str],
    session=None,
) -> dict[int, tuple[MultimediaFile, MultimediaDuplicateReview | None]]:
    records = {}
    query_session = session if session is not None else db.session

    def collect(query) -> None:
        for record, review in query.all():
            records[record.id] = (record, review)

    with query_session.no_autoflush:
        base_query = query_session.query(
            MultimediaFile,
            MultimediaDuplicateReview,
        ).outerjoin(
            MultimediaDuplicateReview,
            MultimediaDuplicateReview.file_id == MultimediaFile.id,
        )
        for batch in _chunks(paths):
            collect(base_query.filter(MultimediaFile.path.in_(batch)))
        for batch in _chunks(digests):
            collect(base_query.filter(
                MultimediaFile.status == 'indexed',
                MultimediaFile.sha256.in_(batch),
            ))
    return records


def _target_summary(
    record: MultimediaFile,
    review: MultimediaDuplicateReview | None,
) -> dict:
    existing = None
    if review is not None:
        existing = {
            'decision': review.decision,
            'sha256': review.sha256,
            'updated_at': (
                review.updated_at.isoformat()
                if review.updated_at is not None
                else None
            ),
        }
    return {
        'id': record.id,
        'path': record.path,
        'filename': record.filename,
        'sha256': record.sha256,
        'status': record.status,
        'size_bytes': record.size_bytes,
        'mtime_ns': record.mtime_ns,
        'existing_decision': existing,
    }


def _set_group_conflict(item: dict, reason: str) -> None:
    if item['classification'] != 'group_conflict':
        item['match_classification'] = item['classification']
    item['classification'] = 'group_conflict'
    item['reason'] = reason
    item['requires_human_intervention'] = True
    item['recoverable_automatically'] = False


def resolve_duplicate_review_restore(
    payload: bytes | str,
    *,
    session=None,
) -> dict:
    """Return a read-only mapping proposal for an exported review JSON payload."""
    document = _read_payload(payload)
    header_errors, raw_decisions = _validate_header(document)
    integrity = document.get('integrity')
    source_integrity_errors = (
        integrity.get('errors', [])
        if isinstance(integrity, dict)
        and isinstance(integrity.get('errors'), list)
        else []
    )

    source_errors_by_id = defaultdict(list)
    global_source_errors = []
    for error in source_integrity_errors:
        if not isinstance(error, dict):
            global_source_errors.append('invalid_integrity_error_entry')
        elif error.get('code') == 'decision_count_mismatch':
            global_source_errors.append('decision_count_mismatch')
        elif type(error.get('decision_id')) is int:
            source_errors_by_id[error['decision_id']].append(
                error.get('code') or 'source_integrity_error'
            )
        else:
            global_source_errors.append(
                error.get('code') or 'source_integrity_error'
            )
    if global_source_errors:
        header_errors.extend({
            'code': code,
            'message': 'El archivo de origen informa un error global.',
        } for code in sorted(set(global_source_errors)))

    results = []
    wrappers = []
    valid_id_counts = Counter(
        raw.get('decision_id')
        for raw in raw_decisions
        if isinstance(raw, dict)
        and type(raw.get('decision_id')) is int
        and raw.get('decision_id') > 0
    )
    unknown_source_error_ids = (
        set(source_errors_by_id) - set(valid_id_counts)
    )
    if unknown_source_error_ids:
        header_errors.append({
            'code': 'orphan_integrity_error',
            'message': (
                'El JSON asocia errores de integridad a decisiones inexistentes.'
            ),
        })

    for raw in raw_decisions:
        result = _decision_shell(raw)
        if header_errors:
            result['reason'] = '; '.join(
                error['message'] for error in header_errors
            )
            result['source_validation_errors'] = [
                error['code'] for error in header_errors
            ]
            results.append(result)
            continue

        validation_errors, normalized_path = _validate_decision(raw)
        decision_id = result['decision_id']
        if type(decision_id) is int and valid_id_counts[decision_id] > 1:
            validation_errors.append('duplicate_decision_id')
        if type(decision_id) is int and source_errors_by_id.get(decision_id):
            validation_errors.extend(source_errors_by_id[decision_id])
        if validation_errors:
            result['reason'] = (
                'La decisión contiene datos inconsistentes: '
                + ', '.join(dict.fromkeys(validation_errors))
            )
            result['source_validation_errors'] = list(
                dict.fromkeys(validation_errors)
            )
            results.append(result)
            continue

        result['classification'] = 'not_found'
        result['reason'] = 'Aún no se ha localizado el archivo en el inventario.'
        wrappers.append({
            'source': raw,
            'result': result,
            'normalized_path': normalized_path,
            'target_record': None,
            'target_review': None,
        })
        results.append(result)

    if header_errors:
        return _build_report(document, results, header_errors)

    path_values = sorted({
        item['normalized_path'] for item in wrappers
        if item['normalized_path'] is not None
    })
    digest_values = sorted({
        item['source']['reviewed_sha256'] for item in wrappers
    })
    inventory = _load_inventory_candidates(path_values, digest_values, session)
    by_path = defaultdict(list)
    by_sha = defaultdict(list)
    for record, review in inventory.values():
        try:
            record_path = _normalized_path(record.path)
        except (TypeError, ValueError, OSError):
            continue
        by_path[record_path].append((record, review))
        if record.status == 'indexed' and record.sha256 in digest_values:
            by_sha[record.sha256].append((record, review))

    for item in wrappers:
        source = item['source']
        result = item['result']
        digest = source['reviewed_sha256']
        path_records = by_path.get(item['normalized_path'], [])
        base_classification = None
        targets = []

        if len(path_records) > 1:
            base_classification = 'ambiguous'
            targets = path_records
            reason = 'Varias filas nuevas normalizan a la misma ruta.'
        elif path_records:
            record, review = path_records[0]
            if record.status != 'indexed':
                base_classification = 'not_found'
                reason = 'La fila de esa ruta no está indexada actualmente.'
            elif not isinstance(record.sha256, str) or not _SHA256_RE.fullmatch(
                record.sha256
            ):
                base_classification = 'not_found'
                reason = 'La fila de esa ruta no tiene un SHA-256 válido.'
            elif record.sha256 == digest:
                base_classification = 'exact_match'
                targets = [(record, review)]
                reason = 'Coinciden la ruta normalizada y el SHA-256.'
            else:
                base_classification = 'modified'
                targets = [(record, review)]
                reason = 'La ruta coincide, pero el SHA-256 del archivo cambió.'
        else:
            hash_records = by_sha.get(digest, [])
            if len(hash_records) == 1:
                base_classification = 'possible_move'
                targets = hash_records
                reason = (
                    'El contenido coincide en otra ruta; puede ser un traslado '
                    'o una copia distinta.'
                )
            elif len(hash_records) > 1:
                base_classification = 'ambiguous'
                targets = hash_records
                reason = (
                    'Hay varias copias indexadas con el SHA-256; no se puede '
                    'identificar la copia original.'
                )
            else:
                base_classification = 'not_found'
                reason = 'No hay una ruta coincidente ni un SHA-256 indexado igual.'

        result['match_classification'] = base_classification
        result['classification'] = base_classification
        result['reason'] = reason
        if len(targets) == 1:
            record, review = targets[0]
            item['target_record'] = record
            item['target_review'] = review
            result['proposed_file'] = _target_summary(record, review)
            if (
                base_classification in ('exact_match', 'possible_move')
                and review is not None
            ):
                result['classification'] = 'existing_decision'
                same_decision = (
                    review.sha256 == digest
                    and review.decision == source['decision']
                )
                result['existing_decision'] = {
                    'decision': review.decision,
                    'sha256': review.sha256,
                    'matches_archive': same_decision,
                }
                result['reason'] = (
                    reason + (
                        ' En destino ya existe la misma decisión.'
                        if same_decision
                        else ' En destino ya existe una decisión distinta.'
                    )
                )
        elif targets:
            result['candidate_files'] = [
                _target_summary(record, review)
                for record, review in targets
            ]

        if result['classification'] == 'exact_match':
            result['requires_human_intervention'] = False
            result['recoverable_automatically'] = True
        else:
            result['requires_human_intervention'] = True
            result['recoverable_automatically'] = False

    groups = defaultdict(list)
    for item in wrappers:
        groups[item['source']['reviewed_sha256']].append(item)

    target_owners = defaultdict(list)
    for item in wrappers:
        if (
            item['target_record'] is not None
            and item['result']['match_classification']
            in ('exact_match', 'possible_move')
        ):
            target_owners[item['target_record'].id].append(item)
    for owners in target_owners.values():
        if len(owners) > 1:
            for item in owners:
                _set_group_conflict(
                    item['result'],
                    'Más de una decisión antigua apunta a la misma fila nueva.',
                )

    for digest, group in groups.items():
        keepers = [
            item for item in group
            if item['source']['decision'] == 'keep'
        ]
        candidates = [
            item for item in group
            if item['source']['decision'] == 'candidate'
        ]
        if len(keepers) > 1:
            for item in group:
                _set_group_conflict(
                    item['result'],
                    'El grupo antiguo contiene más de una decisión keep.',
                )
            continue
        if candidates and len(keepers) != 1:
            for item in candidates:
                _set_group_conflict(
                    item['result'],
                    'Hay decisiones candidate sin un único keep en el grupo.',
                )
            continue
        if not keepers:
            continue

        keeper = keepers[0]
        keeper_result = keeper['result']
        keeper_class = keeper_result['match_classification']
        keeper_review = keeper['target_review']
        keeper_target = keeper['target_record']
        keeper_is_confirmed = (
            (
                keeper_class == 'exact_match'
                and keeper_result['classification'] == 'exact_match'
            )
            or (
                keeper_result['classification'] == 'existing_decision'
                and keeper_review is not None
                and keeper_review.sha256 == digest
                and keeper_review.decision == 'keep'
            )
        )
        keeper_needs_human = (
            keeper_class == 'possible_move'
            and keeper_result['classification'] == 'possible_move'
        )

        current_keep_ids = {
            record.id
            for record, review in by_sha.get(digest, [])
            if review is not None
            and review.sha256 == digest
            and review.decision == 'keep'
        }
        conflicting_current_keeps = (
            len(current_keep_ids) > 1
            or (
                current_keep_ids
                and keeper_target is not None
                and current_keep_ids != {keeper_target.id}
            )
        )
        if conflicting_current_keeps:
            for item in group:
                _set_group_conflict(
                    item['result'],
                    'El grupo nuevo ya contiene un keep incompatible.',
                )
            continue

        if candidates and not (keeper_is_confirmed or keeper_needs_human):
            for item in candidates:
                _set_group_conflict(
                    item['result'],
                    'El keep del grupo no tiene una correspondencia recuperable.',
                )
            continue

        if keeper_needs_human:
            for item in candidates:
                if item['result']['classification'] == 'exact_match':
                    item['result']['requires_human_intervention'] = True
                    item['result']['recoverable_automatically'] = False
                    item['result']['reason'] += (
                        ' La decisión depende de confirmar primero el posible '
                        'traslado del keep.'
                    )

    return _build_report(document, results, [])


def _build_report(
    document: dict,
    results: list[dict],
    validation_errors: list[dict],
) -> dict:
    counts = Counter(item['classification'] for item in results)
    source_integrity = document.get('integrity')
    source_integrity_valid = (
        isinstance(source_integrity, dict)
        and source_integrity.get('valid') is True
    )
    archive_valid = (
        not validation_errors
        and source_integrity_valid
        and all(item['classification'] != 'invalid' for item in results)
    )
    return {
        'archive_format': document.get('format'),
        'archive_format_version': document.get('format_version'),
        'archive_checksum': (
            source_integrity.get('payload_sha256')
            if isinstance(source_integrity, dict)
            else None
        ),
        'archive_valid': archive_valid,
        'validation_errors': validation_errors,
        'summary': {
            'decision_count': len(results),
            'classifications': dict(counts),
            'automatically_recoverable_count': sum(
                1 for item in results
                if item['recoverable_automatically']
            ),
            'requires_human_intervention_count': sum(
                1 for item in results
                if item['requires_human_intervention']
            ),
        },
        'decisions': results,
    }


def _restore_datetime(value: str) -> datetime:
    parsed = datetime.fromisoformat(value.replace('Z', '+00:00'))
    return parsed.astimezone(timezone.utc).replace(tzinfo=None)


def _verify_file_digest(path_value: str, expected_digest: str) -> dict:
    path = Path(path_value)
    initial_stat = path.stat()
    actual_digest = calculate_sha256(path)
    final_stat = path.stat()
    if _stat_signature(initial_stat) != _stat_signature(final_stat):
        raise FileChangedDuringIndexError(
            'El archivo cambió durante la comprobación previa a la restauración.'
        )
    if actual_digest != expected_digest:
        raise ValueError('El SHA-256 actual no coincide con la decisión exportada.')
    return {
        'signature': _stat_signature(final_stat),
        'size_bytes': final_stat.st_size,
        'mtime_ns': final_stat.st_mtime_ns,
    }


def _flush_restored_decisions(session: Session) -> None:
    session.flush()


def _result_item(decision: dict) -> dict:
    proposed = decision.get('proposed_file')
    return {
        'decision_id': decision.get('decision_id'),
        'file_id': decision.get('file_id'),
        'original_path': decision.get('original_path'),
        'reviewed_sha256': decision.get('reviewed_sha256'),
        'decision': decision.get('decision'),
        'target_file_id': proposed.get('id') if isinstance(proposed, dict) else None,
        'target_path': proposed.get('path') if isinstance(proposed, dict) else None,
        'status': 'pending',
        'reason': decision.get('reason') or 'Decisión pendiente de restauración.',
    }


def _preview_entries(preview: Any) -> dict[int, dict] | None:
    if not isinstance(preview, dict) or preview.get('archive_valid') is not True:
        return None
    entries = preview.get('decisions')
    if not isinstance(entries, list):
        return None
    mapped = {}
    for entry in entries:
        if not isinstance(entry, dict):
            return None
        decision_id = entry.get('decision_id')
        if type(decision_id) is not int or decision_id in mapped:
            return None
        mapped[decision_id] = entry
    return mapped


def _preview_matches(
    previous: dict,
    current: dict,
    archive_checksum: str,
    preview_checksum: str,
) -> bool:
    if archive_checksum != preview_checksum:
        return False
    if previous.get('decision_id') != current.get('decision_id'):
        return False
    if previous.get('file_id') != current.get('file_id'):
        return False
    if previous.get('decision') != current.get('decision'):
        return False
    if previous.get('reviewed_sha256') != current.get('reviewed_sha256'):
        return False
    if previous.get('match_classification') != 'exact_match':
        return False
    previous_target = previous.get('proposed_file')
    current_target = current.get('proposed_file')
    return (
        isinstance(previous_target, dict)
        and isinstance(current_target, dict)
        and previous_target.get('id') == current_target.get('id')
        and previous_target.get('path') == current_target.get('path')
        and previous_target.get('sha256') == current_target.get('sha256')
    )


def _preview_was_eligible(previous: dict) -> bool:
    if (
        previous.get('classification') == 'exact_match'
        and previous.get('recoverable_automatically') is True
    ):
        return True
    existing = previous.get('existing_decision')
    return (
        previous.get('classification') == 'existing_decision'
        and previous.get('match_classification') == 'exact_match'
        and isinstance(existing, dict)
        and existing.get('matches_archive') is True
    )


def _restore_group_transaction(
    digest: str,
    group: list[dict],
) -> dict[int, dict]:
    connection = db.engine.connect()
    session = None
    outcomes = {}
    try:
        connection.exec_driver_sql('BEGIN IMMEDIATE')
        session = Session(
            bind=connection,
            autoflush=False,
            expire_on_commit=False,
        )
        target_ids = sorted({
            item['result']['target_file_id']
            for item in group
            if item['result']['target_file_id'] is not None
        })
        current_targets = {}
        for batch in _chunks(target_ids):
            rows = session.query(
                MultimediaFile,
                MultimediaDuplicateReview,
            ).outerjoin(
                MultimediaDuplicateReview,
                MultimediaDuplicateReview.file_id == MultimediaFile.id,
            ).filter(MultimediaFile.id.in_(batch)).all()
            current_targets.update({
                record.id: (record, review)
                for record, review in rows
            })

        group_keep_rows = session.query(
            MultimediaDuplicateReview.file_id,
        ).join(
            MultimediaFile,
            MultimediaFile.id == MultimediaDuplicateReview.file_id,
        ).filter(
            MultimediaFile.status == 'indexed',
            MultimediaFile.sha256 == digest,
            MultimediaDuplicateReview.sha256 == digest,
            MultimediaDuplicateReview.decision == 'keep',
        ).all()
        current_keep_ids = {row.file_id for row in group_keep_rows}

        ready_to_insert = []
        for item in group:
            result = item['result']
            if (
                item['kind'] in ('restore', 'check_existing')
                and item.get('verification') is None
            ):
                outcomes[result['decision_id']] = {
                    'status': 'pending',
                    'reason': result['reason'],
                }
                continue
            target_id = result['target_file_id']
            target = current_targets.get(target_id)
            if target is None:
                outcomes[result['decision_id']] = {
                    'status': 'pending',
                    'reason': 'El destino cambió o desapareció desde la previsualización.',
                }
                continue

            record, existing_review = target
            try:
                same_path = (
                    normalize_path(Path(record.path))
                    == normalize_path(Path(result['target_path']))
                )
            except (TypeError, ValueError, OSError):
                same_path = False
            if (
                not same_path
                or record.status != 'indexed'
                or record.sha256 != digest
            ):
                outcomes[result['decision_id']] = {
                    'status': 'pending',
                    'reason': 'La ruta, el estado o el SHA del destino cambió.',
                }
                continue

            verification = item.get('verification')
            if verification is not None:
                try:
                    current_stat = Path(record.path).stat()
                except (FileNotFoundError, PermissionError, OSError, ValueError) as exc:
                    outcomes[result['decision_id']] = {
                        'status': 'pending',
                        'reason': f'No se pudo volver a verificar el archivo: {exc}',
                    }
                    continue
                if (
                    _stat_signature(current_stat) != verification['signature']
                    or record.size_bytes != verification['size_bytes']
                    or record.mtime_ns != verification['mtime_ns']
                ):
                    outcomes[result['decision_id']] = {
                        'status': 'pending',
                        'reason': (
                            'El archivo o sus metadatos cambiaron después de '
                            'calcular el SHA-256.'
                        ),
                    }
                    continue

            source = item['source']
            if existing_review is not None:
                identical = (
                    existing_review.sha256 == digest
                    and existing_review.decision == source['decision']
                )
                outcomes[result['decision_id']] = {
                    'status': 'already_existing' if identical else 'conflict',
                    'reason': (
                        'La misma decisión ya está aplicada.'
                        if identical
                        else 'El destino ya tiene una decisión diferente.'
                    ),
                }
                continue

            if item['kind'] == 'check_existing':
                outcomes[result['decision_id']] = {
                    'status': 'pending',
                    'reason': (
                        'La decisión existente cambió desde la previsualización; '
                        'genera una nueva previsualización.'
                    ),
                }
                continue
            if item['kind'] == 'check_conflict':
                outcomes[result['decision_id']] = {
                    'status': 'pending',
                    'reason': (
                        'El conflicto cambió desde la previsualización; '
                        'genera una nueva previsualización.'
                    ),
                }
                continue

            ready_to_insert.append(item)

        source_keepers = [
            item for item in group
            if item['source']['decision'] == 'keep'
        ]
        planned_keep_ids = {
            item['result']['target_file_id']
            for item in ready_to_insert
            if item['source']['decision'] == 'keep'
        }
        all_keep_ids = current_keep_ids | planned_keep_ids
        keep_target_id = (
            source_keepers[0]['result']['target_file_id']
            if len(source_keepers) == 1
            else None
        )
        keeper_file_verified = (
            len(source_keepers) == 1
            and source_keepers[0].get('verification') is not None
        )
        keep_is_valid = (
            len(source_keepers) == 1
            and keeper_file_verified
            and len(all_keep_ids) == 1
            and keep_target_id in all_keep_ids
        )

        if len(current_keep_ids) > 1 or len(all_keep_ids) > 1:
            for item in ready_to_insert:
                outcomes[item['result']['decision_id']] = {
                    'status': 'conflict',
                    'reason': 'El grupo ya tiene un keep incompatible.',
                }
            ready_to_insert = []

        if not keep_is_valid:
            for item in list(ready_to_insert):
                if item['source']['decision'] == 'candidate':
                    outcomes[item['result']['decision_id']] = {
                        'status': 'pending',
                        'reason': 'No hay un único keep válido para este grupo.',
                    }
                    ready_to_insert.remove(item)

        for item in ready_to_insert:
            session.add(MultimediaDuplicateReview(
                file_id=item['result']['target_file_id'],
                sha256=digest,
                decision=item['source']['decision'],
                updated_at=_restore_datetime(item['source']['updated_at']),
            ))
            outcomes[item['result']['decision_id']] = {
                'status': 'restored',
                'reason': 'Decisión restaurada tras verificar ruta y contenido.',
            }

        if ready_to_insert:
            _flush_restored_decisions(session)
        session.commit()
        connection.commit()
        return outcomes
    except (SQLAlchemyError, OSError, RuntimeError, ValueError):
        if session is not None:
            session.rollback()
        else:
            connection.rollback()
        raise
    finally:
        if session is not None:
            session.close()
        connection.close()


def _restoration_report(
    decisions: list[dict],
    errors: list[dict],
) -> dict:
    counts = Counter(item['status'] for item in decisions)
    return {
        'total_original': len(decisions),
        'restored': counts.get('restored', 0),
        'already_existing': counts.get('already_existing', 0),
        'conflicts': counts.get('conflict', 0),
        'pending': counts.get('pending', 0),
        'errors': counts.get('error', 0),
        'error_details': errors,
        'decisions': decisions,
    }


def restore_duplicate_reviews(
    payload: bytes | str,
    preview: dict,
) -> dict:
    """Restore only previewed exact matches, one short transaction per SHA group."""
    try:
        with Session(bind=db.engine, autoflush=False, expire_on_commit=False) as read_session:
            current_preview = resolve_duplicate_review_restore(
                payload,
                session=read_session,
            )
    except DuplicateReviewRestoreInputError as exc:
        return _restoration_report([], [{
            'code': 'invalid_archive',
            'message': str(exc),
        }])

    results = [
        _result_item(item) for item in current_preview['decisions']
    ]
    errors = []
    if current_preview['archive_valid'] is not True:
        errors.extend(current_preview['validation_errors'])
        for result, resolved in zip(results, current_preview['decisions']):
            if resolved['classification'] == 'invalid':
                result['status'] = 'error'
                result['reason'] = resolved['reason']
                errors.append({
                    'code': 'invalid_decision',
                    'decision_id': result['decision_id'],
                    'message': resolved['reason'],
                })
            else:
                result['status'] = 'pending'
                result['reason'] = 'El archivo de origen no supera la validación.'
        return _restoration_report(results, errors)

    previous_entries = _preview_entries(preview)
    if (
        previous_entries is None
        or preview.get('archive_checksum') != current_preview['archive_checksum']
    ):
        errors.append({
            'code': 'preview_mismatch',
            'message': (
                'La previsualización falta, no es válida o corresponde a otro JSON.'
            ),
        })
        for result in results:
            result['status'] = 'pending'
            result['reason'] = errors[-1]['message']
        return _restoration_report(results, errors)

    resolved_by_id = {
        item['decision_id']: item
        for item in current_preview['decisions']
        if type(item.get('decision_id')) is int
    }
    results_by_id = {
        item['decision_id']: item for item in results
        if type(item.get('decision_id')) is int
    }
    work_by_digest = defaultdict(list)

    for decision_id, resolved in resolved_by_id.items():
        result = results_by_id[decision_id]
        previous = previous_entries.get(decision_id)
        if previous is None or not _preview_matches(
            previous,
            resolved,
            current_preview['archive_checksum'],
            preview.get('archive_checksum'),
        ):
            result['status'] = 'pending'
            result['reason'] = (
                'La correspondencia cambió desde la previsualización.'
            )
            continue

        if resolved['classification'] == 'group_conflict':
            result['status'] = 'conflict'
            result['reason'] = resolved['reason']
            continue
        if not _preview_was_eligible(previous):
            result['status'] = 'pending'
            result['reason'] = (
                'La decisión no era recuperable automáticamente en la '
                'previsualización confirmada.'
            )
            continue

        base_classification = resolved.get('match_classification')
        if base_classification != 'exact_match':
            result['status'] = 'pending'
            result['reason'] = resolved['reason']
            continue

        existing = resolved.get('existing_decision')
        if resolved['classification'] == 'existing_decision':
            kind = (
                'check_existing'
                if existing and existing.get('matches_archive')
                else 'check_conflict'
            )
        elif (
            resolved['classification'] == 'exact_match'
            and resolved['recoverable_automatically']
        ):
            kind = 'restore'
        else:
            result['status'] = 'pending'
            result['reason'] = resolved['reason']
            continue

        work_by_digest[resolved['reviewed_sha256']].append({
            'source': resolved,
            'result': result,
            'kind': kind,
            'verification': None,
        })

    for digest, group in work_by_digest.items():
        for item in group:
            if item['kind'] not in ('restore', 'check_existing'):
                continue
            try:
                item['verification'] = _verify_file_digest(
                    item['result']['target_path'],
                    digest,
                )
            except FileNotFoundError as exc:
                item['result']['status'] = 'pending'
                item['result']['reason'] = f'El archivo no está disponible: {exc}'
            except PermissionError as exc:
                item['result']['status'] = 'pending'
                item['result']['reason'] = f'No se puede leer el archivo: {exc}'
            except FileChangedDuringIndexError as exc:
                item['result']['status'] = 'pending'
                item['result']['reason'] = str(exc)
            except ValueError as exc:
                item['result']['status'] = 'pending'
                item['result']['reason'] = str(exc)
            except OSError as exc:
                item['result']['status'] = 'pending'
                item['result']['reason'] = f'No se pudo verificar el archivo: {exc}'

        try:
            outcomes = _restore_group_transaction(digest, group)
        except (SQLAlchemyError, OSError, RuntimeError, ValueError) as exc:
            errors.append({
                'code': 'group_transaction_failed',
                'sha256': digest,
                'message': str(exc),
            })
            for item in group:
                result = item['result']
                if (
                    item['kind'] in ('restore', 'check_existing')
                    and item.get('verification') is None
                ):
                    continue
                result['status'] = 'error'
                result['reason'] = (
                    'La transacción del grupo se revirtió; puede reintentarse. '
                    + str(exc)
                )
                errors.append({
                    'code': 'decision_transaction_failed',
                    'decision_id': result['decision_id'],
                    'message': result['reason'],
                })
            continue

        for item in group:
            outcome = outcomes.get(item['result']['decision_id'])
            if outcome is not None:
                item['result']['status'] = outcome['status']
                item['result']['reason'] = outcome['reason']

    return _restoration_report(results, errors)
