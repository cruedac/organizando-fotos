"""Extend SHA jobs without transforming the inventory."""

from sqlalchemy import inspect


def upgrade(engine):
    with engine.begin() as connection:
        # Serialize column checks if two Flask instances start together.
        connection.exec_driver_sql('BEGIN IMMEDIATE')
        columns = {column['name'] for column in inspect(connection).get_columns('multimedia_index_job')}
        for field, definition in (
            ('worker_process_started_at', 'BIGINT'),
            ('cancel_requested_at', 'DATETIME'),
            ('checkpoint_folder_id', 'INTEGER'),
            ('checkpoint_file_id', 'INTEGER'),
            ('pass_token', 'VARCHAR(36)'),
            ('request_key', 'VARCHAR(64)'),
        ):
            if field not in columns:
                connection.exec_driver_sql(
                    f'ALTER TABLE multimedia_index_job ADD COLUMN {field} {definition}'
                )
        connection.exec_driver_sql(
            'CREATE UNIQUE INDEX IF NOT EXISTS uq_multimedia_index_job_request '
            'ON multimedia_index_job(request_key) WHERE request_key IS NOT NULL'
        )
