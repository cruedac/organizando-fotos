from flask import Blueprint, render_template, request, jsonify, current_app, redirect, url_for, Response, abort, send_file
from app.models.database import PhotoScan, PhotoScanSummary, FileType
from app.models.multimedia import (
    MultimediaDiscoveryJob,
    MultimediaIndexJob,
    MultimediaRoot,
    MultimediaVisualJob,
)
from app.routes.multimedia_explorer import bp as explorer_bp
from app.services import multimedia_explorer as explorer, duplicate_recycle
from app.services.file_scanner import scan_for_media_recursive
from app.services.media_metadata import format_size
from app.services.multimedia_index_jobs import INDEX_ACTIVE, IndexJobConflict, find_request, stop_index_job
from app.services.multimedia_index_worker import start_index_process
from app.services.multimedia_indexer import (
    create_index_job,
    get_duplicate_groups,
    get_index_job,
    resume_index_job,
)
from app.services.visual_indexer import (
    create_visual_job,
    get_visual_job,
    resume_visual_job,
    start_visual_thread,
    stop_visual_job,
)
from app.services.visual_hashing import VISUAL_HASH_VERSION
from app.services.visual_similarity import build_similar_groups, get_visual_file
from app.services.multimedia_dashboard import (
    folder_access_allowed,
    get_inventory_overview,
    is_managed_folder,
    list_allowed_roots,
    list_inventory_files,
    list_inventory_jobs,
    operation_lock_scope,
    resolve_managed_folder,
)
from app.services.multimedia_discovery_sources import (
    DiscoverySourceError,
    find_discovery_source_for_path,
    get_discovery_source,
    get_discovery_source_by_id,
    inventory_selection,
    list_discovery_analysis_sources,
)
from app.services.multimedia_folder_discovery import (
    create_discovery_job,
    get_discovery_job,
    list_discovery_roots,
    register_discovery_root,
    resume_discovery_job,
    serialize_discovery_job,
    start_discovery_process,
    stop_discovery_job,
)
from app.services.multimedia_folder_browser import (
    FolderBrowserError,
    list_available_drives,
    list_directory as list_folder_browser_directory,
    validate_directory as validate_folder_browser_directory,
)
from app.services.multimedia_inventory_reset import clear_multimedia_inventory
from app.services.multimedia_worker_activity import get_worker_events
from app.services.duplicate_review import (
    DuplicateReviewError,
    get_duplicate_group_files,
    get_duplicate_review_page,
    get_thumbnail_path,
    validated_duplicate_source,
    save_file_decision,
    mark_location_candidates,
)
from app.services.multimedia_duplicate_review_export import (
    export_duplicate_review_json,
)
from app import db
from datetime import datetime
from pathlib import Path
from io import BytesIO
from PIL import Image, ImageOps
import rawpy
import threading
import queue
import time
import json
import os

bp = Blueprint('photos', __name__, url_prefix='/photos')
from app.routes import photo_quality
bp.add_url_rule('/quality/', 'quality', photo_quality.gallery, methods=['GET', 'POST'])
bp.add_url_rule('/quality/status', 'quality_status', photo_quality.status)
bp.add_url_rule('/quality/original/<int:ident>/<digest>', 'quality_original', photo_quality.original)
bp.register_blueprint(explorer_bp)


@bp.get('/explorer')
def explorer_page():
    return render_template('photos/explorer.html')


def _validated_analysis_source(data):
    root_id = data.get('root_id')
    if type(root_id) is not int:
        raise ValueError('Selecciona una carpeta descubierta para analizar.')
    if 'folder_path' in data:
        raise ValueError('No se permiten rutas físicas enviadas por el cliente.')
    source = get_discovery_source(root_id, data.get('relative_path', ''))
    if data.get('generation', source['job'].generation) != source['job'].generation:
        raise DiscoverySourceError('El descubrimiento activo cambió. Vuelve a seleccionar la carpeta.')
    _, folder = resolve_managed_folder(
        current_app.config,
        root_id,
        data.get('relative_path', ''),
    )
    expected_path = os.path.normcase(os.path.normpath(source['folder'].path))
    actual_path = os.path.normcase(os.path.normpath(str(folder)))
    if expected_path != actual_path:
        raise DiscoverySourceError(
            'La carpeta física ya no coincide con el descubrimiento.'
        )
    source['path'] = folder
    return source


def _persisted_folder_scope():
    root_id = _integer_query_arg('root_id')
    generation = _integer_query_arg('generation')
    folder_id = _integer_query_arg('folder_id')
    if root_id is None or generation is None or folder_id is None:
        raise ValueError('Selecciona una carpeta y una generación activa.')
    try:
        return explorer.folder_scope(folder_id, root_id, generation)
    except (explorer.ExplorerNotFound, explorer.ExplorerGenerationChanged) as exc:
        raise DiscoverySourceError('La carpeta ya no pertenece al manifiesto activo.') from exc


def _dashboard_read_source():
    if 'folder_id' not in request.args:
        return _validated_analysis_source({
            'root_id': request.args.get('root_id', type=int),
            'relative_path': request.args.get('path', ''),
        })
    folder, snapshot = _persisted_folder_scope()
    return {'path': folder.path, 'paths': explorer.folder_paths(folder, snapshot)}


def _validated_job_discovery_source(job):
    source_fields = (
        job.discovery_root_id,
        job.discovery_generation,
        job.discovery_folder_id,
    )
    if all(value is None for value in source_fields):
        if isinstance(job, MultimediaIndexJob):
            raise DiscoverySourceError(
                'Este trabajo SHA-256 no está vinculado a una generación '
                'de descubrimiento. Completa el descubrimiento y crea un '
                'nuevo trabajo.'
            )
        source = find_discovery_source_for_path(job.root_path)
        job.discovery_root_id = source['root'].id
        job.discovery_generation = source['job'].generation
        job.discovery_folder_id = source['folder'].id
        return source
    if any(value is None for value in source_fields):
        raise DiscoverySourceError(
            'Este trabajo no está asociado a un descubrimiento válido. '
            'Completa el descubrimiento y crea un nuevo análisis.'
        )
    source = get_discovery_source_by_id(*source_fields)
    if os.path.normcase(os.path.normpath(job.root_path)) != os.path.normcase(
        os.path.normpath(source['folder'].path)
    ):
        raise DiscoverySourceError(
            'El origen guardado del trabajo ya no coincide con su descubrimiento.'
        )
    return source


def _integer_query_arg(name, default=None):
    value = request.args.get(name)
    if value is None:
        return default
    try:
        return int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError('El parámetro {} debe ser un entero.'.format(name)) from exc


def _ensure_root_idle(root_path: str, excluded_job=None) -> None:
    from app.services.multimedia_indexer import recover_expired_index_jobs
    from app.services.multimedia_metadata_jobs import recover_metadata_jobs
    from app.services.visual_indexer import recover_expired_visual_jobs

    recover_expired_index_jobs()
    recover_metadata_jobs()
    recover_expired_visual_jobs()
    target_path = os.path.normcase(os.path.normpath(root_path))
    active_jobs = [
        ('inventory', job)
        for job in MultimediaIndexJob.query.filter(
            MultimediaIndexJob.status.in_(INDEX_ACTIVE)
        ).all()
    ] + [
        ('visual', job)
        for job in MultimediaVisualJob.query.filter(
            MultimediaVisualJob.status.in_(INDEX_ACTIVE)
        ).all()
    ]
    for job_type, job in active_jobs:
        if excluded_job == (job_type, job.id):
            continue
        existing_path = os.path.normcase(os.path.normpath(job.root_path))
        try:
            common_path = os.path.commonpath((target_path, existing_path))
        except ValueError:
            continue
        if common_path in (target_path, existing_path):
            raise RuntimeError(
                'Ya hay un trabajo activo en esta carpeta o una carpeta contenida.'
            )


@bp.route('/api/inventory/jobs', methods=['POST'])
def start_multimedia_index():
    """Create and start a durable multimedia inventory job."""
    data = request.get_json(silent=True) or {}
    if not isinstance(data, dict):
        return jsonify({'error': 'El cuerpo JSON debe ser un objeto.'}), 400
    force_rehash = data.get('force_rehash', False)
    if not isinstance(force_rehash, bool):
        return jsonify({'error': 'force_rehash debe ser booleano.'}), 400
    try:
        source = _validated_analysis_source(data)
        root = source['path']
    except DiscoverySourceError as exc:
        return jsonify({'error': str(exc)}), 409
    except ValueError as exc:
        return jsonify({'error': str(exc)}), 400
    except FileNotFoundError:
        return jsonify({'error': 'La carpeta indicada no existe.'}), 404
    except NotADirectoryError:
        return jsonify({'error': 'La ruta indicada no es una carpeta.'}), 400
    except PermissionError:
        return jsonify({'error': 'No hay permisos para acceder a la carpeta.'}), 403
    except RuntimeError as exc:
        return jsonify({'error': str(exc)}), 400
    except OSError as exc:
        current_app.logger.warning('No se pudo validar la carpeta %s: %s', data.get('folder_path'), exc)
        return jsonify({'error': 'No se pudo acceder a la carpeta indicada.'}), 400
    if not folder_access_allowed(current_app.config, str(root)):
        return jsonify({'error': 'La carpeta está fuera de las raíces autorizadas.'}), 403

    request_key = data.get('request_key')
    if request_key is not None and (
        not isinstance(request_key, str) or not 1 <= len(request_key) <= 64
        or not request_key.isascii() or not all(char.isalnum() or char in '-_' for char in request_key)
    ):
        return jsonify({'error': 'request_key no es válida.'}), 400
    scope = source['root'].id, source['job'].generation, source['folder'].id
    try:
        job = find_request(request_key)
        if job is None:
            _ensure_root_idle(os.path.normcase(os.path.normpath(str(root))))
            job = create_index_job(
                root, force_rehash=force_rehash, request_key=request_key,
                operation_root=Path(operation_lock_scope(current_app.config, str(root))),
                discovery_root_id=scope[0], discovery_generation=scope[1], discovery_folder_id=scope[2],
            )
        elif (job.discovery_root_id, job.discovery_generation, job.discovery_folder_id, job.force_rehash) != (
            *scope, force_rehash,
        ):
            raise IndexJobConflict('La solicitud SHA ya se usó con otro ámbito o modo.')
    except RuntimeError as exc:
        previous = find_request(request_key)
        if previous is not None and (
            previous.discovery_root_id, previous.discovery_generation,
            previous.discovery_folder_id, previous.force_rehash,
        ) == (*scope, force_rehash):
            job = previous
        else:
            active_job = MultimediaIndexJob.query.filter_by(active_lock='inventory').first()
            return jsonify({'error': str(exc), 'job_id': active_job.id if active_job else None}), 409

    if job.status == 'pending':
        start_index_process(current_app._get_current_object(), job.id)
    return jsonify({
        'job_id': job.id,
        'status': job.status,
        'progress_url': url_for('photos.get_multimedia_index_job', job_id=job.id),
        'resume_url': url_for('photos.resume_multimedia_index_job', job_id=job.id),
        'stop_url': url_for('photos.stop_multimedia_index_job', job_id=job.id),
    }), 202


