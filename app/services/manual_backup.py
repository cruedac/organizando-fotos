"""Copia manual de SQLite con progreso y publicación al finalizar."""
import os
import sqlite3
import tempfile
from contextlib import closing
from pathlib import Path
from queue import SimpleQueue
from threading import Lock, Thread

from app.services.media_metadata import format_size


_busy = Lock()


def _copy(source, target, report):
    source = source.resolve(strict=True)
    if target.is_dir():
        target = target / source.name
    target = target.absolute()
    if (target.is_symlink() or target.resolve() == source
            or (target.exists() and target.samefile(source))
            or any(target.resolve() == Path(str(source) + ext) for ext in ('-wal', '-shm', '-journal'))):
        raise ValueError('Elige un destino distinto de la base de datos y sus archivos auxiliares.')
    target.parent.mkdir(parents=True, exist_ok=True)
    last = -1

    def progress(status, remaining, total):
        nonlocal last
        if status in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
            raise RuntimeError('La base de datos está ocupada. Inténtalo de nuevo más tarde.')
        percent = min(99, (total - remaining) * 100 // max(total, 1))
        if percent != last:
            last = percent
            report(dict(percent=percent, message=f'Copiando {source.name} · {percent} %'))

    with tempfile.TemporaryDirectory(dir=target.parent, prefix='.backup-') as folder:
        temp = Path(folder) / 'copy.db'
        with closing(sqlite3.connect(source.as_uri() + '?mode=ro', uri=True)) as src, \
                closing(sqlite3.connect(temp)) as dest:
            src.backup(dest, pages=512, progress=progress)
            report(dict(percent=99, message='Copia realizada. Contando tablas y registros…'))
            tables = dest.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT GLOB 'sqlite_*'").fetchall()
            records = 0
            for name, in tables:
                quoted = name.replace('"', '""')
                records += dest.execute(f'SELECT COUNT(*) FROM "{quoted}"').fetchone()[0]
        report(dict(percent=99, message='Guardando la copia en el destino…'))
        size = format_size(temp.stat().st_size)
        if any(Path(str(target) + ext).exists() for ext in ('-wal', '-shm', '-journal')):
            raise ValueError('El destino tiene archivos de SQLite asociados. Elige otro nombre.')
        os.replace(temp, target)
    return dict(percent=100, done=True, message=(
        f'Copia de {source.name} completada ({size}) con {len(tables)} tablas y {records} registros. '
        f'Archivo generado en {target}'))


def backup_events(source, target):
    events = SimpleQueue()

    def worker():
        try:
            result = _copy(source, target, events.put)
        except Exception as exc:
            result = dict(error=f'No se pudo crear la copia. {exc}')
        finally:
            _busy.release()
        events.put(result)

    if not _busy.acquire(blocking=False):
        yield dict(error='Ya hay una copia de seguridad en curso.')
        return
    try:
        Thread(target=worker, name='sqlite-backup').start()
    except RuntimeError:
        _busy.release()
        yield dict(error='No se pudo iniciar la copia.')
        return
    yield dict(percent=0, message='Preparando la copia…')
    while True:
        event = events.get()
        yield event
        if event.get('done') or event.get('error'):
            return
