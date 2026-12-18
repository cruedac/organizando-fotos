from flask import Blueprint, render_template, request, redirect, url_for, flash, jsonify, send_file, current_app, abort
from sqlalchemy import MetaData, Table, func, select, text
from sqlalchemy.exc import SQLAlchemyError
from app.routes.table_pagination import PAGE_SIZE, record_page
from app.models.database import (
    db,
    FileType,
    TipoSoporte,
    DynamicTable,
    init_existing_tables,
    ensure_photos_scan_table,
    ensure_photos_scan_summary_table,
)
from app.services.media_metadata import format_size
from app.services.file_type_cache import clear_extensions_cache
from app.services.support_type_cache import clear_support_types_cache
from app.models.movie import Movie
from app.models.multimedia import (
    METADATA_TABLES,
    MultimediaIndexJob,
    MultimediaMetadataJob,
    MultimediaOperationLock,
    MultimediaVisualJob,
)
from sqlalchemy import inspect
from pathlib import Path
import shutil
import datetime
import os
import tempfile
import sqlite3
from urllib.parse import quote
from markupsafe import Markup, escape
import csv
import io
import json
import traceback

bp = Blueprint('maintenance', __name__, url_prefix='/maintenance')

_MULTIMEDIA_INVENTORY_TABLES = (
    'multimedia_metadata_checkpoint',
    'multimedia_metadata',
    'multimedia_metadata_job',
    'multimedia_duplicate_review',
    'multimedia_file',
    'multimedia_visual_job',
    'multimedia_index_job',
    'multimedia_operation_lock',
)


def _get_database_info():
    """Construye un resumen del estado actual de la base de datos SQLite."""
    engine = db.engine
    inspector = inspect(engine)
    db_uri = engine.url.database
    db_path = Path(db_uri)
    db_name = db_path.name
    size_bytes = db_path.stat().st_size if db_path.exists() else 0
    dynamic_tables = {table.name: table.description for table in DynamicTable.query.all()}

    tables = inspector.get_table_names()
    table_info = []
    with engine.connect() as conn:
        for table_name in tables:
            result = conn.execute(text(f'SELECT COUNT(*) FROM "{table_name}"'))
            count = result.scalar() or 0
            actions = _resolve_table_actions(table_name)
            table_info.append({
                'name': table_name,
                'description': dynamic_tables.get(table_name),
                'count': count,
                'actions': actions
            })

    return {
        'db_name': db_name,
        'db_path': str(db_path),
    'db_size': size_bytes,
        'db_size_human': format_size(size_bytes),
        'table_count': len(tables),
        'tables': table_info,
        'backup_suggestion': str(db_path.with_suffix('.bk'))
    }


def _resolve_table_actions(table_name: str) -> dict:
    if table_name.casefold() in METADATA_TABLES:
        return {
            'has_action': True, 'label': 'Consultar',
            'url': url_for('maintenance.view_table', table_name=table_name),
            'can_drop': False, 'is_system': True,
        }
    operational = {
        'movies': 'videos.manage',
        'tipo_soporte': 'maintenance.support_types',
        'file_types': 'maintenance.file_types'
    }

    if table_name in operational:
        return {
            'has_action': True,
            'label': 'Operar',
            'url': url_for(operational[table_name]),
            'can_drop': True,
            'is_system': False
        }

    dynamic = DynamicTable.query.filter_by(name=table_name).first()
    if dynamic:
        return {
            'has_action': True,
            'label': 'Operar',
            'url': url_for('tables.manage_records', table_id=dynamic.id),
            'can_drop': True,
            'is_system': False
        }

    system_tables = {
        'sqlite_sequence',
        'dynamic_table',
        'table_field',
        'multimedia_file',
        'multimedia_duplicate_review',
        'multimedia_index_job',
        'multimedia_visual_job',
        'multimedia_operation_lock',
    }
    return {
        'has_action': True,
        'label': 'Operar',
        'url': url_for('maintenance.operate_table', table_name=table_name),
        'can_drop': False if table_name in system_tables else True,
        'is_system': table_name in system_tables,
    }


_READ_ONLY_TABLES = {
    'sqlite_sequence',
    'dynamic_table',
    'table_field',
    'multimedia_file',
    'multimedia_duplicate_review',
    'multimedia_index_job',
    'multimedia_visual_job',
    'multimedia_operation_lock',
}


def _get_maintenance_table(table_name: str):
    inspector = inspect(db.engine)
    if table_name not in inspector.get_table_names():
        return None
    return Table(table_name, MetaData(), autoload_with=db.engine)


def _table_mutation_allowed(table_name: str, table) -> bool:
    return (
        table_name.casefold() not in (_READ_ONLY_TABLES | METADATA_TABLES)
        and not table_name.startswith('sqlite_')
        and len(table.primary_key.columns) == 1
    )


def _record_form_fields(table, record=None):
    fields = []
    for column in table.columns:
        if column.primary_key or column.autoincrement is True:
            continue
        try:
            python_type = column.type.python_type
        except (AttributeError, NotImplementedError):
            python_type = str
        if python_type is bytes:
            continue
        value = record[column.name] if record is not None else None
        if isinstance(value, (datetime.date, datetime.datetime)):
            value = value.isoformat()
        fields.append({
            'name': column.name,
            'type': python_type.__name__,
            'value': '' if value is None else str(value),
            'required': not column.nullable and column.default is None
                        and column.server_default is None,
        })
    return fields


def _parse_maintenance_value(field, raw_value):
    if raw_value == '':
        if field['required']:
            raise ValueError('El campo "{}" es obligatorio.'.format(field['name']))
        return None
    value_type = field['type']
    try:
        if value_type == 'int':
            return int(raw_value)
        if value_type == 'float':
            return float(raw_value)
        if value_type == 'bool':
            return raw_value.lower() in ('1', 'true', 'yes', 'on')
        if value_type == 'date':
            return datetime.date.fromisoformat(raw_value)
        if value_type == 'datetime':
            return datetime.datetime.fromisoformat(raw_value)
    except (TypeError, ValueError) as exc:
        raise ValueError('El campo "{}" no tiene un valor válido.'.format(
            field['name']
        )) from exc
    return raw_value


