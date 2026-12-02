"""Add worker heartbeat and checkpoint fields without rewriting job history."""
from __future__ import annotations

from sqlalchemy import inspect, text


JOB_COLUMNS = {
    'multimedia_index_job': {
        'worker_pid': 'INTEGER',
        'phase': 'VARCHAR(40)',
        'current_item': 'VARCHAR(1024)',
        'heartbeat_at': 'DATETIME',
        'checkpoint_at': 'DATETIME',
    },
    'multimedia_visual_job': {
        'worker_pid': 'INTEGER',
        'phase': 'VARCHAR(40)',
        'current_item': 'VARCHAR(1024)',
        'heartbeat_at': 'DATETIME',
        'checkpoint_at': 'DATETIME',
    },
    'multimedia_discovery_job': {
        'phase': 'VARCHAR(40)',
        'current_item': 'VARCHAR(1024)',
        'heartbeat_at': 'DATETIME',
        'checkpoint_at': 'DATETIME',
    },
}


def upgrade(engine):
    with engine.begin() as connection:
        tables = set(inspect(connection).get_table_names())
        for table_name, columns_to_add in JOB_COLUMNS.items():
            if table_name not in tables:
                continue
            existing_columns = {
                column['name']
                for column in inspect(connection).get_columns(table_name)
            }
            for name, sql_type in columns_to_add.items():
                if name not in existing_columns:
                    connection.execute(text(
                        'ALTER TABLE "{}" ADD COLUMN "{}" {}'.format(
                            table_name,
                            name,
                            sql_type,
                        )
                    ))


def downgrade(engine):
    raise RuntimeError(
        'La migración de monitorización es aditiva; eliminar sus columnas '
        'requiere reconstruir las tablas SQLite.'
    )
