"""Persist verification scopes and file checkpoints."""

from sqlalchemy import inspect


def upgrade(engine):
    with engine.begin() as connection:
        for table, field, sql_type in (
            ('multimedia_discovery_job', 'verification_path', 'VARCHAR(1024)'),
            ('multimedia_file', 'last_verified_job_id', 'INTEGER'),
        ):
            columns = inspect(connection).get_columns(table)
            if not any(column['name'] == field for column in columns):
                connection.exec_driver_sql(
                    f'ALTER TABLE {table} ADD COLUMN {field} {sql_type}'
                )