def _serialize_sql_value(value) -> str:
    """Convierte un valor de Python a su representación SQL segura."""
    if value is None:
        return 'NULL'
    if isinstance(value, bool):
        return '1' if value else '0'
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, (bytes, bytearray)):
        return "X'" + value.hex() + "'"
    return "'" + str(value).replace("'", "''") + "'"


def _export_table_sql(table_name: str):
    """Genera un fichero SQL plano con la definicion y datos de la tabla."""
    engine = db.engine
    inspector = inspect(engine)
    if table_name not in inspector.get_table_names():
        raise ValueError(f'La tabla "{table_name}" no existe.')

    timestamp = datetime.datetime.now().strftime('%Y%m%d_%H%M%S')
    with engine.connect() as conn:
        create_stmt = conn.execute(
            text("SELECT sql FROM sqlite_master WHERE type='table' AND name=:name"),
            {'name': table_name}
        ).scalar() or f'-- No se encontro la definicion de la tabla {table_name}'
        columns = [col['name'] for col in inspector.get_columns(table_name)]
        rows = conn.execute(text(f'SELECT * FROM "{table_name}"')).fetchall()

    lines = [
        f'-- Exportacion generada el {datetime.datetime.now().isoformat(timespec="seconds")}',
        f'-- Tabla: "{table_name}"',
        ''
    ]

    normalized_stmt = create_stmt if create_stmt.strip().endswith(';') else create_stmt + ';'
    lines.append(normalized_stmt)
    lines.append('')

    if rows:
        quoted_columns = ', '.join(f'"{col}"' for col in columns)
        insert_prefix = f'INSERT INTO "{table_name}" ({quoted_columns}) VALUES '
        for row in rows:
            mapping = row._mapping if hasattr(row, '_mapping') else dict(zip(columns, row))
            serialized = [_serialize_sql_value(mapping[column]) for column in columns]
            lines.append(f'{insert_prefix}({", ".join(serialized)});')
    else:
        lines.append('-- La tabla no contiene registros.')

    buffer = io.BytesIO('\n'.join(lines).encode('utf-8'))
    buffer.seek(0)
    filename = f'{table_name}_{timestamp}.txt'
    return buffer, 'text/plain', filename


def _export_table_csv(table_name: str):
    """Genera un CSV UTF-8 con los datos de la tabla."""
    engine = db.engine
    inspector = inspect(engine)
    if table_name not in inspector.get_table_names():
        raise ValueError(f'La tabla "{table_name}" no existe.')

    timestamp = datetime.datetime.now().strftime('%Y%m%d_%H%M%S')
    with engine.connect() as conn:
        columns = [col['name'] for col in inspector.get_columns(table_name)]
        rows = conn.execute(text(f'SELECT * FROM "{table_name}"')).fetchall()

    string_buffer = io.StringIO()
    writer = csv.writer(string_buffer)
    writer.writerow(columns)
    for row in rows:
        mapping = row._mapping if hasattr(row, '_mapping') else dict(zip(columns, row))
        writer.writerow([mapping[column] if mapping[column] is not None else '' for column in columns])

    buffer = io.BytesIO(string_buffer.getvalue().encode('utf-8'))
    buffer.seek(0)
    filename = f'{table_name}_{timestamp}.csv'
    return buffer, 'text/csv', filename


def _protect_metadata_sql(action, name, detail, database, trigger):
    table_actions = {
        sqlite3.SQLITE_INSERT, sqlite3.SQLITE_UPDATE, sqlite3.SQLITE_DELETE,
        sqlite3.SQLITE_DROP_TABLE, sqlite3.SQLITE_DROP_TEMP_TABLE,
    }
    related_actions = {
        sqlite3.SQLITE_ALTER_TABLE, sqlite3.SQLITE_CREATE_INDEX, sqlite3.SQLITE_DROP_INDEX,
        sqlite3.SQLITE_CREATE_TRIGGER, sqlite3.SQLITE_DROP_TRIGGER,
    }
    if (
        action in table_actions and (name or '').casefold() in METADATA_TABLES
        or action in related_actions and (detail or '').casefold() in METADATA_TABLES
        or action == sqlite3.SQLITE_PRAGMA and (name or '').casefold() == 'writable_schema'
    ):
        return sqlite3.SQLITE_DENY
    return sqlite3.SQLITE_OK


def _import_table_sql(table_name: str, sql_content: str, replace_existing: bool = False):
    """Importa datos SQL a una tabla específica."""
    if table_name.casefold() in METADATA_TABLES:
        return {'success': False, 'message': 'La tabla de metadatos está protegida.'}
    try:
        # Verificar que la tabla existe
        inspector = inspect(db.engine)
        if table_name not in inspector.get_table_names():
            return {'success': False, 'message': f'La tabla "{table_name}" no existe.'}

        # Si se solicita reemplazar, limpiar la tabla
        if replace_existing:
            with db.engine.connect() as conn:
                with conn.begin():
                    conn.execute(text(f'DELETE FROM "{table_name}"'))

        # Ejecutar las sentencias SQL
        statements = [s.strip() for s in sql_content.split(';') if s.strip() and not s.strip().startswith('--')]

        executed = 0
        with db.engine.connect() as conn:
            with conn.begin():
                driver = conn.connection.driver_connection
                driver.set_authorizer(_protect_metadata_sql)
                try:
                    for statement in statements:
                        if statement:
                            try:
                                conn.execute(text(statement))
                                executed += 1
                            except SQLAlchemyError:
                                current_app.logger.warning('No se pudo ejecutar una sentencia de importación.')
                finally:
                    driver.set_authorizer(None)

        return {'success': True, 'message': f'{executed} sentencias SQL ejecutadas correctamente.'}

    except Exception as exc:
        return {'success': False, 'message': f'Error durante la importación: {exc}'}


