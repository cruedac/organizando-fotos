from flask import Flask, jsonify, request
from flask_sqlalchemy import SQLAlchemy
from flask_caching import Cache
from config import Config
from .sqlite_runtime import init_sqlite, prepare_journal, require_existing_database, sqlite_contention

# Inicializar extensiones
db = SQLAlchemy()
cache = Cache()

def create_app(config_class=Config):
    app = Flask(__name__)
    app.config.from_object(config_class)
    
    # Configurar cache simple en memoria
    app.config['CACHE_TYPE'] = 'simple'
    app.config['CACHE_DEFAULT_TIMEOUT'] = 300  # 5 minutos
    
    # Inicializar extensiones
    db.init_app(app)
    cache.init_app(app)
    with app.app_context():
        if app.config.get('SQLITE_DATABASE_OVERRIDE') and not app.testing:
            require_existing_database(db.engine)
        init_sqlite(db.engine)
    
    # Asegurarse de que existan los directorios necesarios
    import os
    os.makedirs(app.config['UPLOAD_FOLDER'], exist_ok=True)
    # Directorio para logs y reportes de importación
    logs_dir = os.path.join(os.path.dirname(app.instance_path), 'logs')
    reports_dir = os.path.join(os.path.dirname(app.instance_path), 'data', 'import_reports')
    os.makedirs(logs_dir, exist_ok=True)
    os.makedirs(reports_dir, exist_ok=True)

    # Configurar logging a fichero (rotating)
    try:
        import logging
        from logging.handlers import RotatingFileHandler
        log_file = os.path.join(logs_dir, 'app.log')
        handler = RotatingFileHandler(log_file, maxBytes=2 * 1024 * 1024, backupCount=5, encoding='utf-8')
        handler.setLevel(logging.INFO)
        formatter = logging.Formatter('%(asctime)s %(levelname)s: %(message)s [in %(pathname)s:%(lineno)d]')
        handler.setFormatter(formatter)
        if not app.logger.handlers:
            app.logger.addHandler(handler)
        app.logger.setLevel(logging.INFO)
        app.logger.info('Aplicación iniciada, logger a fichero configurado.')
    except Exception as e:
        app.logger.warning('No se pudo configurar logging a fichero: %s', e)
    
    # Registrar blueprints
    from .routes import main, api, maintenance, tables, videos, photos, racing
    app.register_blueprint(main.bp)
    app.register_blueprint(api.bp, url_prefix='/api')
    app.register_blueprint(photos.bp)
    app.register_blueprint(racing.bp)
    app.register_blueprint(maintenance.bp)
    app.register_blueprint(tables.bp)
    app.register_blueprint(videos.bp)
    
    # Crear las tablas de la base de datos y asegurar que el directorio data existe
    import os
    with app.app_context():
        if db.engine.dialect.name == 'sqlite' and db.engine.url.database not in (None, '', ':memory:'):
            from pathlib import Path
            database = db.engine.url.database
            if not database.startswith('file:'):
                Path(database).parent.mkdir(parents=True, exist_ok=True)
        prepare_journal(db.engine)
        if db.engine.dialect.name == 'sqlite':
            with db.engine.connect() as connection:
                settings = {
                    key: connection.exec_driver_sql(f'PRAGMA {key}').scalar_one()
                    for key in ('journal_mode', 'busy_timeout', 'synchronous', 'foreign_keys')
                }
            app.logger.info('Configuración efectiva de SQLite %s', settings)

    from sqlalchemy.exc import OperationalError

    @app.errorhandler(OperationalError)
    def handle_database_error(error):
        db.session.rollback()
        if not sqlite_contention(error):
            app.logger.exception('Error de operación en la base de datos.')
            return 'Error de base de datos.', 500
        app.logger.warning('SQLite ocupado en %s.', request.path)
        return jsonify(error='SQLite sigue ocupado. Vuelve a intentar la operación.'), 503
    
    from migrations.add_multimedia_inventory import upgrade as upgrade_multimedia_inventory
    from migrations.add_duplicate_review import upgrade as upgrade_duplicate_review
    from migrations.add_multimedia_folders import upgrade as upgrade_multimedia_folders
    from migrations.add_multimedia_discovered_files import (
        upgrade as upgrade_multimedia_discovered_files,
    )
    from migrations.add_multimedia_discovery_controls import (
        upgrade as upgrade_multimedia_discovery_controls,
    )
    from migrations.add_multimedia_discovery_subfolders import (
        upgrade as upgrade_multimedia_discovery_subfolders,
    )
    from migrations.add_multimedia_active_generations import (
        upgrade as upgrade_multimedia_active_generations,
    )
    from migrations.add_multimedia_verification import (
        upgrade as upgrade_multimedia_verification,
    )
    from migrations.add_multimedia_automatic_sha import upgrade as upgrade_multimedia_automatic_sha
    from migrations.add_multimedia_metadata import upgrade as upgrade_multimedia_metadata
    from migrations.add_multimedia_metadata_workers import upgrade as upgrade_multimedia_metadata_workers
    from migrations.add_racing_catalog import upgrade as upgrade_racing_catalog
    from migrations.add_sha_worker import upgrade as upgrade_sha_worker
    from migrations.add_worker_stability import upgrade as upgrade_worker_stability
    from app.services.multimedia_metadata_jobs import recover_metadata_jobs
    from migrations.add_analysis_discovery_source import (
        upgrade as upgrade_analysis_discovery_source,
    )
    from migrations.add_multimedia_worker_monitoring import (
        upgrade as upgrade_multimedia_worker_monitoring,
    )
    from app.services.multimedia_indexer import recover_expired_index_jobs
    from app.services.multimedia_folder_discovery import recover_expired_discovery_jobs
    from app.services.visual_indexer import recover_expired_visual_jobs
    with app.app_context():
        upgrade_multimedia_inventory(db.engine)
        upgrade_duplicate_review(db.engine)
        upgrade_multimedia_folders(db.engine)
        upgrade_multimedia_discovered_files(db.engine)
        upgrade_multimedia_discovery_controls(db.engine)
        upgrade_multimedia_discovery_subfolders(db.engine)
        upgrade_multimedia_active_generations(db.engine)
        upgrade_multimedia_verification(db.engine)
        upgrade_multimedia_automatic_sha(db.engine)
        upgrade_analysis_discovery_source(db.engine)
        upgrade_multimedia_worker_monitoring(db.engine)
        upgrade_multimedia_metadata(db.engine)
        upgrade_multimedia_metadata_workers(db.engine)
        upgrade_sha_worker(db.engine)
        upgrade_worker_stability(db.engine)
        upgrade_racing_catalog(db.engine)
        from app.services.racing_editions import complete_local
        complete_local()
        db.create_all()
        recover_expired_index_jobs()
        recover_expired_visual_jobs()
        recover_expired_discovery_jobs()
        recover_metadata_jobs()
    from .models.database import (
        ensure_table_field_description_column,
        ensure_photos_scan_table,
        ensure_photos_scan_summary_table,
    )
    ensure_table_field_description_column(app)
    ensure_photos_scan_summary_table(app)
    ensure_photos_scan_table(app)
        
    # Inicializar extensiones de archivo
    from .models.database import FileType, init_existing_tables
    FileType.init_db(app)
    init_existing_tables(app)
    from app.services.multimedia_automatic_sha import recover_automatic_sha, start_sha_supervisor
    with app.app_context():
        recover_automatic_sha(app)
    start_sha_supervisor(app)
    from app.services.racing_scheduler import start as start_racing_scheduler
    start_racing_scheduler(app)
    from app.services.photo_quality import start as start_quality
    start_quality(app)

    return app