@bp.route('/api/inventory/metadata/jobs', methods=['POST'])
def start_multimedia_metadata():
    from app.services.multimedia_metadata import MetadataError
    from app.services.multimedia_metadata_jobs import create_metadata_job, serialize_metadata_job
    from app.services.multimedia_metadata_worker import start_metadata_process
    from app.services.multimedia_metadata_view import metadata_blocker

    data = request.get_json(silent=True)
    if not isinstance(data, dict) or type(data.get('generation')) is not int:
        return jsonify({'error': 'Se requiere la generación activa.'}), 400
    force = data.get('force', False)
    if type(force) is not bool:
        return jsonify({'error': 'force debe ser booleano.'}), 400
    source = None
    try:
        source = _validated_analysis_source(data)
        if not folder_access_allowed(current_app.config, str(source['path'])):
            abort(403)
        _ensure_root_idle(str(source['path']))
        job = create_metadata_job(
            source['root'].id, source['job'].generation, source['folder'].id, force=force,
        )
    except DiscoverySourceError:
        return jsonify({'error': 'active_manifest_unavailable'}), 409
    except (ValueError, OSError):
        return jsonify({'error': 'invalid_metadata_scope'}), 400
    except RuntimeError as exc:
        blocker = metadata_blocker(source['root'].root_path) if source else None
        return jsonify({
            'error': str(exc) if type(exc) is MetadataError else 'overlapping_operation',
            'blocker': blocker,
        }), 409
    try:
        start_metadata_process(current_app._get_current_object(), job.id)
    except MetadataError as exc:
        return jsonify({'error': str(exc), 'job_id': job.id}), 503
    return jsonify({
        'job': serialize_metadata_job(job),
        'progress_url': url_for('photos.get_multimedia_metadata_job', job_id=job.id),
    }), 202


@bp.route('/api/inventory/metadata', methods=['GET'])
def get_multimedia_metadata_overview():
    from app.services.multimedia_metadata_view import metadata_overview

    try:
        root_id = _integer_query_arg('root_id')
        generation = _integer_query_arg('generation')
        page = _integer_query_arg('page', 1)
        if root_id is None or generation is None or page < 1:
            raise ValueError
        if 'folder_id' in request.args:
            folder, snapshot = _persisted_folder_scope()
        else:
            source = get_discovery_source(root_id, request.args.get('path', ''))
            if source['job'].generation != generation:
                raise DiscoverySourceError('La generación activa cambió.')
            folder, snapshot = explorer.folder_scope(source['folder'].id, root_id, generation)
        source = {'folder': folder, 'root': db.session.get(MultimediaRoot, root_id),
                  'job': db.session.get(MultimediaDiscoveryJob, snapshot['job_id'])}
        totals = explorer.inventory_coverage(folder, snapshot)['accumulated']
        return jsonify(metadata_overview(
            source, page, totals=totals, scoped_folders=explorer.folder_ids(folder, snapshot),
        ))
    except (DiscoverySourceError, explorer.ExplorerGenerationChanged, explorer.ExplorerNotFound):
        return jsonify({'error': 'active_manifest_unavailable'}), 409
    except ValueError:
        return jsonify({'error': 'invalid_metadata_scope'}), 400


@bp.route('/inventory/metadata/files/<int:file_id>')
def view_multimedia_file_metadata(file_id):
    from app.services.multimedia_metadata_view import STATUS_LABELS, get_file_metadata
    from app.services.multimedia_places import place_name

    result = get_file_metadata(file_id)
    if result is None:
        abort(404)
    file, metadata, state = result
    return render_template(
        'photos/metadata_detail.html', file=file, metadata=metadata,
        location_name=place_name(metadata.payload, metadata.latitude, metadata.longitude) if metadata else None,
        state=state, status_label=STATUS_LABELS[state],
    )


@bp.route('/api/inventory/metadata/jobs/<int:job_id>', methods=['GET'])
def get_multimedia_metadata_job(job_id):
    from app.models.multimedia import MultimediaMetadataJob
    from app.services.multimedia_metadata_jobs import serialize_metadata_job

    job = db.session.get(MultimediaMetadataJob, job_id)
    if job is None:
        abort(404)
    return jsonify({'job': serialize_metadata_job(job)})


@bp.route('/api/inventory/metadata/jobs/<int:job_id>/stop', methods=['POST'])
def stop_multimedia_metadata_job(job_id):
    from app.services.multimedia_metadata_jobs import serialize_metadata_job, stop_metadata_job

    job = stop_metadata_job(job_id)
    if job is None:
        abort(404)
    return jsonify({'job': serialize_metadata_job(job)}), 202 if job.status == 'stopping' else 200


@bp.route('/api/inventory/metadata/jobs/<int:job_id>/resume', methods=['POST'])
def resume_multimedia_metadata_job(job_id):
    from app.services.multimedia_metadata import MetadataError
    from app.services.multimedia_metadata_jobs import resume_metadata_job, serialize_metadata_job
    from app.services.multimedia_metadata_worker import start_metadata_process

    try:
        job = resume_metadata_job(job_id)
    except (DiscoverySourceError, ValueError):
        return jsonify({'error': 'active_manifest_unavailable'}), 409
    except MetadataError as exc:
        return jsonify({'error': str(exc)}), 409
    if job is None:
        abort(404)
    try:
        start_metadata_process(current_app._get_current_object(), job.id)
    except MetadataError as exc:
        return jsonify({'error': str(exc), 'job_id': job.id}), 503
    return jsonify({'job': serialize_metadata_job(job)}), 202


@bp.route('/api/inventory/metadata/jobs/<int:job_id>/errors', methods=['GET'])
def get_multimedia_metadata_errors(job_id):
    from app.models.multimedia import MultimediaMetadataCheckpoint, MultimediaMetadataJob

    if db.session.get(MultimediaMetadataJob, job_id) is None:
        abort(404)
    try:
        limit = _integer_query_arg('limit', 50)
        after = _integer_query_arg('after', 0)
        if not 1 <= limit <= 200 or after < 0:
            raise ValueError
    except ValueError:
        return jsonify({'error': 'Paginación no válida.'}), 400
    checkpoints = MultimediaMetadataCheckpoint.query.filter_by(job_id=job_id, outcome='error').filter(
        MultimediaMetadataCheckpoint.file_id > after,
    ).order_by(MultimediaMetadataCheckpoint.file_id).limit(limit + 1).all()
    return jsonify({
        'errors': [{'file_id': row.file_id, 'code': row.error_code} for row in checkpoints[:limit]],
        'next_after': checkpoints[limit - 1].file_id if len(checkpoints) > limit else None,
    })


@bp.route('/api/inventory/jobs/<int:job_id>', methods=['GET'])
def get_multimedia_index_job(job_id):
    """Return persisted progress for an inventory job."""
    job = get_index_job(job_id)
    if job is None:
        abort(404)
    return jsonify(job)


@bp.route('/api/inventory/jobs/<int:job_id>/stop', methods=['POST'])
def stop_multimedia_index_job(job_id):
    existing = db.session.get(MultimediaIndexJob, job_id)
    if existing is None:
        abort(404)
    if not is_managed_folder(current_app.config, existing.root_path):
        abort(403)
    try:
        job = stop_index_job(job_id)
    except RuntimeError as exc:
        return jsonify({'error': str(exc)}), 409
    if job is None:
        abort(404)
    return jsonify({'job_id': job.id, 'status': job.status}), 202 if job.status == 'stopping' else 200


@bp.route('/api/inventory/jobs/<int:job_id>/resume', methods=['POST'])
def resume_multimedia_index_job(job_id):
    """Resume an interrupted job from its root, reusing unchanged file hashes."""
    existing_job = MultimediaIndexJob.query.get(job_id)
    if existing_job is None:
        abort(404)
    if not folder_access_allowed(current_app.config, existing_job.root_path):
        return jsonify({'error': 'La carpeta está fuera de las raíces autorizadas.'}), 403
    try:
        _ensure_root_idle(
            existing_job.root_path,
            excluded_job=('inventory', job_id),
        )
        job = resume_index_job(
            job_id,
            operation_root=Path(operation_lock_scope(
                current_app.config,
                existing_job.root_path,
            )),
        )
    except RuntimeError as exc:
        return jsonify({'error': str(exc)}), 409
    if job is None:
        abort(404)

    start_index_process(current_app._get_current_object(), job.id)
    return jsonify({
        'job_id': job.id,
        'status': 'pending',
        'progress_url': url_for('photos.get_multimedia_index_job', job_id=job.id),
    }), 202


