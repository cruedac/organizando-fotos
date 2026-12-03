"""Adapt an empty SQLite inventory after its manual reset."""

import argparse
import sqlite3
from pathlib import Path


REMOVED_COLUMNS = ('width', 'height', 'format', 'captured_at', 'camera_make', 'camera_model')


def upgrade(database_path: Path) -> tuple[str, ...]:
    if sqlite3.sqlite_version_info < (3, 35, 0):
        raise RuntimeError('Se requiere SQLite 3.35 o posterior para eliminar columnas.')
    uri = database_path.resolve(strict=True).as_uri() + '?mode=rw'
    connection = sqlite3.connect(uri, uri=True)
    try:
        connection.execute('PRAGMA foreign_keys = ON')
        with connection:
            connection.execute('BEGIN IMMEDIATE')
            for table in ('multimedia_file', 'multimedia_duplicate_review'):
                if connection.execute(f'SELECT 1 FROM "{table}" LIMIT 1').fetchone():
                    raise RuntimeError('El inventario y sus decisiones deben estar vacíos.')
            columns = {row[1] for row in connection.execute('PRAGMA table_info(multimedia_file)')}
            removed = tuple(name for name in REMOVED_COLUMNS if name in columns)
            for name in removed:
                connection.execute(f'ALTER TABLE multimedia_file DROP COLUMN "{name}"')
            for table in ('multimedia_file', 'multimedia_duplicate_review'):
                if connection.execute(f'PRAGMA foreign_key_check("{table}")').fetchone():
                    raise RuntimeError('La comprobación de claves foráneas del inventario falló.')
        return removed
    finally:
        connection.close()


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('database', type=Path, help='Ruta explícita a la base SQLite del inventario')
    args = parser.parse_args()
    try:
        removed = upgrade(args.database)
    except (OSError, sqlite3.Error, RuntimeError) as exc:
        parser.exit(1, f'{exc}\n')
    print(f'Columnas eliminadas: {", ".join(removed)}' if removed else 'El esquema ya está actualizado.')
