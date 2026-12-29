"""Extend existing metadata jobs and add durable per-file checkpoints."""

from sqlalchemy import inspect


def upgrade(engine):
    from app.models.multimedia import MultimediaMetadataCheckpoint

    with engine.begin() as connection:
        columns = {column['name'] for column in inspect(connection).get_columns('multimedia_metadata_job')}
        for field, definition in (
            ('worker_pid', 'INTEGER'),
            ('worker_process_started_at', 'BIGINT'),
            ('heartbeat_at', 'DATETIME'),
            ('cancel_requested_at', 'DATETIME'),
            ('current_folder', 'VARCHAR(1024)'),
            ('current_batch', 'INTEGER NOT NULL DEFAULT 0'),
            ('files_extracted', 'INTEGER NOT NULL DEFAULT 0'),
            ('files_without_metadata', 'INTEGER NOT NULL DEFAULT 0'),
            ('warnings_count', 'INTEGER NOT NULL DEFAULT 0'),
            ('elapsed_seconds', 'FLOAT NOT NULL DEFAULT 0'),
            ('attempt_started_at', 'DATETIME'),
        ):
            if field not in columns:
                connection.exec_driver_sql(
                    f'ALTER TABLE multimedia_metadata_job ADD COLUMN {field} {definition}'
                )
        MultimediaMetadataCheckpoint.__table__.create(connection, checkfirst=True)