@bp.route('/api/inventory/duplicates', methods=['GET'])
def get_multimedia_duplicates():
    """Return exact duplicate files grouped by SHA-256."""
    limit = request.args.get('limit', default=100, type=int)
    if limit is None or limit < 1 or limit > 500:
        return jsonify({'error': 'limit debe estar entre 1 y 500.'}), 400
    return jsonify({'groups': get_duplicate_groups(limit=limit)})


@bp.route('/inventory')
def inventory_dashboard():
    return render_template(
        'photos/inventory.html',
        visual_enabled=current_app.config.get('VISUAL_ANALYSIS_ENABLED', True),
    )


@bp.route('/inventory/discovery/jobs/<int:job_id>')
def inventory_discovery_job_detail(job_id):
    record = db.session.get(MultimediaDiscoveryJob, job_id)
    if record is None:
        abort(404)
    job = serialize_discovery_job(record)
    status_labels = {
        'pending': 'Pendiente',
        'running': 'En ejecución',
        'stopping': 'Deteniendo',
        'blocked': 'Bloqueado',
        'completed': 'Completado',
        'completed_with_errors': 'Completado con errores',
        'stopped': 'Detenido',
        'cancelled': 'Detenido',
        'interrupted': 'Interrumpido',
        'failed': 'Error',
        'error': 'Error',
        'worker_lost': 'Worker desaparecido',
        'blocked': 'Worker vivo sin heartbeat reciente',
        'stalled': 'Sin progreso reciente',
    }
    return render_template(
        'photos/discovery_detail.html',
        job=job,
        status_label=status_labels.get(job['status'], job['status']),
    )


def _duplicate_reference():
    token = request.args.get('reference')
    if token is None:
        return None
    kind, _, value = token.partition('-')
    if not value.isascii() or not value.isdecimal() or len(value) > 18:
        abort(400)
    if kind == 'folder':
        try:
            row, _ = explorer.folder_scope(int(value), None, None)
        except (explorer.ExplorerNotFound, explorer.ExplorerGenerationChanged):
            abort(404)
    elif kind in ('scan', 'summary'):
        row = (PhotoScan if kind == 'scan' else PhotoScanSummary).query.get_or_404(int(value))
    else:
        abort(400)
    if not row.path or not os.path.isabs(row.path):
        abort(400)
    return os.path.normcase(os.path.normpath(row.path))


@bp.route('/inventory/duplicates')
def duplicate_review_page():
    return render_template('photos/duplicate_review.html',
                           reference_path=_duplicate_reference(),
                           visual_enabled=current_app.config.get('VISUAL_ANALYSIS_ENABLED', True))


def _duplicate_filters():
    return dict(
        location=request.args.get('location', 'all'),
        review=request.args.get('review', 'all'),
        min_copies=_integer_query_arg('min_copies', 2),
        max_copies=_integer_query_arg('max_copies'),
        min_size=_integer_query_arg('min_size', 0),
        max_size=_integer_query_arg('max_size'),
    )


@bp.post('/api/inventory/duplicate-review/delete')
def delete_duplicate_candidates():
    from app.services.duplicate_delete import selection, authorize, delete_one
    from app import db
    if (request.remote_addr not in ('127.0.0.1', '::1')
            or request.host.lower().split(':')[0] not in ('localhost', '127.0.0.1')
            or request.headers.get('Origin') != request.host_url.rstrip('/') or not request.is_json):
        return jsonify(error='Realiza esta operación desde el equipo local.'), 403
    data = request.get_json()
    if not isinstance(data, dict):
        return jsonify(error='Solicitud inválida.'), 400
    try:
        rows = selection(current_app.config, _duplicate_reference(), _duplicate_filters())
        token = authorize(rows, data)
    except ValueError as exc:
        return jsonify(error=str(exc)), 400
    if token:
        return jsonify(token=token, files=rows if data['step'] == 'preview' else [])
    for count, row in enumerate(rows):
        try:
            delete_one(current_app.config, row)
        except Exception as exc:
            db.session.rollback()
            current_app.logger.exception('Borrado detenido en %s', row['path'])
            return jsonify(deleted=count, stopped=row['path'], reason=str(exc))
    return jsonify(deleted=len(rows))


@bp.route('/api/inventory/duplicate-review', methods=['PUT'])
def mark_duplicate_location():
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify(error='Solicitud no válida.'), 400
    try:
        return jsonify(mark_location_candidates(
            current_app.config, _duplicate_reference(), data.get('target'), **_duplicate_filters(),
        ))
    except ValueError as exc:
        return jsonify(error=str(exc)), 400


@bp.route('/api/inventory/duplicate-review', methods=['GET'])
def get_duplicate_review_groups():
    try:
        reference = _duplicate_reference()
        result = get_duplicate_review_page(
            current_app.config,
            reference=reference,
            page=_integer_query_arg('page', 1),
            per_page=_integer_query_arg('per_page', 20),
            sort=request.args.get('sort', 'copies'),
            order=request.args.get('order', 'desc'),
            **_duplicate_filters(),
        )
        if reference:
            result['coverage'] = explorer.scan_inventory({0: reference}, descendants=True, sha_only=True)[0]
    except ValueError as exc:
        return jsonify({'error': str(exc)}), 400
    return jsonify(result)


@bp.route('/api/inventory/duplicate-review/export', methods=['GET'])
def export_duplicate_reviews():
    payload = export_duplicate_review_json()
    return send_file(
        BytesIO(payload),
        mimetype='application/json',
        as_attachment=True,
        download_name='multimedia-duplicate-reviews.json',
    )


@bp.route('/api/inventory/duplicate-review/<digest>', methods=['PUT'])
def save_duplicate_review(digest):
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({'error': 'El cuerpo JSON debe ser un objeto.'}), 400
    try:
        result = save_file_decision(
            current_app.config,
            digest,
            data.get('file_id'),
            data.get('state'),
        )
    except DuplicateReviewError as exc:
        return jsonify({'error': str(exc)}), 400
    return jsonify(result)


@bp.route('/api/inventory/duplicate-review/<digest>', methods=['GET'])
def get_duplicate_review_group_files(digest):
    try:
        result = get_duplicate_group_files(
            current_app.config,
            digest,
            reference=_duplicate_reference(),
            page=_integer_query_arg('page', 1),
            per_page=_integer_query_arg('per_page', 24),
        )
    except DuplicateReviewError as exc:
        return jsonify({'error': str(exc)}), 400
    return jsonify(result)


@bp.post('/api/inventory/duplicate-review/<int:file_id>/open-folder')
def open_duplicate_folder(file_id):
    if (request.remote_addr not in ('127.0.0.1', '::1') or not request.is_json
            or request.headers.get('Origin', request.host_url.rstrip('/')) != request.host_url.rstrip('/')):
        return jsonify(error='Abre la aplicación desde este equipo para acceder al Explorador.'), 403
    if os.name != 'nt':
        return jsonify(error='El Explorador de archivos solo está disponible en Windows.'), 400
    try:
        source, _ = validated_duplicate_source(current_app.config, file_id)
        os.startfile(str(source.parent))
    except FileNotFoundError as exc:
        return jsonify(error=str(exc)), 404
    except PermissionError:
        return jsonify(error='No se permite abrir esta ubicación.'), 403
    except OSError:
        return jsonify(error='No se pudo abrir la carpeta en el Explorador de Windows.'), 503
    return jsonify(status='ok')


@bp.route('/api/inventory/duplicate-review/<int:file_id>/thumbnail', methods=['GET'])
def get_duplicate_thumbnail(file_id):
    try:
        thumbnail_path = get_thumbnail_path(current_app.config, file_id)
    except FileNotFoundError as exc:
        return jsonify({'error': str(exc)}), 404
    except PermissionError as exc:
        return jsonify({'error': str(exc)}), 403
    except ValueError as exc:
        return jsonify({'error': str(exc)}), 415
    return send_file(
        thumbnail_path,
        mimetype='image/jpeg',
        conditional=True,
        max_age=86400,
    )


@bp.route('/api/inventory/folders', methods=['GET'])
def get_inventory_roots():
    return jsonify({'roots': list_allowed_roots(current_app.config)})


@bp.route('/api/inventory/discovery/roots', methods=['GET'])
def get_discovery_roots():
    return jsonify({'roots': list_discovery_roots()})


@bp.route('/api/inventory/discovery/analysis-sources', methods=['GET'])
def get_discovery_analysis_sources():
    if request.args.get('workspace') == '1':
        return jsonify(roots=explorer.roots(), sources=explorer.analysis_sources())
    return jsonify({
        'sources': (explorer.analysis_sources() if request.args.get('compact') == '1'
                    else list_discovery_analysis_sources()),
        'message': (
            'Primero completa correctamente el descubrimiento de carpetas.'
        ),
    })


