"""Avisos por ruta, independientes de las decisiones sobre los pilotos."""
import os
import re
import sqlite3
import time
from contextlib import closing
from pathlib import Path

from flask import current_app
from sqlalchemy import inspect, text

from app import db
from app.services.racing_scheduler import location


def conflicts(refresh=False):
    app = current_app
    now = time.monotonic()
    key = 'racing_date_alerts'
    stamp, saved = app.extensions.get(key, (0, None))
    if not refresh and saved is not None and now - stamp < 120:
        return saved
    root = os.path.normcase(os.path.abspath(app.config.get('RACING_ROOT', r'G:\Fotos\Carreras'))) + os.sep
    result = {}
    if inspect(db.engine).has_table('multimedia_metadata'):
        # Limitar por el índice de rutas antes de cruzar con los archivos actuales.
        sql = text("""
            SELECT f.id, f.path, f.sha256, m.captured_at, m.capture_source
            FROM multimedia_metadata m JOIN multimedia_file f ON f.path=m.path
            WHERE m.path >= :root AND m.path < :stop AND m.origin='embedded'
              AND m.status='processed' AND m.captured_at IS NOT NULL
              AND substr(m.path,:pos,4) != substr(m.captured_at,1,4)
              AND f.status='indexed' AND f.media_type='image'
              AND (m.sha256=f.sha256 OR (m.sha256 IS NULL AND
                   m.size_bytes=f.size_bytes AND m.mtime_ns=f.mtime_ns))
        """)
        params = dict(root=root, stop=root[:-1]+chr(ord(root[-1])+1),
                      pos=len(root+'temporada ')+1)
        for ident, path, digest, captured, source in db.session.execute(sql, params):
            match = re.match(r'temporada[ _-]+(\d{4})[\\/]', path[len(root):], re.I)
            if match and match[1] != captured[:4]:
                result[ident] = dict(id=ident, path=path, digest=digest, season=match[1],
                                     date=captured[:19], source=source, dot=False)

    if not app.testing or app.config.get('RACING_PROGRESS_PATH'):
        progress = location(app).resolve()
        if progress.is_file():
            try:
                with closing(sqlite3.connect(progress.as_uri()+'?mode=ro', uri=True, timeout=2)) as conn:
                    flags = conn.execute("SELECT path,sha256 FROM dot_progress WHERE result='date_conflict'").fetchall()
            except sqlite3.Error:
                app.logger.warning('No se pudieron consultar las alertas de fechas del Dot')
            else:
                for path, digest in flags:
                    if not os.path.normcase(path).startswith(root):
                        continue
                    ident = db.session.execute(text("""
                        SELECT id FROM multimedia_file WHERE path=:path AND sha256=:digest
                        AND media_type='image' AND status='indexed'
                    """), dict(path=path, digest=digest)).scalar()
                    if ident is not None:
                        match = re.search(r'temporada[ _-]+(\d{4})', path, re.I)
                        row = result.setdefault(ident, dict(id=ident, path=path, digest=digest,
                            season=match[1] if match else '?', date=None, source=None))
                        row['dot'] = True
    for row in result.values():
        path = Path(row['path'])
        row.update(filename=path.name, folder=str(path.parent))
    app.extensions[key] = (now, result)
    return result
