"""JSON endpoints for browsing the persisted multimedia explorer."""

from datetime import datetime

from flask import Blueprint, current_app, jsonify, request, send_file, stream_with_context, url_for
from itsdangerous import BadData, URLSafeSerializer

from app import db
from app.services import multimedia_explorer as explorer


bp = Blueprint('multimedia_explorer', __name__, url_prefix='/api/explorer')
ORDERS = ('name', 'extension', 'type', 'size', 'modified', 'sha', 'metadata', 'visual')


@bp.before_request
def snapshot():
    if (request.endpoint or '').endswith('.folder_summary') and request.args.get('inventory') in ('1', 'images'):
        return
    # sqlite3's legacy transaction mode does not start a transaction for SELECT.
    # Explicit BEGIN keeps validation and queries in the same read snapshot.
    connection = db.session.connection()
    if not connection.connection.driver_connection.in_transaction:
        connection.exec_driver_sql('BEGIN')


@bp.after_request
def prevent_caching(response):
    response.headers['Cache-Control'] = 'private, no-store'
    return response


@bp.errorhandler(explorer.ExplorerNotFound)
def missing(_error):
    return jsonify(error='not_found'), 404


@bp.errorhandler(explorer.ExplorerGenerationChanged)
def generation_changed(_error):
    return jsonify(error='generation_changed'), 409


@bp.errorhandler(ValueError)
def invalid(_error):
    return jsonify(error='invalid_parameters'), 400


def _integer(name, default=None, maximum=explorer.MAX_ID):
    value = request.args.get(name)
    if value is None:
        return default
    if not value.isascii() or not value.isdecimal() or len(value) > 19:
        raise ValueError(name)
    parsed = int(value)
    if not 1 <= parsed <= maximum:
        raise ValueError(name)
    return parsed


def _choice(name, values, default=None):
    value = request.args.get(name, default)
    if value is not None and value not in values:
        raise ValueError(name)
    return value