@bp.get('/api/inventory/workspace/jobs')
def get_inventory_workspace_jobs():
    from app.models.multimedia import MultimediaOperationLock
    from app.services.multimedia_dashboard import list_scoped_inventory_jobs
    from app.services.multimedia_operation_lock import paths_overlap

    root = db.session.get(MultimediaRoot, request.args.get('root_id', type=int))
    if root is None:
        abort(404)
    folder = None
    if 'folder_id' in request.args:
        try:
            folder, _ = _persisted_folder_scope()
        except DiscoverySourceError:
            return jsonify(error='La generación activa cambió.'), 409
        except ValueError as exc:
            return jsonify(error=str(exc)), 400
    locks = [{'type': lock.job_type, 'id': lock.job_id} for lock in MultimediaOperationLock.query.all()
             if paths_overlap(root.root_path, lock.root_path)]
    return jsonify(jobs=list_scoped_inventory_jobs(
        folder, root.active_generation, root=root, descendants=request.args.get('descendants', '1') != '0',
    ),
                   locks=locks, generation=root.active_generation)


@bp.route('/api/inventory/discovery/folder-browser/drives', methods=['GET'])
def get_discovery_folder_browser_drives():
    try:
        return jsonify({'drives': list_available_drives()})
    except FolderBrowserError as exc:
        return jsonify({'error': str(exc)}), exc.status_code


@bp.route('/api/inventory/discovery/folder-browser/directories', methods=['GET'])
def get_discovery_folder_browser_directories():
    path = request.args.get('path', '')
    try:
        return jsonify(list_folder_browser_directory(path))
    except FolderBrowserError as exc:
        return jsonify({'error': str(exc)}), exc.status_code


@bp.route('/api/inventory/discovery/folder-browser/select', methods=['POST'])
def select_discovery_folder_browser_directory():
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({'error': 'El cuerpo JSON debe ser un objeto.'}), 400
    try:
        return jsonify(inventory_selection(data.get('path'), compact=request.args.get('compact') == '1'))
    except ValueError as exc:
        return jsonify({'error': str(exc)}), 400


@bp.route('/api/inventory/discovery/roots', methods=['POST'])
def register_inventory_discovery_root():
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({'error': 'El cuerpo JSON debe ser un objeto.'}), 400
    try:
        selection = inventory_selection(data.get('root_path'))
        if selection['relative_path'] and selection['active']:
            return jsonify({'error': 'La carpeta ya está cubierta por una raíz registrada.'}), 409
        result = validate_folder_browser_directory(data.get('root_path'))
        root = register_discovery_root(
            result['path'],
            data.get('label'),
            data.get('location_type'),
            data.get('include_subfolders', True),
        )
    except ValueError as exc:
        return jsonify({'error': str(exc)}), 400
    except RuntimeError as exc:
        return jsonify({'error': str(exc)}), 409
    except FolderBrowserError as exc:
        return jsonify({'error': str(exc)}), exc.status_code
    return jsonify({
        'id': root.id,
        'label': root.label,
        'path': root.root_path,
        'location_type': root.location_type,
        'include_subfolders': root.include_subfolders,
        'availability_status': root.availability_status,
    }), 201


@bp.route('/api/inventory/discovery/jobs', methods=['POST'])
def start_inventory_discovery():
    data = request.get_json(silent=True)
    if not isinstance(data, dict) or type(data.get('root_id')) is not int:
        return jsonify({'error': 'Se requiere un root_id entero.'}), 400
    root = MultimediaRoot.query.get(data['root_id'])
    if root is None:
        abort(404)
    try:
        operation = data.get('operation', 'update')
        if operation not in ('update', 'verify'):
            raise ValueError('Operación de descubrimiento no válida.')
        sha_mode = data.get('sha_mode', 'manual')
        if sha_mode not in ('manual', 'automatic'):
            raise ValueError('El inicio de SHA-256 debe ser manual o automático.')
        selection = inventory_selection(data.get('path', root.root_path))
        if selection['registered_root_id'] != root.id:
            raise ValueError('La carpeta seleccionada no corresponde a esta raíz.')
        job = create_discovery_job(
            root.id,
            recursive=bool(selection['relative_path']),
            verification_path=selection['path'] if operation == 'verify' else None,
            automatic_sha_path=selection['path'] if sha_mode == 'automatic' else None,
        )
    except ValueError as exc:
        return jsonify({'error': str(exc)}), 400
    except RuntimeError as exc:
        return jsonify({'error': str(exc)}), 409
    try:
        start_discovery_process(current_app._get_current_object(), job.id)
    except RuntimeError as exc:
        return jsonify({'error': str(exc)}), 503
    return jsonify({
        'job': serialize_discovery_job(job),
        'progress_url': url_for(
            'photos.get_inventory_discovery_job',
            job_id=job.id,
        ),
        'resume_url': url_for(
            'photos.resume_inventory_discovery_job',
            job_id=job.id,
        ),
    }), 202


@bp.route('/api/inventory/discovery/jobs/<int:job_id>', methods=['GET'])
def get_inventory_discovery_job(job_id):
    job = db.session.get(MultimediaDiscoveryJob, job_id)
    if job is None:
        abort(404)
    root = MultimediaRoot.query.get(job.root_id)
    if root is None:
        abort(404)
    return jsonify({'job': serialize_discovery_job(job)})


@bp.route('/api/inventory/discovery/jobs/<int:job_id>/stop', methods=['POST'])
def stop_inventory_discovery_job(job_id):
    existing_job = MultimediaDiscoveryJob.query.get(job_id)
    if existing_job is None:
        abort(404)
    root = MultimediaRoot.query.get(existing_job.root_id)
    if root is None:
        abort(404)
    try:
        job = stop_discovery_job(job_id)
    except RuntimeError as exc:
        return jsonify({'error': str(exc)}), 409
    if job is None:
        abort(404)
    return jsonify({'job': get_discovery_job(job_id)})


@bp.route('/api/inventory/discovery/jobs/<int:job_id>/resume', methods=['POST'])
def resume_inventory_discovery_job(job_id):
    existing_job = MultimediaDiscoveryJob.query.get(job_id)
    if existing_job is None:
        abort(404)
    root = MultimediaRoot.query.get(existing_job.root_id)
    if root is None:
        abort(404)
    try:
        job = resume_discovery_job(job_id)
    except RuntimeError as exc:
        return jsonify({'error': str(exc)}), 409
    if job is None:
        abort(404)
    try:
        start_discovery_process(current_app._get_current_object(), job.id)
    except RuntimeError as exc:
        return jsonify({'error': str(exc)}), 503
    return jsonify({
        'job': serialize_discovery_job(job),
        'progress_url': url_for(
            'photos.get_inventory_discovery_job',
            job_id=job.id,
        ),
    }), 202


@bp.route('/api/inventory/reset', methods=['POST'])
def reset_multimedia_inventory():
    data = request.get_json(silent=True)
    if not isinstance(data, dict) or data.get('confirmation') != 'REINICIAR INVENTARIO':
        return jsonify({
            'error': 'Confirma la operación escribiendo REINICIAR INVENTARIO.'
        }), 400
    try:
        result = clear_multimedia_inventory()
    except RuntimeError as exc:
        return jsonify({'error': str(exc)}), 409
    return jsonify({
        'message': 'Inventario multimedia vaciado; el esquema y los originales se conservaron.',
        **result,
    })


@bp.route('/api/inventory/dashboard/jobs', methods=['GET'])
def get_inventory_dashboard_jobs():
    try:
        source = _validated_analysis_source({
            'root_id': request.args.get('root_id', type=int),
            'relative_path': request.args.get('path', ''),
        })
        folder = source['path']
    except DiscoverySourceError as exc:
        return jsonify({'error': str(exc)}), 409
    except ValueError as exc:
        return jsonify({'error': str(exc)}), 400
    except FileNotFoundError:
        return jsonify({'error': 'La carpeta ya no está disponible.'}), 404
    except PermissionError:
        return jsonify({'error': 'No hay permisos para consultar esta carpeta.'}), 403
    except OSError as exc:
        current_app.logger.warning('No se pudo consultar la carpeta del historial: %s', exc)
        return jsonify({'error': 'No se pudo consultar la carpeta seleccionada.'}), 400
    return jsonify({
        'jobs': list_inventory_jobs(os.path.normcase(os.path.normpath(str(folder))))
    })


@bp.route(
    '/api/inventory/worker-activity/<job_type>/<int:job_id>',
    methods=['GET'],
)
def get_multimedia_worker_activity(job_type, job_id):
    if job_type not in ('inventory', 'visual', 'discovery'):
        abort(404)
    try:
        limit = _integer_query_arg('limit', 20)
        if job_type == 'discovery':
            job = db.session.get(MultimediaDiscoveryJob, job_id)
            if job is None:
                abort(404)
            events = get_worker_events(job_type, job_id, limit=limit, since=job.created_at)
        else:
            events = get_worker_events(job_type, job_id, limit=limit)
    except ValueError as exc:
        return jsonify({'error': str(exc)}), 400
    return jsonify({
        'events': events
    })


@bp.route('/api/inventory/dashboard/jobs/<job_type>/<int:job_id>/resume', methods=['POST'])
def resume_inventory_dashboard_job(job_type, job_id):
    if job_type not in ('inventory', 'visual'):
        abort(404)
    job_model = MultimediaIndexJob if job_type == 'inventory' else MultimediaVisualJob
    job = job_model.query.get(job_id)
    if job is None:
        abort(404)
    try:
        _validated_job_discovery_source(job)
    except DiscoverySourceError as exc:
        return jsonify({'error': str(exc)}), 409
    if not is_managed_folder(current_app.config, job.root_path):
        return jsonify({'error': 'La carpeta del trabajo ya no está permitida.'}), 403
    try:
        _ensure_root_idle(job.root_path, excluded_job=(job_type, job_id))
        if job_type == 'inventory':
            job = resume_index_job(
                job_id,
                operation_root=Path(operation_lock_scope(
                    current_app.config,
                    job.root_path,
                )),
            )
            thread_starter = start_index_process
        else:
            if not current_app.config.get('VISUAL_ANALYSIS_ENABLED', True):
                return jsonify({'error': 'El análisis visual no está disponible.'}), 503
            job = resume_visual_job(
                job_id,
                operation_root=Path(operation_lock_scope(
                    current_app.config,
                    job.root_path,
                )),
            )
            thread_starter = start_visual_thread
    except RuntimeError as exc:
        return jsonify({'error': str(exc)}), 409
    if job is None:
        abort(404)
    thread_starter(current_app._get_current_object(), job.id)
    return jsonify({'job_id': job.id, 'status': 'pending'}), 202