def _import_table_csv(table_name: str, csv_content: str, replace_existing: bool = False):
    """Importa datos CSV a una tabla específica."""
    if table_name.casefold() in METADATA_TABLES:
        return {'success': False, 'message': 'La tabla de metadatos está protegida.'}
    try:
        # Verificar que la tabla existe
        inspector = inspect(db.engine)
        if table_name not in inspector.get_table_names():
            return {'success': False, 'message': f'La tabla "{table_name}" no existe.'}

        # Obtener información de columnas
        columns_info = inspector.get_columns(table_name)
        table_columns = [col['name'] for col in columns_info]
        current_app.logger.info(f'Columnas de la tabla {table_name}: {table_columns}')

        # Parsear CSV
        csv_reader = csv.reader(io.StringIO(csv_content))
        header = next(csv_reader, None)

        if not header:
            return {'success': False, 'message': 'El archivo CSV no contiene encabezados.'}

        current_app.logger.info(f'Header CSV: {header}')

        # Verificar que las columnas del CSV existen en la tabla
        missing_columns = set(header) - set(table_columns)
        if missing_columns:
            return {'success': False, 'message': f'Columnas no encontradas en la tabla: {", ".join(missing_columns)}'}

        # Si se solicita reemplazar, limpiar la tabla
        if replace_existing:
            with db.engine.connect() as conn:
                with conn.begin():
                    conn.execute(text(f'DELETE FROM "{table_name}"'))
                    current_app.logger.info(f'Datos existentes eliminados de {table_name}')

        # Insertar datos
        inserted = 0
        errors = 0
        with db.engine.connect() as conn:
            with conn.begin():
                for row_num, row in enumerate(csv_reader, start=2):  # start=2 porque la fila 1 es el header
                    if len(row) != len(header):
                        current_app.logger.warning(f'Fila {row_num}: número incorrecto de columnas. Esperado: {len(header)}, Actual: {len(row)}')
                        continue

                    # Crear diccionario de valores
                    values = {}
                    for i, col_name in enumerate(header):
                        if i < len(row):
                            values[col_name] = row[i] if row[i] else None

                    # Construir INSERT con named parameters
                    columns_str = ', '.join(f'"{col}"' for col in values.keys())
                    placeholders = ', '.join(f':{col}' for col in values.keys())
                    insert_sql = f'INSERT INTO "{table_name}" ({columns_str}) VALUES ({placeholders})'

                    try:
                        conn.execute(text(insert_sql), values)
                        inserted += 1
                    except Exception as row_exc:
                        errors += 1
                        current_app.logger.warning(f'Error insertando fila {row_num}: {row_exc}. Valores: {values}')
                        continue

        current_app.logger.info(f'Importación CSV completada: {inserted} filas insertadas, {errors} errores')
        return {'success': True, 'message': f'{inserted} filas importadas correctamente. {errors} errores omitidos.'}

    except Exception as exc:
        current_app.logger.error(f'Error general en importación CSV: {exc}', exc_info=True)
        return {'success': False, 'message': f'Error durante la importación: {exc}'}


@bp.route('/')
def index():
    """Página principal de mantenimiento"""
    info = _get_database_info()
    return render_template('maintenance/index.html', **info)

@bp.route('/file-types')
def file_types():
    """Lista de tipos de archivo"""
    extensions = FileType.query.order_by(FileType.type, FileType.extension).all()
    return render_template('maintenance/file_types.html', extensions=extensions)

@bp.route('/file-types/add', methods=['GET', 'POST'])
def add_file_type():
    """Añadir nuevo tipo de archivo"""
    if request.method == 'POST':
        extension = request.form.get('extension', '').lower()
        if not extension.startswith('.'):
            extension = '.' + extension
        file_type = request.form.get('type')
        
        if FileType.query.filter_by(extension=extension).first():
            flash('Esta extensión ya existe.', 'error')
        else:
            new_type = FileType(extension=extension, type=file_type)
            db.session.add(new_type)
            db.session.commit()
            clear_extensions_cache()  # Limpiar cache después de añadir
            flash('Extensión añadida correctamente.', 'success')
            return redirect(url_for('maintenance.file_types'))
    
    return render_template('maintenance/file_type_form.html')

@bp.route('/file-types/<int:id>/edit', methods=['GET', 'POST'])
def edit_file_type(id):
    """Editar tipo de archivo existente"""
    file_type = FileType.query.get_or_404(id)
    
    if request.method == 'POST':
        file_type.type = request.form.get('type')
        db.session.commit()
        clear_extensions_cache()  # Limpiar cache después de editar
        flash('Tipo de archivo actualizado correctamente.', 'success')
        return redirect(url_for('maintenance.file_types'))
    
    return render_template('maintenance/file_type_form.html', file_type=file_type)

@bp.route('/file-types/<int:id>/delete', methods=['POST'])
def delete_file_type(id):
    """Eliminar tipo de archivo"""
    file_type = FileType.query.get_or_404(id)
    db.session.delete(file_type)
    db.session.commit()
    clear_extensions_cache()  # Limpiar cache después de eliminar
    flash('Tipo de archivo eliminado correctamente.', 'success')
    return redirect(url_for('maintenance.file_types'))


@bp.route('/support-types')
def support_types():
    """Listado de tipos de soporte disponibles."""
    supports = TipoSoporte.query.order_by(TipoSoporte.tipo).all()
    return render_template('maintenance/support_types.html', supports=supports)


@bp.route('/support-types/add', methods=['GET', 'POST'])
def add_support_type():
    """Crear un nuevo tipo de soporte."""
    form_data = {}
    if request.method == 'POST':
        tipo = (request.form.get('tipo') or '').strip()
        form_data['tipo'] = tipo

        if not tipo:
            flash('El nombre del tipo de soporte es obligatorio.', 'error')
        else:
            existing = TipoSoporte.query.filter(func.lower(TipoSoporte.tipo) == tipo.lower()).first()
            if existing:
                flash('Ya existe un tipo de soporte con ese nombre.', 'error')
            else:
                support = TipoSoporte(tipo=tipo)
                db.session.add(support)
                db.session.commit()
                clear_support_types_cache()  # Limpiar cache después de añadir
                flash('Tipo de soporte añadido correctamente.', 'success')
                return redirect(url_for('maintenance.support_types'))

    return render_template('maintenance/support_type_form.html', form_data=form_data or None)


