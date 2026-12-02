"""Persist automatic SHA-256 requests and their unique index jobs."""

from sqlalchemy import inspect


def upgrade(engine):
    with engine.begin() as connection:
        for table, field, sql_type in (
            ('multimedia_discovery_job', 'automatic_sha_path', 'VARCHAR(1024)'),
            ('multimedia_discovery_job', 'automatic_sha_error', 'TEXT'),
            ('multimedia_index_job', 'automatic_discovery_job_id', 'INTEGER'),
        ):
            columns = inspect(connection).get_columns(table)
            if not any(column['name'] == field for column in columns):
                connection.exec_driver_sql(
                    f'ALTER TABLE {table} ADD COLUMN {field} {sql_type}'
                )
        connection.exec_driver_sql(
            'CREATE UNIQUE INDEX IF NOT EXISTS ix_multimedia_index_job_automatic_discovery '
            'ON multimedia_index_job (automatic_discovery_job_id)'
        )
