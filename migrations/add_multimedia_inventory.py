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
    from app.models.multimedia import MultimediaFile, MultimediaIndexJob

    with engine.begin() as connection:
        for model in (MultimediaFile, MultimediaIndexJob):
            model.__table__.create(bind=connection, checkfirst=True)
            for index in model.__table__.indexes:
                index.create(bind=connection, checkfirst=True)

        columns = {
            column['name']
            for column in inspect(connection).get_columns('multimedia_index_job')
        }
        if 'force_rehash' not in columns:
            connection.execute(text(
                'ALTER TABLE multimedia_index_job '
                'ADD COLUMN force_rehash BOOLEAN NOT NULL DEFAULT 0'
            ))


if __name__ == '__main__':
    from app import create_app, db

    app = create_app()
    with app.app_context():
        upgrade(db.engine)
    print("Migración del inventario multimedia completada.")