@bp.route('/support-types/<int:support_id>/edit', methods=['GET', 'POST'])
def edit_support_type(support_id):
    """Actualizar un tipo de soporte existente."""
    support = TipoSoporte.query.get_or_404(support_id)
    form_data = {}

    if request.method == 'POST':
        tipo = (request.form.get('tipo') or '').strip()
        form_data['tipo'] = tipo

        if not tipo:
            flash('El nombre del tipo de soporte es obligatorio.', 'error')
        else:
            existing = TipoSoporte.query.filter(
                func.lower(TipoSoporte.tipo) == tipo.lower(),
                TipoSoporte.id != support.id
            ).first()
            if existing:
                flash('Ya existe otro tipo de soporte con ese nombre.', 'error')
            else:
                old_tipo = support.tipo
                if tipo != old_tipo:
                    count_matches = Movie.query.filter(Movie.mediatype == old_tipo).count()
                    if count_matches:
                        flash(f'Se actualizarán {count_matches} registros en la tabla movies al nuevo tipo de soporte "{tipo}".', 'info')
                        Movie.query.filter(Movie.mediatype == old_tipo).update({'mediatype': tipo}, synchronize_session=False)
                support.tipo = tipo
                db.session.commit()
                clear_support_types_cache()  # Limpiar cache después de editar
                flash('Tipo de soporte actualizado correctamente.', 'success')
                return redirect(url_for('maintenance.support_types'))

    return render_template('maintenance/support_type_form.html', support_type=support, form_data=form_data or None)


@bp.route('/support-types/<int:support_id>/delete', methods=['POST'])
def delete_support_type(support_id):
    """Eliminar un tipo de soporte."""
    support = TipoSoporte.query.get_or_404(support_id)
    db.session.delete(support)
    db.session.commit()
    clear_support_types_cache()  # Limpiar cache después de eliminar
    flash('Tipo de soporte eliminado correctamente.', 'success')
    return redirect(url_for('maintenance.support_types'))


@bp.route('/stats.json')
def stats_json():
    """Devuelve la información de la base de datos en formato JSON."""
    return jsonify(_get_database_info())


@bp.route('/table/<string:table_name>')
def view_table(table_name: str):
    """Muestra el contenido de una tabla sin capacidad de edición."""
    table = _get_maintenance_table(table_name)
    if table is None:
        flash(f'La tabla "{table_name}" no existe.', 'error')
        return redirect(url_for('maintenance.index'))

    page, offset = record_page()
    statement = select(table).order_by(*table.primary_key.columns)
    rows = db.session.execute(statement.limit(PAGE_SIZE + 1).offset(offset)).all()

    actions = _resolve_table_actions(table_name)
    return render_template(
        'maintenance/table_view.html', table_name=table_name,
        columns=table.columns.keys(), rows=rows[:PAGE_SIZE], can_drop=actions['can_drop'],
        page=page, has_next=len(rows) > PAGE_SIZE,
    )


@bp.route('/table/<string:table_name>/operate')
def operate_table(table_name: str):
    """List a table's records and expose safe CRUD actions when possible."""
    table = _get_maintenance_table(table_name)
    if table is None:
        abort(404)

    page, offset = record_page()
    statement = select(table).order_by(*(key.desc() for key in table.primary_key.columns))
    statement = statement.limit(PAGE_SIZE).offset(offset)
    rows = db.session.execute(statement).mappings().all()
    total = db.session.execute(
        select(func.count()).select_from(table)
    ).scalar() or 0
    can_mutate = _table_mutation_allowed(table_name, table)
    return render_template(
        'maintenance/table_records.html',
        table_name=table_name,
        columns=list(table.columns),
        primary_key_name=(
            list(table.primary_key.columns)[0].name
            if len(table.primary_key.columns) == 1
            else None
        ),
        rows=rows,
        page=page,
        has_next=page * PAGE_SIZE < total,
        total=total,
        can_mutate=can_mutate,
        can_reset_multimedia_inventory=table_name in _MULTIMEDIA_INVENTORY_TABLES,
        read_only_reason=(
            'Esta tabla está protegida porque contiene metadatos o estado interno.'
            if table_name in _READ_ONLY_TABLES
            else 'La tabla no tiene una clave primaria simple para identificar sus registros.'
            if not can_mutate
            else None
        ),
    )


