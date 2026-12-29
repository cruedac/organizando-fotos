"""Separate active/candidate generations and version folder snapshots."""
from __future__ import annotations

from sqlalchemy import inspect, text


_FOLDER_TABLE_SQL = """
CREATE TABLE multimedia_folder_generation_new (
    id INTEGER NOT NULL PRIMARY KEY,
    root_id INTEGER NOT NULL,
    parent_id INTEGER,
    path VARCHAR(1024) NOT NULL,
    relative_path VARCHAR(1024) NOT NULL,
    name VARCHAR(255) NOT NULL,
    direct_file_count INTEGER NOT NULL,
    direct_media_file_count INTEGER NOT NULL,
    direct_subfolder_count INTEGER NOT NULL,
    discovery_status VARCHAR(24) NOT NULL,
    discovery_generation INTEGER NOT NULL,
    last_discovered_at DATETIME,
    error_count INTEGER NOT NULL,
    last_error TEXT,
    updated_at DATETIME NOT NULL,
    CONSTRAINT uq_multimedia_folder_generation_path
        UNIQUE (root_id, discovery_generation, path),
    FOREIGN KEY(root_id) REFERENCES multimedia_root(id) ON DELETE CASCADE,
    FOREIGN KEY(parent_id)
        REFERENCES multimedia_folder_generation_new(id) ON DELETE CASCADE
)
"""

_FOLDER_COLUMNS = (
    'id',
    'root_id',
    'parent_id',
    'path',
    'relative_path',
    'name',
    'direct_file_count',
    'direct_media_file_count',
    'direct_subfolder_count',
    'discovery_status',
    'discovery_generation',
    'last_discovered_at',
    'error_count',
    'last_error',
    'updated_at',
)


def _has_generation_unique_constraint(connection) -> bool:
    return any(
        tuple(constraint.get('column_names') or ()) == (
            'root_id',
            'discovery_generation',
            'path',
        )
        for constraint in inspect(connection).get_unique_constraints(
            'multimedia_folder'
        )
    )


def _rebuild_folder_table(engine) -> None:
    from app.models.multimedia import MultimediaFolder

    with engine.connect() as connection:
        connection.exec_driver_sql('PRAGMA foreign_keys=OFF')
        connection.commit()
        try:
            with connection.begin():
                connection.exec_driver_sql(_FOLDER_TABLE_SQL)
                columns = ', '.join('"{}"'.format(name) for name in _FOLDER_COLUMNS)
                connection.execute(text(
                    'INSERT INTO multimedia_folder_generation_new ({}) '
                    'SELECT {} FROM multimedia_folder'.format(columns, columns)
                ))
                connection.exec_driver_sql('DROP TABLE multimedia_folder')
                connection.exec_driver_sql(
                    'ALTER TABLE multimedia_folder_generation_new '
                    'RENAME TO multimedia_folder'
                )
                for index in MultimediaFolder.__table__.indexes:
                    index.create(bind=connection, checkfirst=True)
            violations = connection.exec_driver_sql(
                'PRAGMA foreign_key_check'
            ).fetchall()
            if violations:
                raise RuntimeError(
                    'La reconstrucción de multimedia_folder produjo '
                    'referencias foráneas inconsistentes.'
                )
        except Exception:
            if connection.in_transaction():
                connection.rollback()
            raise
        finally:
            if connection.in_transaction():
                connection.rollback()
            connection.exec_driver_sql('PRAGMA foreign_keys=ON')
            connection.commit()


def upgrade(engine):
    """Add the active-generation pointer and version folder rows."""
    with engine.begin() as connection:
        tables = set(inspect(connection).get_table_names())
        if 'multimedia_root' not in tables or 'multimedia_folder' not in tables:
            raise RuntimeError(
                'Ejecuta primero las migraciones de raíces y carpetas multimedia.'
            )
        root_columns = {
            column['name']
            for column in inspect(connection).get_columns('multimedia_root')
        }
        if 'active_generation' not in root_columns:
            connection.execute(text(
                'ALTER TABLE multimedia_root ADD COLUMN active_generation INTEGER'
            ))
        if 'candidate_generation' not in root_columns:
            connection.execute(text(
                'ALTER TABLE multimedia_root ADD COLUMN candidate_generation INTEGER'
            ))

    with engine.connect() as connection:
        rebuild = not _has_generation_unique_constraint(connection)
    if rebuild:
        _rebuild_folder_table(engine)


def downgrade(engine):
    raise RuntimeError(
        'El downgrade requiere consolidar primero las generaciones de carpetas.'
    )