@bp.route('/api/inventory/dashboard/overview', methods=['GET'])
def get_inventory_dashboard_overview():
    try:
        source = _dashboard_read_source()
        folder = source['path']
    except DiscoverySourceError as exc:
        return jsonify({'error': str(exc)}), 409
    except ValueError as exc:
        return jsonify({'error': str(exc)}), 400
    except FileNotFoundError:
        return jsonify({'error': 'La carpeta ya no está disponible.'}), 404
    except PermissionError:
        return jsonify({'error': 'No hay permisos para consultar esta carpeta.'}), 403
    except OSError as exc:
        current_app.logger.warning('No se pudo consultar la carpeta del inventario: %s', exc)
        return jsonify({'error': 'No se pudo consultar la carpeta seleccionada.'}), 400
    return jsonify(get_inventory_overview(
        os.path.normcase(os.path.normpath(str(folder))),
        allowed_directories=source['paths'],
    ))


@bp.route('/api/inventory/dashboard/files', methods=['GET'])
def get_inventory_dashboard_files():
    page = request.args.get('page', default=1, type=int)
    per_page = request.args.get('per_page', default=50, type=int)
    if page is None or page < 1 or per_page is None or not 1 <= per_page <= 100:
        return jsonify({'error': 'La paginación no es válida.'}), 400
    try:
        source = _dashboard_read_source()
        folder = source['path']
    except DiscoverySourceError as exc:
        return jsonify({'error': str(exc)}), 409
    except ValueError as exc:
        return jsonify({'error': str(exc)}), 400
    except FileNotFoundError:
        return jsonify({'error': 'La carpeta ya no está disponible.'}), 404
    except PermissionError:
        return jsonify({'error': 'No hay permisos para consultar esta carpeta.'}), 403
    except OSError as exc:
        current_app.logger.warning('No se pudo consultar la carpeta del inventario: %s', exc)
        return jsonify({'error': 'No se pudo consultar la carpeta seleccionada.'}), 400
    return jsonify(list_inventory_files(
        os.path.normcase(os.path.normpath(str(folder))),
        page,
        per_page,
        allowed_directories=source['paths'],
    ))


@bp.route('/api/inventory/dashboard/duplicates', methods=['GET'])
def get_inventory_dashboard_duplicates():
    limit = request.args.get('limit', default=100, type=int)
    if limit is None or not 1 <= limit <= 500:
        return jsonify({'error': 'limit debe estar entre 1 y 500.'}), 400
    try:
        source = _dashboard_read_source()
        folder = source['path']
    except DiscoverySourceError as exc:
        return jsonify({'error': str(exc)}), 409
    except ValueError as exc:
        return jsonify({'error': str(exc)}), 400
    except FileNotFoundError:
        return jsonify({'error': 'La carpeta ya no está disponible.'}), 404
    except PermissionError:
        return jsonify({'error': 'No hay permisos para consultar esta carpeta.'}), 403
    except OSError as exc:
        current_app.logger.warning('No se pudieron consultar duplicados en la carpeta: %s', exc)
        return jsonify({'error': 'No se pudo consultar la carpeta seleccionada.'}), 400
    return jsonify({
        'groups': get_duplicate_groups(
            limit=limit,
            root_path=os.path.normcase(os.path.normpath(str(folder))),
            include_paths=False,
            allowed_directories=source['paths'],
        )
    })


@bp.route('/api/inventory/dashboard/visual-groups', methods=['GET'])
def get_inventory_dashboard_visual_groups():
    if not current_app.config.get('VISUAL_ANALYSIS_ENABLED', True):
        return jsonify({'error': 'El análisis visual no está disponible.'}), 503
    level = request.args.get('level', 'moderate')
    limit = request.args.get('limit', default=100, type=int)
    try:
        source = _dashboard_read_source()
        folder = source['path']
        groups = build_similar_groups(
            current_app.config['VISUAL_SIMILARITY_THRESHOLDS'],
            level=level,
            limit=limit,
            algorithm_version=VISUAL_HASH_VERSION,
            root_path=os.path.normcase(os.path.normpath(str(folder))),
            allowed_directories=source['paths'],
        )
    except DiscoverySourceError as exc:
        return jsonify({'error': str(exc)}), 409
    except ValueError as exc:
        return jsonify({'error': str(exc)}), 400
    except FileNotFoundError:
        return jsonify({'error': 'La carpeta ya no está disponible.'}), 404
    except PermissionError:
        return jsonify({'error': 'No hay permisos para consultar esta carpeta.'}), 403
    except OSError as exc:
        current_app.logger.warning('No se pudo consultar similitud en la carpeta: %s', exc)
        return jsonify({'error': 'No se pudo consultar la carpeta seleccionada.'}), 400
    return jsonify({
        'level': level,
        'algorithm_version': VISUAL_HASH_VERSION,
        'thresholds': current_app.config['VISUAL_SIMILARITY_THRESHOLDS'][level],
        'groups': groups,
    })


@bp.route('/api/inventory/visual/jobs', methods=['POST'])
def start_visual_analysis():
    """Start an independent perceptual-hash job for a library or selected IDs."""
    data = request.get_json(silent=True) or {}
    if not isinstance(data, dict):
        return jsonify({'error': 'El cuerpo JSON debe ser un objeto.'}), 400
    force_reanalysis = data.get('force_reanalysis', False)
    if not isinstance(force_reanalysis, bool):
        return jsonify({'error': 'force_reanalysis debe ser booleano.'}), 400
    file_ids = data.get('file_ids')
    if file_ids is not None:
        if not isinstance(file_ids, list) or len(file_ids) > current_app.config.get(
            'VISUAL_MAX_SELECTED_FILES', 1000
        ):
            return jsonify({'error': 'file_ids debe contener como máximo 1000 elementos.'}), 400
    try:
        if not current_app.config.get('VISUAL_ANALYSIS_ENABLED', True):
            return jsonify({'error': 'El análisis visual no está disponible.'}), 503
        source = _validated_analysis_source(data)
        root = source['path']
        if not folder_access_allowed(current_app.config, str(root)):
            return jsonify({'error': 'La carpeta no está registrada en el inventario.'}), 403
        _ensure_root_idle(os.path.normcase(os.path.normpath(str(root))))
        job = create_visual_job(
            root,
            file_ids=file_ids,
            force_reanalysis=force_reanalysis,
            operation_root=Path(operation_lock_scope(current_app.config, str(root))),
            discovered_directories=source['paths'],
            discovery_root_id=source['root'].id,
            discovery_generation=source['job'].generation,
            discovery_folder_id=source['folder'].id,
        )
    except DiscoverySourceError as exc:
        return jsonify({'error': str(exc)}), 409
    except ValueError as exc:
        return jsonify({'error': str(exc)}), 400
    except FileNotFoundError:
        return jsonify({'error': 'La carpeta indicada no existe.'}), 404
    except NotADirectoryError:
        return jsonify({'error': 'La ruta indicada no es una carpeta.'}), 400
    except PermissionError:
        return jsonify({'error': 'No hay permisos para acceder a la carpeta.'}), 403
    except RuntimeError as exc:
        active_job = MultimediaVisualJob.query.filter_by(
            active_lock='visual'
        ).first()
        return jsonify({
            'error': str(exc),
            'job_id': active_job.id if active_job else None,
        }), 409
    except OSError as exc:
        current_app.logger.warning(
            'No se pudo validar la carpeta para análisis visual: %s',
            exc,
        )
        return jsonify({'error': 'No se pudo acceder a la carpeta indicada.'}), 400

    start_visual_thread(current_app._get_current_object(), job.id)
    return jsonify({
        'job_id': job.id,
        'status': 'pending',
        'algorithm_version': VISUAL_HASH_VERSION,
        'progress_url': url_for('photos.get_visual_analysis_job', job_id=job.id),
        'resume_url': url_for('photos.resume_visual_analysis_job', job_id=job.id),
    }), 202


@bp.route('/api/inventory/visual/jobs/<int:job_id>', methods=['GET'])
def get_visual_analysis_job(job_id):
    job = get_visual_job(job_id)
    if job is None:
        abort(404)
    return jsonify(job)


@bp.route('/api/inventory/visual/jobs/<int:job_id>/stop', methods=['POST'])
def stop_multimedia_visual_job(job_id):
    existing = db.session.get(MultimediaVisualJob, job_id)
    if existing is None:
        abort(404)
    if not is_managed_folder(current_app.config, existing.root_path):
        abort(403)
    try:
        job = stop_visual_job(job_id)
    except RuntimeError as exc:
        return jsonify({'error': str(exc)}), 409
    return jsonify({'job_id': job.id, 'status': job.status}), 202 if job.status == 'stopping' else 200


