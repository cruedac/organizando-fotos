"""Extend visual process ownership and metadata diagnostics without rewriting data."""
from sqlalchemy import inspect


def upgrade(engine):
    with engine.begin() as conn:
        conn.exec_driver_sql('BEGIN IMMEDIATE')
        for table, fields in (
            ('multimedia_visual_job', {'worker_process_started_at': 'BIGINT', 'cancel_requested_at': 'DATETIME'}),
            ('multimedia_metadata_job', {'diagnostic': 'JSON', 'last_confirmed_batch': 'INTEGER'}),
        ):
            existing = {column['name'] for column in inspect(conn).get_columns(table)}
            for name, datatype in fields.items():
                if name not in existing:
                    conn.exec_driver_sql(f'ALTER TABLE {table} ADD COLUMN {name} {datatype}')
