"""Persist the discovery generation and folder selected by each analysis job."""
from __future__ import annotations

from sqlalchemy import inspect, text


SOURCE_COLUMNS = (
    'discovery_root_id',
    'discovery_generation',
    'discovery_folder_id',
)


def upgrade(engine):
    with engine.begin() as connection:
        tables = set(inspect(connection).get_table_names())
        for table_name in ('multimedia_index_job', 'multimedia_visual_job'):
            if table_name not in tables:
                continue
            columns = {
                column['name']
                for column in inspect(connection).get_columns(table_name)
            }
            for column_name in SOURCE_COLUMNS:
                if column_name not in columns:
                    connection.execute(text(
                        'ALTER TABLE "{}" ADD COLUMN "{}" INTEGER'.format(
                            table_name,
                            column_name,
                        )
                    ))


def downgrade(engine):
    raise RuntimeError(
        'La migración del origen de descubrimiento es aditiva; eliminar sus '
        'columnas requiere reconstruir tablas SQLite y no es seguro de forma '
        'automática.'
    )
