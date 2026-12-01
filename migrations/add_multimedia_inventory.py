"""Idempotent migration for the persistent multimedia inventory."""
from __future__ import annotations

import sys
from pathlib import Path
from sqlalchemy import inspect, text

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))


def upgrade(engine):
    """Create inventory tables and indexes without changing existing tables."""
    from app.models.multimedia import (
        MultimediaFile,
        MultimediaIndexJob,
        MultimediaOperationLock,
    )

    with engine.begin() as connection:
        for model in (MultimediaFile, MultimediaIndexJob):
            model.__table__.create(bind=connection, checkfirst=True)

        columns = {
            column['name']
            for column in inspect(connection).get_columns('multimedia_index_job')
        }
        if 'force_rehash' not in columns:
            connection.execute(text(
                'ALTER TABLE multimedia_index_job '
                'ADD COLUMN force_rehash BOOLEAN NOT NULL DEFAULT 0'
            ))

        visual_columns = {
            'visual_phash': 'VARCHAR(16)',
            'visual_dhash': 'VARCHAR(16)',
            'visual_algorithm_version': 'INTEGER',
            'visual_status': 'VARCHAR(16)',
            'visual_analyzed_at': 'DATETIME',
            'visual_error': 'TEXT',
            'visual_signature': 'VARCHAR(255)',
        }
        existing_columns = {
            column['name']
            for column in inspect(connection).get_columns('multimedia_file')
        }
        for column_name, column_type in visual_columns.items():
            if column_name not in existing_columns:
                connection.execute(text(
                    'ALTER TABLE multimedia_file ADD COLUMN {} {}'.format(
                        column_name, column_type
                    )
                ))

        from app.models.multimedia import MultimediaVisualJob
        MultimediaVisualJob.__table__.create(bind=connection, checkfirst=True)
        MultimediaOperationLock.__table__.create(bind=connection, checkfirst=True)
        for model in (
            MultimediaFile,
            MultimediaIndexJob,
            MultimediaVisualJob,
            MultimediaOperationLock,
        ):
            for index in model.__table__.indexes:
                index.create(bind=connection, checkfirst=True)

        for table_name, job_type in (
            ('multimedia_index_job', 'inventory'),
            ('multimedia_visual_job', 'visual'),
        ):
            active_jobs = connection.execute(text(
                'SELECT root_path, id, scan_token FROM {} '
                "WHERE status IN ('pending', 'running')".format(table_name)
            )).fetchall()
            for root_path, job_id, scan_token in active_jobs:
                connection.execute(text(
                    'INSERT OR IGNORE INTO multimedia_operation_lock '
                    '(root_path, job_type, job_id, scan_token) '
                    'VALUES (:root_path, :job_type, :job_id, :scan_token)'
                ), {
                    'root_path': root_path,
                    'job_type': job_type,
                    'job_id': job_id,
                    'scan_token': scan_token,
                })


if __name__ == '__main__':
    from app import create_app, db

    app = create_app()
    with app.app_context():
        upgrade(db.engine)
    print("Migración del inventario multimedia completada.")
