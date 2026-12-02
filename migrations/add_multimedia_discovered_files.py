"""Add a persistent file manifest for multimedia discovery generations."""
from __future__ import annotations

from sqlalchemy import inspect, text


def upgrade(engine):
    from app.models.multimedia import (
        MultimediaDiscoveredFile,
        MultimediaDiscoveryJob,
    )

    with engine.begin() as connection:
        tables = set(inspect(connection).get_table_names())
        if 'multimedia_discovery_job' in tables:
            columns = {
                column['name']
                for column in inspect(connection).get_columns(
                    'multimedia_discovery_job'
                )
            }
            if 'file_manifest_version' not in columns:
                connection.execute(text(
                    'ALTER TABLE multimedia_discovery_job '
                    'ADD COLUMN file_manifest_version INTEGER NOT NULL DEFAULT 0'
                ))
        MultimediaDiscoveredFile.__table__.create(
            bind=connection,
            checkfirst=True,
        )
        for index in MultimediaDiscoveredFile.__table__.indexes:
            index.create(bind=connection, checkfirst=True)


def downgrade(engine):
    raise RuntimeError(
        'La migración del manifiesto es aditiva; eliminar sus datos y la '
        'columna de versión requiere reconstruir tablas SQLite.'
    )