@bp.route('/multimedia-inventory/reset', methods=['POST'])
def reset_multimedia_inventory():
    """Delete inventory and analysis data without dropping its tables."""
    if request.form.get('confirmation') != 'REINICIAR INVENTARIO':
        flash('Escribe REINICIAR INVENTARIO para confirmar el vaciado.', 'error')
        return redirect(url_for(
            'maintenance.operate_table',
            table_name='multimedia_file',
        ))

    try:
        from app.services.multimedia_indexer import recover_expired_index_jobs
        from app.services.visual_indexer import recover_expired_visual_jobs

        recover_expired_index_jobs()
        recover_expired_visual_jobs()

        active_inventory_job = MultimediaIndexJob.query.filter(
            MultimediaIndexJob.status.in_(('pending', 'running'))
        ).first()
        active_visual_job = MultimediaVisualJob.query.filter(
            MultimediaVisualJob.status.in_(('pending', 'running'))
        ).first()
        active_metadata_job = MultimediaMetadataJob.query.filter(
            MultimediaMetadataJob.status.in_(('pending', 'running', 'stopping'))
        ).first()
        active_operation = MultimediaOperationLock.query.first()
        if active_inventory_job or active_visual_job or active_metadata_job or active_operation:
            flash(
                'No se puede vaciar el inventario mientras haya trabajos activos. '
                'Espera a que finalicen o se interrumpan y vuelve a intentarlo.',
                'error',
            )
            return redirect(url_for(
                'maintenance.operate_table',
                table_name='multimedia_file',
            ))

        inspector = inspect(db.engine)
        existing_tables = set(inspector.get_table_names())
        deleted_counts = {}
        metadata = MetaData()
        with db.engine.begin() as connection:
            connection.exec_driver_sql('BEGIN IMMEDIATE')
            job_tables = ('multimedia_index_job', 'multimedia_visual_job',
                          'multimedia_metadata_job', 'multimedia_discovery_job')
            has_active_work = any(connection.exec_driver_sql(
                f"SELECT 1 FROM {table} WHERE status IN ('pending', 'running', 'stopping') LIMIT 1"
            ).first() for table in job_tables if table in existing_tables)
            has_lock = connection.exec_driver_sql('SELECT 1 FROM multimedia_operation_lock LIMIT 1').first()
            if has_active_work or has_lock:
                flash('No se puede vaciar: hay un trabajo multimedia activo o un bloqueo pendiente.', 'error')
                return redirect(url_for('maintenance.operate_table', table_name='multimedia_file'))
            if ('multimedia_duplicate_review' in existing_tables and connection.exec_driver_sql(
                'SELECT 1 FROM multimedia_duplicate_review LIMIT 1'
            ).first()):
                flash('Se conserva el inventario porque contiene decisiones de revisión de duplicados.', 'error')
                return redirect(url_for('maintenance.operate_table', table_name='multimedia_file'))
            for table_name in _MULTIMEDIA_INVENTORY_TABLES:
                if table_name not in existing_tables:
                    continue
                table = Table(
                    table_name,
                    metadata,
                    autoload_with=connection,
                )
                result = connection.execute(table.delete())
                deleted_counts[table_name] = max(result.rowcount or 0, 0)

        deleted_total = sum(deleted_counts.values())
        flash(
            'Inventario multimedia reiniciado: {} registros eliminados. '
            'Las tablas y los archivos originales se conservaron.'.format(
                deleted_total
            ),
            'success',
        )
    except SQLAlchemyError as exc:
        db.session.rollback()
        current_app.logger.exception('No se pudo reiniciar el inventario multimedia')
        flash('No se pudo reiniciar el inventario: {}'.format(exc), 'error')

    return redirect(url_for(
        'maintenance.operate_table',
        table_name='multimedia_file',
    ))


@bp.route('/table/<string:table_name>/records/new', methods=['GET', 'POST'])
def add_table_record(table_name: str):
    table = _get_maintenance_table(table_name)
    if table is None:
        abort(404)
    if not _table_mutation_allowed(table_name, table):
        flash('Esta tabla no permite mantenimiento directo de registros.', 'warning')
        return redirect(url_for('maintenance.operate_table', table_name=table_name))

    fields = _record_form_fields(table)
    errors = []
    values = {field['name']: '' for field in fields}
    if request.method == 'POST':
        values = {
            field['name']: request.form.get(
                field['name'],
                'false' if field['type'] == 'bool' else '',
            )
            for field in fields
        }
        try:
            payload = {
                field['name']: _parse_maintenance_value(
                    field,
                    values[field['name']],
                )
                for field in fields
                if values[field['name']] != ''
            }
        except ValueError as exc:
            errors.append(str(exc))
        if not errors:
            try:
                db.session.execute(table.insert().values(**payload))
                db.session.commit()
                flash('Registro creado correctamente.', 'success')
                return redirect(url_for(
                    'maintenance.operate_table',
                    table_name=table_name,
                ))
            except SQLAlchemyError as exc:
                db.session.rollback()
                current_app.logger.exception(
                    'No se pudo crear un registro de %s',
                    table_name,
                )
                errors.append('No se pudo crear el registro: {}'.format(exc))

    return render_template(
        'maintenance/table_record_form.html',
        table_name=table_name,
        fields=fields,
        values=values,
        errors=errors,
        mode='create',
    )


@bp.route(
    '/table/<string:table_name>/records/<string:record_id>/edit',
    methods=['GET', 'POST'],
)
def edit_table_record(table_name: str, record_id: str):
    table = _get_maintenance_table(table_name)
    if table is None:
        abort(404)
    if not _table_mutation_allowed(table_name, table):
        flash('Esta tabla no permite mantenimiento directo de registros.', 'warning')
        return redirect(url_for('maintenance.operate_table', table_name=table_name))

    primary_key = list(table.primary_key.columns)[0]
    try:
        key_value = _parse_maintenance_value({
            'name': primary_key.name,
            'type': primary_key.type.python_type.__name__,
            'required': True,
        }, record_id)
    except (AttributeError, NotImplementedError, ValueError):
        abort(404)

    key_condition = primary_key == key_value
    record = db.session.execute(
        select(table).where(key_condition)
    ).mappings().first()
    if record is None:
        abort(404)

    fields = _record_form_fields(table, record)
    values = {field['name']: field['value'] for field in fields}
    errors = []
    if request.method == 'POST':
        values = {
            field['name']: request.form.get(
                field['name'],
                'false' if field['type'] == 'bool' else '',
            )
            for field in fields
        }
        try:
            payload = {
                field['name']: _parse_maintenance_value(
                    field,
                    values[field['name']],
                )
                for field in fields
            }
        except ValueError as exc:
            errors.append(str(exc))
        if not errors:
            try:
                db.session.execute(
                    table.update().where(key_condition).values(**payload)
                )
                db.session.commit()
                flash('Registro actualizado correctamente.', 'success')
                return redirect(url_for(
                    'maintenance.operate_table',
                    table_name=table_name,
                ))
            except SQLAlchemyError as exc:
                db.session.rollback()
                current_app.logger.exception(
                    'No se pudo actualizar un registro de %s',
                    table_name,
                )
                errors.append('No se pudo actualizar el registro: {}'.format(exc))

    return render_template(
        'maintenance/table_record_form.html',
        table_name=table_name,
        fields=fields,
        values=values,
        errors=errors,
        mode='edit',
        record_id=record_id,
    )


