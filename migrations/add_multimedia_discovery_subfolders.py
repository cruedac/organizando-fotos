"""Persist the subfolder-recursion option for roots and discovery jobs."""
from __future__ import annotations

from sqlalchemy import inspect, text


def upgrade(engine):
    with engine.begin() as connection:
        tables = set(inspect(connection).get_table_names())
        for table_name in ('multimedia_root', 'multimedia_discovery_job'):
            if table_name not in tables:
                continue
            columns = {
                column['name']
                for column in inspect(connection).get_columns(table_name)
            }
            if 'include_subfolders' not in columns:
                connection.execute(text(
                    'ALTER TABLE "{}" ADD COLUMN include_subfolders '
                    'BOOLEAN NOT NULL DEFAULT 1'.format(table_name)
                ))


def downgrade(engine):
    raise RuntimeError(
        'La migración de inclusión de subcarpetas es aditiva; eliminar sus '
        'columnas requiere reconstruir tablas SQLite y no es seguro de forma '
        'automática.'
    )