@bp.route('/api/inventory/visual/jobs/<int:job_id>/resume', methods=['POST'])
def resume_visual_analysis_job(job_id):
    existing_job = MultimediaVisualJob.query.get(job_id)
    if existing_job is None:
        abort(404)
    try:
        _validated_job_discovery_source(existing_job)
    except DiscoverySourceError as exc:
        return jsonify({'error': str(exc)}), 409
    if not folder_access_allowed(current_app.config, existing_job.root_path):
        return jsonify({'error': 'La carpeta está fuera de las raíces autorizadas.'}), 403
    if not current_app.config.get('VISUAL_ANALYSIS_ENABLED', True):
        return jsonify({'error': 'El análisis visual no está disponible.'}), 503
    try:
        _ensure_root_idle(
            existing_job.root_path,
            excluded_job=('visual', job_id),
        )
        job = resume_visual_job(
            job_id,
            operation_root=Path(operation_lock_scope(
                current_app.config,
                existing_job.root_path,
            )),
        )
    except RuntimeError as exc:
        return jsonify({'error': str(exc)}), 409
    if job is None:
        abort(404)
    start_visual_thread(current_app._get_current_object(), job.id)
    return jsonify({
        'job_id': job.id,
        'status': 'pending',
        'progress_url': url_for('photos.get_visual_analysis_job', job_id=job.id),
    }), 202


@bp.route('/api/inventory/visual/files/<int:file_id>', methods=['GET'])
def get_visual_analysis(file_id):
    result = get_visual_file(file_id)
    if result is None:
        abort(404)
    return jsonify(result)


@bp.route('/api/inventory/visual/groups', methods=['GET'])
def get_visual_similarity_groups():
    if not current_app.config.get('VISUAL_ANALYSIS_ENABLED', True):
        return jsonify({'error': 'El análisis visual no está disponible.'}), 503
    level = request.args.get('level', 'moderate')
    limit = request.args.get('limit', default=100, type=int)
    try:
        groups = build_similar_groups(
            current_app.config['VISUAL_SIMILARITY_THRESHOLDS'],
            level=level,
            limit=limit,
            algorithm_version=VISUAL_HASH_VERSION,
        )
    except ValueError as exc:
        return jsonify({'error': str(exc)}), 400
    return jsonify({
        'level': level,
        'algorithm_version': VISUAL_HASH_VERSION,
        'thresholds': current_app.config['VISUAL_SIMILARITY_THRESHOLDS'][level],
        'groups': groups,
    })


@bp.route('/api/inventory/visual/thresholds', methods=['GET'])
def get_visual_similarity_thresholds():
    return jsonify({
        'algorithm_version': VISUAL_HASH_VERSION,
        'metric': '64-bit Hamming distance; lower is more similar.',
        'levels': current_app.config['VISUAL_SIMILARITY_THRESHOLDS'],
    })


@bp.route('/')
def index():
    """Página principal de fotos"""
    return render_template('photos/index.html')