@bp.route(
    '/table/<string:table_name>/records/<string:record_id>/delete',
    methods=['POST'],
)
def delete_table_record(table_name: str, record_id: str):
    table = _get_maintenance_table(table_name)
    if table is None:
        abort(404)
    if not _table_mutation_allowed(table_name, table):
        flash('Esta tabla no permite mantenimiento directo de registros.', 'warning')
        return redirect(url_for('maintenance.operate_table', table_name=table_name))

    primary_key = list(table.primary_key.columns)[0]
    try:
        key_value = _parse_maintenance_value({
            'name': primary_key.name,
            'type': primary_key.type.python_type.__name__,
            'required': True,
        }, record_id)
    except (AttributeError, NotImplementedError, ValueError):
        abort(404)
    try:
        result = db.session.execute(
            table.delete().where(primary_key == key_value)
        )
        if not result.rowcount:
            abort(404)
        db.session.commit()
        flash('Registro eliminado correctamente.', 'success')
    except SQLAlchemyError as exc:
        db.session.rollback()
        current_app.logger.exception(
            'No se pudo eliminar un registro de %s',
            table_name,
        )
        flash('No se pudo eliminar el registro: {}'.format(exc), 'error')
    return redirect(url_for('maintenance.operate_table', table_name=table_name))


@bp.route('/backup', methods=['POST'])
def backup_database():
    """Realiza una copia de la base de datos en la ruta indicada por el usuario."""
    target_path = request.form.get('target_path')
    if not target_path:
        flash('Debe especificar una ruta de destino para el backup.', 'error')
        return redirect(url_for('maintenance.index'))

    engine = db.engine
    db_uri = engine.url.database
    db_path = Path(db_uri)
    if not db_path.exists():
        flash('La base de datos origen no existe.', 'error')
        return redirect(url_for('maintenance.index'))

    target = Path(target_path)
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(db_path, target)
        info = _get_database_info()
        total_records = sum(table['count'] for table in info['tables'])
        summary = (
            f'Copia completada de "{escape(info["db_name"])}" ({escape(info["db_size_human"])}) '
            f'con {info["table_count"]} tablas y {total_records} registros.'
        )
        escaped_target = escape(str(target))
        flash(Markup(f'{summary} Archivo generado: <code>{escaped_target}</code>.'), 'success')
    except Exception as exc:
        flash(f'No se pudo crear el backup: {exc}', 'error')

    return redirect(url_for('maintenance.index'))


def _create_database_backup():
    """Crea un backup automático de la base de datos en la carpeta data/backup/"""
    engine = db.engine
    db_uri = engine.url.database
    db_path = Path(db_uri)
    
    if not db_path.exists():
        raise FileNotFoundError('La base de datos no existe')
    
    # Crear carpeta de backups si no existe
    backup_dir = Path('data/backup')
    backup_dir.mkdir(parents=True, exist_ok=True)
    
    # Generar nombre con timestamp
    timestamp = datetime.datetime.now().strftime('%Y%m%d_%H%M%S')
    backup_filename = f'{db_path.stem}_backup_{timestamp}{db_path.suffix}'
    backup_path = backup_dir / backup_filename
    
    # Copiar archivo
    shutil.copy2(db_path, backup_path)
    
    return str(backup_path)


@bp.route('/export', methods=['POST'])
def export_table():
    """Exporta una tabla a formato SQL plano (.txt) o CSV."""
    table_name = (request.form.get('table_name') or '').strip()
    export_format = (request.form.get('export_format') or '').strip().lower()

    if not table_name:
        flash('Debe seleccionar una tabla para exportar.', 'error')
        return redirect(url_for('maintenance.index'))

    if export_format not in {'sql', 'csv'}:
        flash('Formato de exportacion no valido.', 'error')
        return redirect(url_for('maintenance.index'))

    try:
        if export_format == 'sql':
            buffer, mimetype, filename = _export_table_sql(table_name)
        else:
            buffer, mimetype, filename = _export_table_csv(table_name)
    except ValueError as exc:
        flash(str(exc), 'error')
        return redirect(url_for('maintenance.index'))
    except Exception as exc:  # pylint: disable=broad-except
        flash(f'No se pudo exportar la tabla: {exc}', 'error')
        return redirect(url_for('maintenance.index'))

    return send_file(buffer, mimetype=mimetype, as_attachment=True, download_name=filename)


@bp.route('/import-table', methods=['POST'])
def import_table():
    """Importa datos a una tabla específica desde archivo SQL o CSV."""
    table_name = (request.form.get('table_name') or '').strip()
    replace_existing = request.form.get('replace_existing') == '1'

    if not table_name:
        flash('Debe seleccionar una tabla para importar.', 'error')
        return redirect(url_for('maintenance.index'))

    if 'import_file' not in request.files:
        flash('No se proporcionó ningún archivo para importar.', 'error')
        return redirect(url_for('maintenance.index'))

    file = request.files['import_file']

    if file.filename == '':
        flash('No se seleccionó ningún archivo para importar.', 'error')
        return redirect(url_for('maintenance.index'))

    file_ext = Path(file.filename).suffix.lower()

    if file_ext not in {'.sql', '.txt', '.csv'}:
        flash('Formato de archivo no soportado. Use .sql, .txt o .csv', 'error')
        return redirect(url_for('maintenance.index'))

    try:
        # Leer contenido del archivo
        content_bytes = file.read()

        if not content_bytes:
            flash('El archivo de importación está vacío.', 'error')
            return redirect(url_for('maintenance.index'))

        # Decodificar contenido
        try:
            content = content_bytes.decode('utf-8-sig')
        except UnicodeDecodeError:
            content = content_bytes.decode('latin-1')

        # Crear backup automático antes de importar
        backup_path = _create_database_backup()
        current_app.logger.info(f'Backup creado antes de importar tabla {table_name}: {backup_path}')

        # Importar según el formato
        if file_ext in {'.sql', '.txt'}:
            result = _import_table_sql(table_name, content, replace_existing)
        else:  # .csv
            result = _import_table_csv(table_name, content, replace_existing)

        if result['success']:
            flash(f'Datos importados correctamente a la tabla "{table_name}". {result["message"]}', 'success')
        else:
            flash(f'Error al importar datos: {result["message"]}', 'error')

    except Exception as exc:
        current_app.logger.error(f'Error al importar tabla {table_name}: {exc}', exc_info=True)
        flash(f'Error al importar la tabla: {exc}', 'error')

    return redirect(url_for('maintenance.index'))