def _json_values(value):
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, dict):
        return {key: _json_values(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_json_values(item) for item in value]
    return value


def _cursor_serializer():
    return URLSafeSerializer(current_app.secret_key, salt='multimedia-explorer-v1')


def _marker(context, generations):
    token = request.args.get('cursor')
    if token is None:
        return None
    try:
        payload = _cursor_serializer().loads(token)
    except BadData as exc:
        raise ValueError('cursor') from exc
    if not isinstance(payload, dict) or payload.get('context') != context:
        raise ValueError('cursor')
    if payload.get('generations') != generations:
        raise explorer.ExplorerGenerationChanged()
    marker = payload.get('marker')
    if (not isinstance(marker, list) or len(marker) != 2
            or type(marker[0]) not in (str, int, type(None))
            or type(marker[1]) is not int or not 1 <= marker[1] <= explorer.MAX_ID):
        raise ValueError('cursor')
    return marker


def _page(items, context, generations, marker):
    cursor = None if marker is None else _cursor_serializer().dumps({
        'context': context, 'generations': generations, 'marker': marker,
    })
    return jsonify(items=_json_values(items), next_cursor=cursor)


def _scope_args():
    return _integer('root_id'), _integer('generation')


@bp.get('/scan-inventory')
def scan_inventory():
    from app.models.database import PhotoScan, PhotoScanSummary

    summary_id = _integer('summary_id')
    if summary_id is None:
        query = db.session.query(PhotoScanSummary.id, PhotoScanSummary.path)
        only_id = _integer('only_id')
        if only_id is not None:
            query = query.filter(PhotoScanSummary.id == only_id)
        paths = query.all()
    else:
        paths = db.session.query(PhotoScan.id, PhotoScan.path).filter_by(photos_scan_summary=summary_id).all()
    return jsonify(explorer.scan_inventory(dict(paths), descendants=summary_id is None))


@bp.get('/roots')
def roots():
    return jsonify(items=_json_values(explorer.roots()))


@bp.get('/folders/<int:folder_id>/children')
def children(folder_id):
    context = {'endpoint': 'children', 'folder_id': folder_id}
    generations = explorer.snapshot_key()
    marker = _marker(context, generations)
    folder, _ = explorer.folder_scope(folder_id, *_scope_args())
    items, next_marker = explorer.children(
        folder, _integer('limit', 50, 100), marker,
    )
    return _page(items, context, generations, next_marker)


@bp.get('/folders/resolve')
def resolve_folder():
    root_id, generation = _scope_args()
    relative = request.args.get('relative_path', '').replace('\\', '/').strip('/')
    return jsonify(_json_values(explorer.find_active_folder(root_id, generation, relative)))


@bp.get('/folders/<int:folder_id>/changes')
def folder_changes(folder_id):
    folder, state = explorer.folder_scope(folder_id, *_scope_args())
    descendants = _choice('descendants', ('0', '1'), '1') == '1'

    @stream_with_context
    def updates():
        try:
            for data in explorer.inventory_changes(folder, state, descendants):
                yield current_app.json.dumps(data) + '\n'
        except OSError:
            yield current_app.json.dumps(dict(error='Búsqueda incompleta. Comprueba la conexión y los permisos de las carpetas.')) + '\n'
        except explorer.ExplorerGenerationChanged:
            yield current_app.json.dumps(dict(error='El inventario ha cambiado. Repite la búsqueda.')) + '\n'

    return current_app.response_class(updates(), mimetype='application/x-ndjson')


@bp.get('/folders/<int:folder_id>/summary')
def folder_summary(folder_id):
    folder, state = explorer.folder_scope(folder_id, *_scope_args())
    descendants = _choice('descendants', ('0', '1'), '1') == '1'
    if request.args.get('inventory') == 'images':
        return jsonify(images=explorer.inventory_image_count(folder, state, descendants=descendants))
    if request.args.get('inventory') == '1' and request.args.get('stream') == '1':
        @stream_with_context
        def updates():
            for data in explorer.inventory_updates(folder, state, descendants=descendants):
                yield current_app.json.dumps(_json_values(data)) + '\n'

        return current_app.response_class(updates(), mimetype='application/x-ndjson')
    if request.args.get('inventory') == '1':
        return jsonify(_json_values(explorer.inventory_coverage(folder, state, descendants=descendants)))
    return jsonify(_json_values(explorer.folder_summary(folder, state)))


@bp.get('/folders/<int:folder_id>/jobs')
def folder_jobs(folder_id):
    from app.services.multimedia_dashboard import list_scoped_inventory_jobs

    folder, state = explorer.folder_scope(folder_id, *_scope_args())
    return jsonify({'jobs': list_scoped_inventory_jobs(folder, state['generation'])})


@bp.get('/files')
def files():
    root_id, generation = _scope_args()
    folder_id = _integer('folder_id')
    descendants = _choice('descendants', ('0', '1'), '0') == '1'
    if folder_id is None and (root_id is not None or generation is not None or descendants):
        raise ValueError('folder_id')
    order = _choice('sort', ORDERS, 'name')
    direction = _choice('direction', ('asc', 'desc'), 'asc')
    query = request.args.get('q', '').strip()
    if len(query) > 255 or '\x00' in query:
        raise ValueError('q')
    filters = {'q': query}
    for key, choices in (
        ('type', explorer.MEDIA_TYPES), ('sha', explorer.ANALYSIS_STATES),
        ('metadata', explorer.ANALYSIS_STATES), ('visual', explorer.ANALYSIS_STATES),
    ):
        value = _choice(key, choices)
        if value is not None:
            filters[key] = value
    context = {
        'endpoint': 'files', 'folder_id': folder_id, 'descendants': descendants,
        'sort': order, 'direction': direction, 'filters': filters,
    }
    generations = explorer.snapshot_key()
    marker = _marker(context, generations)
    folder = None
    if folder_id is not None:
        folder, state = explorer.folder_scope(folder_id, root_id, generation)
        descendants = descendants and state['include_subfolders']
    items, next_marker = explorer.files(
        folder, descendants, filters, order, direction == 'desc',
        _integer('limit', 50, 100), marker,
    )
    return _page(items, context, generations, next_marker)


@bp.get('/files/<int:file_id>/thumbnail')
@bp.get('/files/<int:file_id>/original')
def image_content(file_id):
    from app.services.duplicate_review import media_thumbnail

    root_id, generation = _scope_args()
    if root_id is None or generation is None:
        raise ValueError('scope')
    try:
        source, digest = explorer.image_source(file_id, root_id, generation)
        if request.path.endswith('/thumbnail'):
            image = media_thumbnail(current_app.config, source, digest, file_id)
            return send_file(image, mimetype='image/jpeg')
        mime = {
            '.jpg': 'image/jpeg', '.jpeg': 'image/jpeg', '.jfif': 'image/jpeg',
            '.png': 'image/png', '.gif': 'image/gif', '.webp': 'image/webp',
            '.bmp': 'image/bmp', '.avif': 'image/avif',
        }.get(source.suffix.lower())
        response = send_file(source, mimetype=mime) if mime else send_file(
            explorer.render_original(source), mimetype='image/png',
        )
        response.headers['X-Content-Type-Options'] = 'nosniff'
        return response
    except explorer.ExplorerGenerationChanged:
        raise
    except (OSError, ValueError):
        return jsonify(error='image_unavailable'), 404


@bp.get('/files/<int:file_id>')
def file_detail(file_id):
    root_id, generation = _scope_args()
    folder_id = _integer('folder_id')
    descendants = _choice('descendants', ('0', '1'), '0') == '1'
    if descendants and folder_id is None:
        raise ValueError('folder_id')
    result = explorer.file_detail(file_id, root_id, generation, folder_id, descendants)
    result['duplicates']['detail_url'] = (
        url_for('photos.get_duplicate_review_group_files', digest=result['sha']['digest'])
        if result['duplicates']['has_duplicates'] else None
    )
    return jsonify(_json_values(result))
