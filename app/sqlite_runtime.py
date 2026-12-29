"""SQLite connection policy shared by Flask and the multimedia subprocesses."""
import os
import sqlite3
from pathlib import Path

from sqlalchemy import event

BUSY_TIMEOUT_MS = 30_000


def sqlite_contention(error):
    original = getattr(error, 'orig', error)
    code = getattr(original, 'sqlite_errorcode', None)
    return isinstance(original, sqlite3.Error) and code is not None and (
        code & 0xff
    ) in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)


def init_sqlite(engine):
    if engine.dialect.name != 'sqlite':
        return

    @event.listens_for(engine, 'connect')
    def configure(connection, _):
        cursor = connection.cursor()
        try:
            cursor.execute(f'PRAGMA busy_timeout={BUSY_TIMEOUT_MS}')
            cursor.execute('PRAGMA synchronous=FULL')
            cursor.execute('PRAGMA foreign_keys=ON')
        finally:
            cursor.close()

    @event.listens_for(engine, 'handle_error')
    def rollback_failed_commit(context):
        # A BUSY COMMIT leaves SQLite's native transaction open even though
        # SQLAlchemy has already deactivated its transaction object.
        if context.statement is None and context.connection is not None and sqlite_contention(
            context.original_exception,
        ):
            driver = context.connection.connection.driver_connection
            if driver.in_transaction:
                try:
                    driver.rollback()
                except sqlite3.Error:
                    context.is_disconnect = True


def _can_use_wal(path):
    sync_roots = [Path(value).resolve() for name, value in os.environ.items()
                  if name.casefold().startswith('onedrive') and value and Path(value).is_absolute()]
    if any(path.is_relative_to(root) for root in sync_roots) or any(
        part.casefold().startswith(('onedrive', 'dropbox', 'google drive', 'icloud', 'movistar cloud'))
        for part in path.parts
    ):
        return False
    if os.name != 'nt':
        return False  # The deployed application runs on Windows.

    import ctypes

    kernel = ctypes.windll.kernel32
    if kernel.GetDriveTypeW(path.anchor) != 3:  # DRIVE_FIXED
        return False
    filesystem = ctypes.create_unicode_buffer(32)
    return bool(kernel.GetVolumeInformationW(
        path.anchor, None, 0, None, None, None, filesystem, len(filesystem),
    )) and filesystem.value.upper() in ('NTFS', 'REFS')


def require_existing_database(engine):
    database = engine.url.database
    if engine.dialect.name == 'sqlite':
        path = Path(database) if database else None
        if path is None or not path.is_file() or path.stat().st_size < 100:
            raise RuntimeError('La base SQLite configurada debe existir y contener datos antes de abrirla.')


def prepare_journal(engine):
    """Only Flask may switch the persistent mode, once at startup if necessary."""
    database = engine.url.database
    if engine.dialect.name != 'sqlite' or not database or database == ':memory:' or database.startswith('file:'):
        return
    local = _can_use_wal(Path(database).resolve())
    with engine.connect() as connection:
        mode = connection.exec_driver_sql('PRAGMA journal_mode').scalar_one()
        if local and mode != 'wal':
            mode = connection.exec_driver_sql('PRAGMA journal_mode=WAL').scalar_one()
            if mode != 'wal':
                raise RuntimeError('SQLite no pudo activar WAL en la base local.')
        if not local and mode == 'wal':
            raise RuntimeError('La ubicación de SQLite no es apta para WAL. Abre una copia local existente.')