@bp.route('/import-database', methods=['POST'])
def import_database():
    """
    Importa una base de datos desde un archivo SQL o JSON.
    
    Formatos soportados:
    - SQL: Archivo .sql con sentencias INSERT
    - JSON: Archivo .json con estructura de exportación
    """
    if 'file' not in request.files:
        return jsonify({'error': 'No se proporcionó ningún archivo'}), 400
    
    file = request.files['file']
    
    if file.filename == '':
        return jsonify({'error': 'No se seleccionó ningún archivo'}), 400
    
    file_ext = Path(file.filename).suffix.lower()

    truthy_values = {'true', '1', 'on', 'yes'}
    raw_create_backup = (request.form.get('create_backup') or 'true').strip().lower()
    raw_replace_existing = (request.form.get('replace_existing') or 'false').strip().lower()

    create_backup = raw_create_backup in truthy_values
    replace_existing = raw_replace_existing in truthy_values
    
    try:
        # Crear backup antes de importar si se solicita
        if create_backup:
            backup_path = _create_database_backup()
            current_app.logger.info(f'Backup creado antes de importar: {backup_path}')
        
        # Leer contenido del archivo
        content_bytes = file.read()

        if not content_bytes:
            return jsonify({'error': 'El archivo de importacion esta vacio'}), 400

        detected_format = 'sql'

        if content_bytes.startswith(b'SQLite format 3\x00'):
            result = _import_sqlite_database(content_bytes)
            detected_format = 'sqlite'
        else:
            try:
                decoded_content = content_bytes.decode('utf-8-sig')
            except UnicodeDecodeError:
                decoded_content = content_bytes.decode('latin-1')

            preferred_format = (file_ext.lstrip('.') if file_ext else '').lower()
            json_payload = None
            json_error_message = None

            try:
                parsed = json.loads(decoded_content)
                if isinstance(parsed, dict):
                    json_payload = parsed
                else:
                    json_error_message = 'La estructura JSON debe ser un objeto con tablas.'
            except json.JSONDecodeError as exc:  # type: ignore[attr-defined]
                json_error_message = str(exc)

            json_parse_success = json_payload is not None

            if preferred_format == 'json' and not json_parse_success and json_error_message:
                current_app.logger.warning('El archivo %s tiene extension JSON pero no se pudo procesar como JSON: %s', file.filename, json_error_message)

            if preferred_format == 'sql' and 'INSERT' in decoded_content.upper():
                chosen_format = 'sql'
            elif preferred_format == 'json' and json_parse_success:
                chosen_format = 'json'
            elif json_parse_success:
                chosen_format = 'json'
            else:
                chosen_format = 'sql'

            if chosen_format == 'json' and json_parse_success and json_payload is not None:
                result = _import_from_json(json_payload, replace_existing)
            else:
                if chosen_format == 'json' and not json_parse_success and json_error_message:
                    current_app.logger.warning('No se pudo interpretar el contenido como JSON (%s); se intentara como SQL.', json_error_message)
                result = _import_from_sql(decoded_content, replace_existing)
                chosen_format = 'sql'

            detected_format = chosen_format

        _refresh_post_import(current_app)
        
        return jsonify({
            'success': True,
            'message': 'Importación completada exitosamente',
            'details': {
                **result,
                'format_used': detected_format
            }
        }), 200
    except ValueError as e:
        current_app.logger.warning('Error de validacion al importar base de datos: %s', str(e))
        return jsonify({'error': str(e)}), 400
    except Exception as e:
        current_app.logger.error(f'Error al importar base de datos: {str(e)}')
        current_app.logger.error(traceback.format_exc())
        return jsonify({'error': f'Error al importar: {str(e)}'}), 500


def _refresh_post_import(app):
    """Sincroniza metadatos y limpia caches tras la importacion."""
    try:
        init_existing_tables(app)
        ensure_photos_scan_summary_table(app)
        ensure_photos_scan_table(app)
    except Exception as exc:  # pylint: disable=broad-except
        app.logger.warning('No se pudieron sincronizar todas las tablas tras la importacion: %s', exc)

    try:
        clear_extensions_cache()
        clear_support_types_cache()
    except Exception as exc:  # pylint: disable=broad-except
        app.logger.warning('No se pudieron limpiar las caches tras la importacion: %s', exc)


def _import_sqlite_database(content_bytes):
    """Reemplaza la base de datos SQLite por el archivo proporcionado."""
    db_path = Path(db.engine.url.database)
    db_path.parent.mkdir(parents=True, exist_ok=True)

    temp_file = tempfile.NamedTemporaryFile(delete=False, suffix=db_path.suffix)
    temp_path = Path(temp_file.name)
    try:
        temp_file.write(content_bytes)
        temp_file.flush()
    finally:
        temp_file.close()

    try:
        temp_uri = f"file:{quote(temp_path.resolve().as_posix(), safe='/:')}?mode=ro"
        with sqlite3.connect(temp_uri, uri=True) as connection:  # type: ignore[arg-type]
            connection.execute('SELECT name FROM sqlite_master LIMIT 1')
    except sqlite3.Error as exc:
        temp_path.unlink(missing_ok=True)
        raise ValueError(f'El archivo no es una base de datos SQLite valida: {exc}') from exc

    try:
        db.session.commit()
    except Exception:  # pylint: disable=broad-except
        db.session.rollback()
        temp_path.unlink(missing_ok=True)
        raise
    finally:
        db.session.remove()

    db.engine.dispose()

    try:
        temp_path.replace(db_path)
    finally:
        temp_path.unlink(missing_ok=True)

    table_count = 0
    try:
        inspector = inspect(db.engine)
        table_count = len(inspector.get_table_names())
    except Exception:  # pylint: disable=broad-except
        table_count = 0

    return {
        'bytes_written': len(content_bytes),
        'destination': str(db_path),
        'tables_detected': table_count,
        'full_replace': True
    }


