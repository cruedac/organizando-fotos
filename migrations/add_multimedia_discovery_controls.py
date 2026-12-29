"""Add persistent worker identity and cancellation fields."""
from __future__ import annotations

from sqlalchemy import inspect, text


_COLUMNS = {
    'last_completed_folder_path': 'VARCHAR(1024)',
    'cancel_requested_at': 'DATETIME',
    'worker_pid': 'INTEGER',
    'worker_process_started_at': 'BIGINT',
    'worker_parent_pid': 'INTEGER',
    'worker_parent_started_at': 'BIGINT',
    'worker_owner_token': 'VARCHAR(36)',
}


def upgrade(engine):
    """Add nullable recovery columns without changing existing discovery data."""
    with engine.begin() as connection:
        if 'multimedia_discovery_job' not in inspect(connection).get_table_names():
            return
        columns = {
            column['name']
            for column in inspect(connection).get_columns(
                'multimedia_discovery_job'
            )
        }
        for column_name, column_type in _COLUMNS.items():
            if column_name not in columns:
                connection.execute(text(
                    'ALTER TABLE multimedia_discovery_job ADD COLUMN {} {}'.format(
                        column_name,
                        column_type,
                    )
                ))


def downgrade(engine):
    """SQLite cannot safely drop these columns on all supported versions."""
    raise RuntimeError(
        'La migración de controles de descubrimiento no es reversible de forma '
        'segura en todas las versiones SQLite soportadas.'
    )