@bp.route('/recycle-candidates')
def recycle_candidates():
    query = duplicate_recycle.reviewed_images(current_app.config, 'candidate')
    per_page = 24
    total = query.count()
    pages = max(1, (total + per_page - 1) // per_page)
    page = min(pages, max(1, request.args.get('page', 1, type=int)))
    photos = query.order_by('path').offset((page - 1) * per_page).limit(per_page).all()
    return render_template('photos/recycle_candidates.html', photos=photos, total=total,
                           page=page, pages=pages)


@bp.route('/api/recycle-candidates/<int:file_id>', methods=['POST'])
def recycle_photo(file_id):
    if (request.remote_addr not in ('127.0.0.1', '::1')
            or request.host.split(':')[0].lower() not in ('localhost', '127.0.0.1')
            or request.headers.get('Origin') != request.host_url.rstrip('/')
            or not request.is_json):
        return jsonify(error='Abre la aplicación desde localhost en el equipo Windows.'), 403
    data = request.get_json(silent=True)
    if (not isinstance(data, dict) or data.get('confirm') is not True
            or not isinstance(data.get('sha256'), str) or not isinstance(data.get('path'), str)):
        return jsonify(error='Falta confirmar la foto seleccionada.'), 400
    try:
        duplicate_recycle.recycle_candidate(current_app.config, file_id, data['sha256'], data['path'])
    except ValueError as exc:
        return jsonify(error=str(exc)), 409
    except FileNotFoundError:
        return jsonify(error='Falta una copia o ha cambiado desde la indexación.'), 409
    except Exception:
        current_app.logger.exception('Error al reciclar la candidata %s', file_id)
        return jsonify(error='No se pudo confirmar la operación. Comprueba la papelera y el inventario.'), 503
    return jsonify(recycled=True)


@bp.route('/hub')
def hub():
    """Hub central de Fotos con todas las opciones disponibles"""
    return render_template('photos/hub.html')

@bp.route('/scanner')
def scanner():
    """Keep the former scanner URL working by redirecting to the unified analyzer."""
    return redirect(url_for('main.photos'))

@bp.route('/api/browse-folders', methods=['POST'])
def browse_folders():
    """API endpoint para explorar carpetas del sistema"""
    import os
    from pathlib import Path
    
    data = request.json
    current_path = data.get('path', str(Path.home()))
    
    try:
        path_obj = Path(current_path)
        
        # Validar que el path existe y es un directorio
        if not path_obj.exists():
            return jsonify({'error': 'La ruta no existe'}), 404
        
        if not path_obj.is_dir():
            return jsonify({'error': 'La ruta no es un directorio'}), 400
        
        # Obtener directorios
        directories = []
        try:
            for item in sorted(path_obj.iterdir()):
                if item.is_dir() and not item.name.startswith('.'):
                    try:
                        # Verificar si tenemos permisos de lectura
                        item.stat()
                        directories.append({
                            'name': item.name,
                            'path': str(item),
                            'parent': str(item.parent)
                        })
                    except PermissionError:
                        # Saltar directorios sin permisos
                        pass
        except PermissionError:
            return jsonify({'error': 'Sin permisos para acceder a esta carpeta'}), 403
        
        # Información del directorio actual
        parent_path = str(path_obj.parent) if path_obj.parent != path_obj else None
        
        return jsonify({
            'current_path': str(path_obj),
            'parent_path': parent_path,
            'directories': directories
        })
        
    except Exception as e:
        current_app.logger.error(f"Error browsing folders: {str(e)}")
        return jsonify({'error': str(e)}), 500

@bp.route('/api/get-home-directory', methods=['GET'])
def get_home_directory():
    """Obtiene el directorio home del usuario"""
    from pathlib import Path
    return jsonify({'path': str(Path.home())})

@bp.route('/api/get-drives', methods=['GET'])
def get_drives():
    """Obtiene todas las unidades/drives disponibles en el sistema"""
    import os
    import platform
    from pathlib import Path
    
    drives = []
    system = platform.system()
    
    try:
        if system == 'Windows':
            # En Windows, listar todas las unidades de A: a Z:
            import string
            for letter in string.ascii_uppercase:
                drive = f'{letter}:\\'
                if os.path.exists(drive):
                    try:
                        # Intentar obtener información de la unidad
                        total, used, free = 0, 0, 0
                        try:
                            import shutil
                            usage = shutil.disk_usage(drive)
                            total = usage.total
                            used = usage.used
                            free = usage.free
                        except:
                            pass
                        
                        drives.append({
                            'name': f'Unidad {letter}:',
                            'path': drive,
                            'type': 'drive',
                            'total': total,
                            'used': used,
                            'free': free
                        })
                    except:
                        pass
        else:
            # En Linux/Mac, mostrar puntos de montaje comunes
            common_mounts = [
                ('/', 'Raíz del Sistema'),
                (str(Path.home()), 'Carpeta Personal'),
                ('/media', 'Medios Extraíbles'),
                ('/mnt', 'Puntos de Montaje'),
            ]
            
            for mount_path, name in common_mounts:
                if os.path.exists(mount_path):
                    try:
                        # Verificar si es accesible
                        os.listdir(mount_path)
                        drives.append({
                            'name': name,
                            'path': mount_path,
                            'type': 'mount'
                        })
                    except PermissionError:
                        # Añadir aunque no tenga permisos, el usuario puede necesitarlo
                        drives.append({
                            'name': f'{name} (sin permisos)',
                            'path': mount_path,
                            'type': 'mount'
                        })
            
            # Buscar unidades montadas en /media y /mnt
            for base_path in ['/media', '/mnt']:
                if os.path.exists(base_path):
                    try:
                        for item in os.listdir(base_path):
                            item_path = os.path.join(base_path, item)
                            if os.path.isdir(item_path):
                                drives.append({
                                    'name': item,
                                    'path': item_path,
                                    'type': 'external'
                                })
                    except:
                        pass
        
        return jsonify({'drives': drives})
        
    except Exception as e:
        current_app.logger.error(f"Error getting drives: {str(e)}")
        return jsonify({'error': str(e), 'drives': []}), 500

@bp.route('/scan-summary')
def scan_summary():
    """Lista de resúmenes de escaneo"""
    summaries = PhotoScanSummary.query.order_by(PhotoScanSummary.scan_date.desc()).all()
    return render_template('photos/scan_summary.html', summaries=summaries)

@bp.route('/scan-summary/<int:id>/detail')
def scan_summary_detail(id):
    """Muestra los detalles vinculados al resumen del escaneo."""
    summary = PhotoScanSummary.query.get_or_404(id)
    scans = PhotoScan.query.filter_by(
        photos_scan_summary=summary.id
    ).order_by(PhotoScan.path.asc()).all()
    root_path = summary.path.replace('/', '\\').rstrip('\\').casefold()
    root_prefix = root_path + '\\'
    media_extensions = {
        file_type.extension.lower()
        for file_type in FileType.query.filter(
            FileType.type.in_(['image', 'video', 'audio'])
        ).all()
    }
    scan_details = []
    for scan in scans:
        scan_path = scan.path.replace('/', '\\').rstrip('\\').casefold()
        if scan_path == root_path:
            depth = 0
        elif scan_path.startswith(root_prefix):
            depth = scan_path[len(root_prefix):].count('\\') + 1
        else:
            depth = 0

        has_media_files = False
        folder = Path(scan.path)
        try:
            if folder.is_dir():
                has_media_files = any(
                    item.is_file()
                    and not item.is_symlink()
                    and item.suffix.lower() in media_extensions
                    for item in folder.iterdir()
                )
        except OSError as exc:
            current_app.logger.warning(
                "No se pudo comprobar si la carpeta contiene archivos multimedia %s: %s",
                folder,
                exc
            )

        scan_details.append(
            (scan, format_size(scan.total_size or 0), depth, has_media_files)
        )

    if not scan_details:
        abort(404)

    return render_template(
        'photos/scan_detail.html',
        summary=summary,
        scan_details=scan_details
    )

@bp.route('/scan-summary/<int:id>/detail/<int:scan_id>/files')
def scan_folder_files(id, scan_id):
    """Muestra una galería de imágenes de una carpeta incluida en el escaneo."""
    summary = PhotoScanSummary.query.get_or_404(id)
    scan = PhotoScan.query.filter_by(
        id=scan_id,
        photos_scan_summary=summary.id
    ).first_or_404()
    folder = Path(scan.path)

    if not folder.is_dir():
        abort(404)

    image_extensions = {
        file_type.extension.lower()
        for file_type in FileType.query.filter_by(type='image').all()
    }

    try:
        image_files = []
        for image_path in folder.iterdir():
            if not image_path.is_file() or image_path.suffix.lower() not in image_extensions:
                continue
            try:
                file_size = image_path.stat().st_size
            except OSError as exc:
                current_app.logger.warning(
                    "No se pudo leer el archivo de imagen %s: %s", image_path, exc
                )
                continue

            image_extension = image_path.suffix.lower()
            image_files.append({
                'name': image_path.name,
                'size': format_size(file_size),
                'thumbnail_supported': (
                    image_extension in ('.crw', '.cr2')
                    or image_extension in Image.registered_extensions()
                ),
                'thumbnail_url': url_for(
                    'photos.scan_image_thumbnail',
                    id=summary.id,
                    scan_id=scan.id,
                    filename=image_path.name
                )
            })
    except PermissionError:
        current_app.logger.warning("Sin permisos para listar la carpeta %s", folder)
        abort(403)
    except OSError as exc:
        current_app.logger.error("Error listando la carpeta %s: %s", folder, exc)
        abort(500)

    image_files.sort(key=lambda image: image['name'].casefold())
    return render_template(
        'photos/scan_gallery.html',
        summary=summary,
        scan=scan,
        image_files=image_files
    )

@bp.route('/scan-summary/<int:id>/detail/<int:scan_id>/thumbnail/<path:filename>')
def scan_image_thumbnail(id, scan_id, filename):
    """Genera una miniatura JPEG de una imagen registrada en la carpeta escaneada."""
    summary = PhotoScanSummary.query.get_or_404(id)
    scan = PhotoScan.query.filter_by(
        id=scan_id,
        photos_scan_summary=summary.id
    ).first_or_404()

    if Path(filename).name != filename or '/' in filename or '\\' in filename:
        abort(404)

    image_extensions = {
        file_type.extension.lower()
        for file_type in FileType.query.filter_by(type='image').all()
    }
    image_path = Path(scan.path) / filename
    image_extension = image_path.suffix.lower()
    if (
        image_extension not in image_extensions
        or (
            image_extension not in ('.crw', '.cr2')
            and image_extension not in Image.registered_extensions()
        )
    ):
        abort(404)

    try:
        folder = Path(scan.path).resolve(strict=True)
        resolved_image = image_path.resolve(strict=True)
    except FileNotFoundError:
        abort(404)
    except PermissionError:
        current_app.logger.warning("Sin permisos para leer la carpeta %s", scan.path)
        abort(403)
    except OSError as exc:
        current_app.logger.error("Error resolviendo la ruta de imagen %s: %s", image_path, exc)
        abort(500)

    if resolved_image.parent != folder or not resolved_image.is_file():
        abort(404)

    try:
        if image_extension in ('.crw', '.cr2'):
            with rawpy.imread(str(resolved_image)) as raw_image:
                raw_thumbnail = raw_image.extract_thumb()
            if raw_thumbnail.format == rawpy.ThumbFormat.JPEG:
                source_image = Image.open(BytesIO(raw_thumbnail.data))
            elif raw_thumbnail.format == rawpy.ThumbFormat.BITMAP:
                source_image = Image.fromarray(raw_thumbnail.data)
            else:
                abort(415)
        else:
            source_image = Image.open(resolved_image)

        with source_image as source:
            thumbnail = ImageOps.exif_transpose(source)
            thumbnail.thumbnail((360, 240))
            thumbnail = thumbnail.convert('RGB')
            output = BytesIO()
            thumbnail.save(output, format='JPEG', quality=82, optimize=True)
    except (
        OSError,
        ValueError,
        Image.DecompressionBombError,
        rawpy.LibRawError
    ) as exc:
        current_app.logger.warning("No se pudo generar miniatura para %s: %s", image_path, exc)
        abort(415)

    output.seek(0)
    response = send_file(output, mimetype='image/jpeg', max_age=300)
    response.headers['X-Content-Type-Options'] = 'nosniff'
    return response

@bp.route('/scan-summary/<int:id>/edit', methods=['GET', 'POST'])
def edit_scan_summary(id):
    """Editar un resumen de escaneo"""
    summary = PhotoScanSummary.query.get_or_404(id)
    
    if request.method == 'POST':
        try:
            summary.path = request.form.get('path', summary.path)
            summary.directories_count = int(request.form.get('directories_count', summary.directories_count))
            summary.num_images = int(request.form.get('num_images', summary.num_images))
            summary.num_videos = int(request.form.get('num_videos', summary.num_videos))
            summary.year = int(request.form.get('year')) if request.form.get('year') else summary.year
            summary.month_number = int(request.form.get('month_number')) if request.form.get('month_number') else summary.month_number
            summary.month_text = request.form.get('month_text', summary.month_text)
            summary.total_size = int(request.form.get('total_size', summary.total_size))
            summary.directory = request.form.get('directory', summary.directory)
            summary.total_files = int(request.form.get('total_files', summary.total_files))
            summary.processed_files = int(request.form.get('processed_files', summary.processed_files))
            summary.failed_files = int(request.form.get('failed_files', summary.failed_files))
            summary.status = request.form.get('status', summary.status)
            summary.details = request.form.get('details', summary.details)
            
            db.session.commit()
            return redirect(url_for('photos.scan_summary'))
        except Exception as e:
            current_app.logger.error(f"Error updating scan summary: {str(e)}")
            return render_template('photos/edit_scan_summary.html', summary=summary, error=str(e))
    
    return render_template('photos/edit_scan_summary.html', summary=summary)

@bp.route('/api/scan-summary', methods=['GET'])
def get_scan_summaries():
    """API endpoint para obtener resúmenes de escaneo"""
    summaries = PhotoScanSummary.query.order_by(PhotoScanSummary.scan_date.desc()).all()
    return jsonify([summary.to_dict() for summary in summaries])

@bp.route('/api/scan-summary', methods=['POST'])
def create_scan_summary():
    """API endpoint para crear un nuevo resumen de escaneo"""
    data = request.json
    try:
        summary = PhotoScanSummary(
            path=data.get('path', ''),
            directories_count=data.get('directories_count', 0),
            num_images=data.get('num_images', 0),
            num_videos=data.get('num_videos', 0),
            year=data.get('year'),
            month_number=data.get('month_number'),
            month_text=data.get('month_text', ''),
            total_size=data.get('total_size', 0),
            directory=data.get('directory', ''),
            total_files=data.get('total_files', 0),
            processed_files=data.get('processed_files', 0),
            failed_files=data.get('failed_files', 0),
            status=data.get('status', 'pending'),
            details=data.get('details', '')
        )
        db.session.add(summary)
        db.session.commit()
        return jsonify(summary.to_dict()), 201
    except Exception as e:
        current_app.logger.error(f"Error creating scan summary: {str(e)}")
        return jsonify({'error': str(e)}), 400

@bp.route('/api/scan-summary/<int:id>', methods=['PUT'])
def update_scan_summary(id):
    """API endpoint para actualizar un resumen de escaneo"""
    summary = PhotoScanSummary.query.get_or_404(id)
    data = request.json
    try:
        if 'path' in data:
            summary.path = data['path']
        if 'directories_count' in data:
            summary.directories_count = data['directories_count']
        if 'num_images' in data:
            summary.num_images = data['num_images']
        if 'num_videos' in data:
            summary.num_videos = data['num_videos']
        if 'directory' in data:
            summary.directory = data['directory']
        if 'total_files' in data:
            summary.total_files = data['total_files']
        if 'processed_files' in data:
            summary.processed_files = data['processed_files']
        if 'failed_files' in data:
            summary.failed_files = data['failed_files']
        if 'status' in data:
            summary.status = data['status']
        if 'details' in data:
            summary.details = data['details']
        
        db.session.commit()
        return jsonify(summary.to_dict())
    except Exception as e:
        current_app.logger.error(f"Error updating scan summary: {str(e)}")
        return jsonify({'error': str(e)}), 400

@bp.route('/api/scan-summary/<int:id>', methods=['DELETE'])
def delete_scan_summary(id):
    """API endpoint para eliminar un resumen de escaneo"""
    summary = PhotoScanSummary.query.get_or_404(id)
    try:
        db.session.delete(summary)
        db.session.commit()
        return '', 204
    except Exception as e:
        current_app.logger.error(f"Error deleting scan summary: {str(e)}")
        return jsonify({'error': str(e)}), 400

@bp.route('/api/scan-folder', methods=['POST'])
def scan_folder():
    """API endpoint para escanear una carpeta y devolver resultados"""
    data = request.json
    folder_path = data.get('folder_path')
    scan_subdirs = data.get('scan_subdirs', True)
    file_types = data.get('file_types', ['images', 'videos', 'audio'])
    
    if not folder_path:
        return jsonify({'error': 'Se requiere folder_path'}), 400
    
    path_obj = Path(folder_path)
    if not path_obj.exists():
        return jsonify({'error': 'La ruta no existe'}), 404
    
    if not path_obj.is_dir():
        return jsonify({'error': 'La ruta no es un directorio'}), 400
    
    try:
        # Obtener extensiones de la base de datos
        image_extensions = set()
        video_extensions = set()
        audio_extensions = set()
        
        if 'images' in file_types:
            image_types = FileType.query.filter_by(type='image').all()
            image_extensions = {ft.extension for ft in image_types}
        
        if 'videos' in file_types:
            video_types = FileType.query.filter_by(type='video').all()
            video_extensions = {ft.extension for ft in video_types}
        
        if 'audio' in file_types:
            audio_types = FileType.query.filter_by(type='audio').all()
            audio_extensions = {ft.extension for ft in audio_types}
        
        # Ejecutar escaneo
        scan_results = scan_for_media_recursive(
            folder_path=str(path_obj),
            image_extensions=image_extensions,
            video_extensions=video_extensions,
            audio_extensions=audio_extensions,
            scan_subdirs=scan_subdirs
        )
        
        # Calcular totales
        totals = scan_results.get('totals', {})
        total_files = sum(totals.values())
        
        return jsonify({
            'status': 'ok',
            'folder_path': str(path_obj),
            'totals': totals,
            'by_extension': scan_results.get('by_extension', {}),
            'total_files': total_files,
            'total_size': scan_results.get('total_size', 0),
            'directories': scan_results.get('directories', [])
        })
    
    except Exception as e:
        current_app.logger.error(f"Error scanning folder: {str(e)}")
        return jsonify({'error': str(e)}), 500


# Variable global para almacenar el estado del escaneo actual
_scan_progress = {
    'queue': None,
    'active': False,
    'results': None
}


@bp.route('/api/scan-progress')
def scan_progress():
    """SSE endpoint para progreso en tiempo real del escaneo"""
    def generate():
        # Enviar heartbeat inicial
        yield f"data: {json.dumps({'type': 'heartbeat'})}\n\n"
        
        if not _scan_progress['active']:
            yield f"data: {json.dumps({'type': 'error', 'message': 'No hay escaneo activo'})}\n\n"
            return
        
        q = _scan_progress['queue']
        last_heartbeat = time.time()
        
        while True:
            try:
                # Enviar heartbeat cada 5 segundos para mantener conexión viva
                if time.time() - last_heartbeat > 5:
                    yield f"data: {json.dumps({'type': 'heartbeat'})}\n\n"
                    last_heartbeat = time.time()
                
                # Intentar obtener mensaje de la cola (timeout 1 segundo)
                try:
                    message = q.get(timeout=1)
                except queue.Empty:
                    continue
                
                yield f"data: {json.dumps(message)}\n\n"
                
                # Si es mensaje de finalización, terminar
                if message.get('type') in ['complete', 'error']:
                    break
                    
            except GeneratorExit:
                break
    
    return Response(generate(), mimetype='text/event-stream')


@bp.route('/api/scan-folder-async', methods=['POST'])
def scan_folder_async():
    """Inicia un escaneo asíncrono con progreso en tiempo real"""
    data = request.json
    folder_path = data.get('folder_path')
    scan_subdirs = data.get('scan_subdirs', True)
    file_types = data.get('file_types', ['images', 'videos', 'audio'])
    
    if not folder_path:
        return jsonify({'error': 'Se requiere folder_path'}), 400
    
    path_obj = Path(folder_path)
    if not path_obj.exists():
        return jsonify({'error': 'La ruta no existe'}), 404
    
    if not path_obj.is_dir():
        return jsonify({'error': 'La ruta no es un directorio'}), 400
    
    # Verificar si ya hay un escaneo activo
    if _scan_progress['active']:
        return jsonify({'error': 'Ya hay un escaneo en progreso'}), 409
    
    # Crear nueva cola para este escaneo
    _scan_progress['queue'] = queue.Queue()
    _scan_progress['active'] = True
    _scan_progress['results'] = None
    
    # Función para ejecutar el escaneo en thread separado
    def run_scan():
        # IMPORTANTE: Usar contexto de aplicación Flask para acceso a DB
        with current_app.app_context():
            try:
                # Enviar mensaje de inicio
                _scan_progress['queue'].put({
                    'type': 'start',
                    'folder_path': str(path_obj),
                    'scan_subdirs': scan_subdirs
                })
                
                # Obtener extensiones de la base de datos
                image_extensions = set()
                video_extensions = set()
                audio_extensions = set()
                
                if 'images' in file_types:
                    image_types = FileType.query.filter_by(type='image').all()
                    image_extensions = {ft.extension for ft in image_types}
                
                if 'videos' in file_types:
                    video_types = FileType.query.filter_by(type='video').all()
                    video_extensions = {ft.extension for ft in video_types}
                
                if 'audio' in file_types:
                    audio_types = FileType.query.filter_by(type='audio').all()
                    audio_extensions = {ft.extension for ft in audio_types}
                
                # Callback para actualizar progreso
                start_time = time.time()
                def progress_callback(totals):
                    elapsed = time.time() - start_time
                    _scan_progress['queue'].put({
                        'type': 'progress',
                        'totals': totals,
                        'elapsed_seconds': int(elapsed)
                    })
                
                # Ejecutar escaneo con callback
                scan_results = scan_for_media_recursive(
                    folder_path=str(path_obj),
                    image_extensions=image_extensions,
                    video_extensions=video_extensions,
                    audio_extensions=audio_extensions,
                    scan_subdirs=scan_subdirs,
                    progress_callback=progress_callback
                )
                
                # Calcular totales
                totals = scan_results.get('totals', {})
                total_files = sum(totals.values())
                
                # Guardar resultados
                _scan_progress['results'] = {
                    'status': 'ok',
                    'folder_path': str(path_obj),
                    'totals': totals,
                    'by_extension': scan_results.get('by_extension', {}),
                    'total_files': total_files,
                    'total_size': scan_results.get('total_size', 0),
                    'directories': scan_results.get('directories', [])
                }
                
                # Enviar mensaje de finalización
                _scan_progress['queue'].put({
                    'type': 'complete',
                    'results': _scan_progress['results']
                })
                
            except Exception as e:
                current_app.logger.error(f"Error scanning folder: {str(e)}")
                import traceback
                current_app.logger.error(traceback.format_exc())
                _scan_progress['queue'].put({
                    'type': 'error',
                    'error': str(e)
                })
            finally:
                _scan_progress['active'] = False
    
    # Iniciar thread de escaneo
    scan_thread = threading.Thread(target=run_scan)
    scan_thread.daemon = True
    scan_thread.start()
    
    return jsonify({
        'status': 'started',
        'message': 'Escaneo iniciado. Conecta a /api/scan-progress para recibir actualizaciones'
    }), 202


@bp.route('/api/scan-results', methods=['GET'])
def get_scan_results():
    """Obtiene los resultados del último escaneo completado"""
    if _scan_progress['results']:
        return jsonify(_scan_progress['results'])
    else:
        return jsonify({'error': 'No hay resultados disponibles'}), 404


@bp.route('/api/save-scan-summary', methods=['POST'])
def save_scan_summary():
    """API endpoint para guardar el resumen de un escaneo en la base de datos"""
    data = request.json
    
    folder_path = data.get('folder_path')
    totals = data.get('totals', {})
    by_extension = data.get('by_extension', {})
    total_files = data.get('total_files', 0)
    total_size = data.get('total_size', 0)
    
    if not folder_path:
        return jsonify({'error': 'Se requiere folder_path'}), 400
    
    try:
        # Crear lista de tipos de archivos encontrados
        file_types_found = []
        for ext, count in by_extension.items():
            if count > 0:
                file_types_found.append({
                    'extension': ext,
                    'count': count
                })
        
        # Crear el resumen
        summary = PhotoScanSummary(
            path=folder_path,
            directory=folder_path,
            directories_count=1,  # Por ahora, podemos mejorar esto después
            num_images=totals.get('image', 0),
            num_videos=totals.get('video', 0),
            num_audio=totals.get('audio', 0),
            num_other=totals.get('other', 0),
            total_files=total_files,
            total_size=total_size,
            processed_files=total_files,
            failed_files=0,
            status='completed',
            scan_date=datetime.utcnow(),
            created_at=datetime.utcnow()
        )
        
        # Asignar tipos de archivos encontrados
        summary.file_types_list = file_types_found
        
        db.session.add(summary)
        db.session.commit()
        
        current_app.logger.info(f'Resumen de escaneo guardado para: {folder_path}')
        
        return jsonify({
            'status': 'ok',
            'summary_id': summary.id,
            'message': 'Resumen guardado correctamente'
        }), 201
    
    except Exception as e:
        current_app.logger.error(f"Error saving scan summary: {str(e)}")
        db.session.rollback()
        return jsonify({'error': str(e)}), 500