def _import_from_sql(sql_content, replace_existing=False):
    """Importa datos desde contenido SQL"""
    from sqlalchemy import text
    
    # Dividir en sentencias individuales
    statements = [s.strip() for s in sql_content.split(';') if s.strip()]
    
    executed = 0
    skipped = 0
    errors = []
    
    for statement in statements:
        # Ignorar comentarios y líneas vacías
        if statement.startswith('--') or statement.startswith('/*') or not statement:
            continue
        
        try:
            # Si replace_existing es False, convertir INSERT a INSERT OR IGNORE
            if not replace_existing and statement.upper().startswith('INSERT'):
                statement = statement.replace('INSERT', 'INSERT OR IGNORE', 1)
            
            db.session.execute(text(statement))
            executed += 1
        except Exception as e:
            skipped += 1
            errors.append(f'Error en sentencia: {str(e)[:100]}')
            if len(errors) > 10:  # Limitar errores reportados
                errors.append('... (más errores omitidos)')
                break
    
    db.session.commit()
    
    return {
        'executed': executed,
        'skipped': skipped,
        'errors': errors[:10]  # Solo primeros 10 errores
    }


def _import_from_json(data, replace_existing=False):
    """Importa datos desde estructura JSON"""
    from sqlalchemy import text, inspect
    
    inspector = inspect(db.engine)
    existing_tables = inspector.get_table_names()
    
    imported_tables = 0
    imported_records = 0
    skipped_records = 0
    errors = []
    
    for table_name, records in data.items():
        if table_name not in existing_tables:
            errors.append(f'Tabla {table_name} no existe en la BD')
            continue
        
        imported_tables += 1
        
        for record in records:
            try:
                # Construir INSERT dinámico
                columns = ', '.join(record.keys())
                placeholders = ', '.join([f':{k}' for k in record.keys()])
                
                if replace_existing:
                    sql = f'INSERT OR REPLACE INTO {table_name} ({columns}) VALUES ({placeholders})'
                else:
                    sql = f'INSERT OR IGNORE INTO {table_name} ({columns}) VALUES ({placeholders})'
                
                db.session.execute(text(sql), record)
                imported_records += 1
            except Exception as e:
                skipped_records += 1
                if len(errors) < 10:
                    errors.append(f'{table_name}: {str(e)[:100]}')
    
    db.session.commit()
    
    return {
        'imported_tables': imported_tables,
        'imported_records': imported_records,
        'skipped_records': skipped_records,
        'errors': errors[:10]
    }


@bp.route('/reset-database', methods=['POST'])
def reset_database():
    """
    Resetea completamente la base de datos.
    
    Proceso:
    1. Crea backup automático (a menos que se especifique skip_backup=true)
    2. Elimina todas las tablas
    3. Recrea todas las tablas desde esquemas
    4. Pobla datos iniciales si seed=true
    
    JSON Request Body:
        {
            "skip_backup": false,  // Opcional: no crear backup (NO RECOMENDADO)
            "seed_data": true,      // Opcional: poblar datos iniciales
            "confirm": "CONFIRMAR"  // Requerido: confirmación explícita
        }
    
    JSON Response:
        {
            "success": true/false,
            "message": "...",
            "backup_path": "...",  // Si se creó backup
            "tables_created": [...],
            "records_seeded": {...}  // Si seed_data=true
        }
    """
    import subprocess
    import json as json_module
    
    try:
        data = request.get_json() or {}
    except Exception:
        return jsonify({
            'success': False,
            'message': 'Datos JSON inválidos'
        }), 400
    
    # Verificar confirmación
    confirm = data.get('confirm', '').strip()
    if confirm != 'CONFIRMAR':
        return jsonify({
            'success': False,
            'message': 'Confirmación requerida. Debe enviar "confirm": "CONFIRMAR"'
        }), 400
    
    skip_backup = data.get('skip_backup', False)
    seed_data = data.get('seed_data', True)
    
    response_data = {
        'success': False,
        'message': '',
        'timestamp': datetime.datetime.now().isoformat()
    }
    
    try:
        # Construir comando para ejecutar init_database.py
        root_dir = Path(__file__).parent.parent.parent
        script_path = root_dir / 'database' / 'init_database.py'
        
        if not script_path.exists():
            return jsonify({
                'success': False,
                'message': f'Script init_database.py no encontrado en: {script_path}'
            }), 500
        
        # Construir argumentos
        cmd = ['python', str(script_path), '--drop']
        
        if seed_data:
            cmd.append('--seed')
        
        if skip_backup:
            cmd.append('--no-backup')
        
        # Ejecutar script en un subprocess
        # Necesitamos simular la confirmación "CONFIRMAR" enviándola al stdin
        result = subprocess.run(
            cmd,
            cwd=str(root_dir),
            capture_output=True,
            text=True,
            input='CONFIRMAR\n',  # Enviar confirmación automáticamente
            timeout=60  # Timeout de 60 segundos
        )
        
        # Analizar resultado
        if result.returncode == 0:
            # Éxito
            response_data['success'] = True
            response_data['message'] = 'Base de datos reseteada exitosamente'
            
            # Extraer información del output
            output_lines = result.stdout.split('\n')
            
            # Buscar backup path
            for line in output_lines:
                if 'Backup guardado en:' in line:
                    backup_path = line.split('Backup guardado en:')[-1].strip()
                    response_data['backup_path'] = backup_path
            
            # Buscar tablas creadas
            tables_created = []
            for line in output_lines:
                if line.strip().startswith('✓ Tabla'):
                    # Ejemplo: "✓ Tabla 'file_types' creada"
                    parts = line.split("'")
                    if len(parts) >= 2:
                        tables_created.append(parts[1])
            
            if tables_created:
                response_data['tables_created'] = tables_created
            
            # Agregar output completo para depuración
            response_data['output'] = result.stdout
            
            return jsonify(response_data), 200
        else:
            # Error
            response_data['success'] = False
            response_data['message'] = 'Error al resetear la base de datos'
            response_data['error'] = result.stderr
            response_data['output'] = result.stdout
            return jsonify(response_data), 500
            
    except subprocess.TimeoutExpired:
        return jsonify({
            'success': False,
            'message': 'Timeout: El proceso tardó más de 60 segundos'
        }), 500
        
    except Exception as e:
        return jsonify({
            'success': False,
            'message': f'Error inesperado: {str(e)}'
        }), 500
