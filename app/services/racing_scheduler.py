"""Programación local del catálogo. La conexión auxiliar nunca abre multimedia.db."""
import json
import os
import tempfile
import sqlite3
import threading
import time
from collections import defaultdict, deque
from contextlib import contextmanager, closing
from datetime import datetime
from pathlib import Path

from app import db
from app.services import racing_folder_plan as plan
from app.models.multimedia import MultimediaFile
from app.services.duplicate_review import exact_indexed_condition
from app.services.racing_vision import LocalReader, analyze, scope


def location(app):
    if app.config.get('RACING_PROGRESS_PATH'):
        return Path(app.config['RACING_PROGRESS_PATH'])
    # No tocar el registro real desde pruebas o bases alternativas en memoria.
    with app.app_context():
        filename = db.engine.url.database
    if not filename or filename == ':memory:' or app.testing:
        raise RuntimeError('Configura RACING_PROGRESS_PATH para las pruebas.')
    path = Path(filename).absolute()
    return path.with_name('dot_carreras.sqlite' if path.name == 'multimedia.db'
                          else path.stem + '_dot_carreras.sqlite')



def folder_rules(path):
    try:
        return json.loads(path.with_suffix('.folders.json').read_text(encoding='utf8'))
    except FileNotFoundError:
        return {'include': [], 'exclude': []}


def save_rules(path, form):
    rules = {}
    for key in ('include', 'exclude'):
        words = form.get(key, '').replace(',', '\n').splitlines()
        rules[key] = list(dict.fromkeys(w.strip().casefold() for w in words if w.strip()))
        if len(rules[key]) > 100 or any(len(w)>120 for w in rules[key]):
            raise ValueError('Admite hasta 100 expresiones por lista, de 120 caracteres cada una.')
    with tempfile.NamedTemporaryFile(dir=path.parent, mode='w', encoding='utf8', delete=False) as f:
        json.dump(rules, f, ensure_ascii=False)
    Path(f.name).replace(path.with_suffix('.folders.json'))


def blocked(folder, rules):
    text = folder.casefold()
    for word in rules['exclude']:
        if word in text:
            return 'Excluida por «' + word + '»'
    if rules['include'] and not any(word in text for word in rules['include']):
        return 'Sin coincidencia en la lista de inclusión'
    return ''


def initialize_folders(conn):
    conn.execute("""CREATE TABLE IF NOT EXISTS racing_folder_jobs(
        id INTEGER PRIMARY KEY, folder TEXT NOT NULL, last_id INTEGER DEFAULT 0,
        max_id INTEGER NOT NULL, target INTEGER NOT NULL, processed INTEGER DEFAULT 0,
        errors INTEGER DEFAULT 0, proposals INTEGER DEFAULT 0, findings INTEGER DEFAULT 0,
        state TEXT DEFAULT 'queued', message TEXT DEFAULT '')""")
    plan.upgrade(conn)


def folder_files(folder):
    file = MultimediaFile
    prefix = folder.rstrip(os.sep) + os.sep
    return db.session.query(file.id, file.path, file.sha256).filter(
        exact_indexed_condition(), file.media_type == 'image',
        (file.folder_path == folder) | file.folder_path.startswith(prefix, autoescape=True))


def enqueue_folder(conn, folder, ordering='folder'):
    if ordering not in plan.ORDERS:
        raise ValueError('Orden desconocido.')
    from sqlalchemy import func
    if not folder or not Path(folder).is_absolute() or str(Path(folder)) != folder or '..' in Path(folder).parts:
        raise ValueError('Selecciona una ruta del inventario.')
    target, maximum = folder_files(folder).with_entities(
        func.count(), func.max(MultimediaFile.id)).one()
    if not target:
        raise ValueError('La carpeta no contiene imágenes indexadas con SHA-256.')
    with conn:
        conn.execute('BEGIN IMMEDIATE')
        existing = conn.execute("""SELECT id FROM racing_folder_jobs
            WHERE folder=? AND state IN ('queued','running','omitted')""", (folder,)).fetchone()
        if existing:
            if conn.execute('SELECT ordering FROM racing_folder_jobs WHERE id=?', (existing[0],)).fetchone()[0] != ordering:
                raise ValueError('Esta carpeta ya tiene un análisis activo con otro orden.')
            return existing[0]
        return conn.execute("""INSERT INTO racing_folder_jobs(folder,max_id,target,ordering)
            VALUES(?,?,?,?)""", (folder, maximum, target, ordering)).lastrowid


def folder_batch(conn, job, limit):
    if job['ordering'].startswith('review_'):
        # El plan ya contiene solo las fotos elegidas, nunca ampliar al árbol.
        return plan.pending(conn, job['id'], limit)
    if job['ordering'] == 'coverage':
        # El lote anterior pudo completar fotos mientras se preparaba la recuperación.
        with conn:
            skipped = conn.execute("""UPDATE racing_folder_files SET state='done'
                WHERE job_id=? AND state='pending' AND EXISTS (
                SELECT 1 FROM dot_progress p WHERE p.sha256=racing_folder_files.sha256
                AND p.result!='reanalysis')""", (job['id'],)).rowcount
            conn.execute('UPDATE racing_folder_jobs SET processed=processed+? WHERE id=?',
                         (skipped, job['id']))
    else:
        plan.prepare(conn, job, folder_files(job['folder']))
    return plan.pending(conn, job['id'], limit)


def advance_folder(conn, job, ident, errors=0, proposals=0, findings=0):
    conn.execute("""UPDATE racing_folder_files SET state=?, proposals=?, findings=?
                    WHERE job_id=? AND file_id=?""",
                 ('error' if errors else 'done', proposals, findings, job['id'], ident))
    conn.execute("""UPDATE racing_folder_jobs SET last_id=?, processed=processed+1,
        errors=errors+?, proposals=proposals+?, findings=findings+? WHERE id=?""",
        (ident, errors, proposals, findings, job['id']))


def upgrade_run_results(conn):
    conn.execute("""CREATE TABLE IF NOT EXISTS racing_run_results(
        run_id INTEGER NOT NULL, path TEXT NOT NULL, sha256 TEXT NOT NULL,
        result TEXT NOT NULL, PRIMARY KEY(run_id,path,sha256))""")


def initialize(path):
    with closing(sqlite3.connect(path, timeout=10)) as conn:
        initialize_folders(conn)
        upgrade_run_results(conn)
        conn.executescript("""
        CREATE TABLE IF NOT EXISTS dot_progress(
            path TEXT, sha256 TEXT, result TEXT, processed_at TEXT DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY(path, sha256));
        CREATE INDEX IF NOT EXISTS dot_sha ON dot_progress(sha256);
        CREATE TABLE IF NOT EXISTS racing_schedule(
            id INTEGER PRIMARY KEY CHECK(id=1), enabled INTEGER DEFAULT 1,
            quantity INTEGER DEFAULT 150, minutes INTEGER DEFAULT 60,
            due INTEGER DEFAULT 0, cursor TEXT DEFAULT '', message TEXT DEFAULT '',
            available INTEGER, covered INTEGER);
        INSERT OR IGNORE INTO racing_schedule(id) VALUES(1);
        CREATE TABLE IF NOT EXISTS racing_runs(
            id INTEGER PRIMARY KEY, started INTEGER, finished INTEGER, state TEXT,
            target INTEGER, processed INTEGER DEFAULT 0, proposals INTEGER DEFAULT 0, visual INTEGER DEFAULT 0,
            findings INTEGER DEFAULT 0, errors INTEGER DEFAULT 0, current_file TEXT DEFAULT '');
        CREATE TABLE IF NOT EXISTS racing_retry(
            sha256 TEXT PRIMARY KEY, path TEXT, reason TEXT, retry_at INTEGER);
        """)


def connect(path):
    conn = sqlite3.connect(path.as_uri() + '?mode=rw', uri=True, timeout=10)
    conn.row_factory = sqlite3.Row
    return conn


@contextmanager
def exclusive(path):
    """El SO libera este bloqueo también al terminar inesperadamente Flask."""
    with open(path.with_suffix('.lock'), 'a+b') as handle:
        handle.seek(0)
        try:
            if os.name == 'nt':
                import msvcrt
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            yield False
        else:
            yield True


def schedule(conn):
    return conn.execute('SELECT * FROM racing_schedule').fetchone()


def change(path, action, quantity=None, minutes=None):
    now = int(time.time())
    with closing(connect(path)) as conn, conn:
        conn.execute('BEGIN IMMEDIATE')
        last = conn.execute('SELECT * FROM racing_runs ORDER BY id DESC LIMIT 1').fetchone()
        if action == 'save':
            if not (quantity and 1 <= quantity <= 5000 and minutes and 1 <= minutes <= 10080):
                raise ValueError('Usa de 1 a 5000 fotos y de 1 a 10080 minutos.')
            due = last['started'] + minutes * 60 if last else 0
            conn.execute('UPDATE racing_schedule SET quantity=?, minutes=?, due=?',
                         (quantity, minutes, due))
        elif action == 'mixed':
            if schedule(conn)['enabled'] or (last and last['state'] in ('running','interrupted')):
                raise ValueError('Comprueba la pausa y los trabajos interrumpidos antes de iniciar.')
            ready=conn.execute("""UPDATE racing_folder_jobs SET state='manual_ready'
                WHERE ordering='review_mixed' AND state='manual'""")
            if not ready.rowcount:
                raise ValueError('No hay reanálisis de F1 preparado.')
        elif action == 'pause':
            conn.execute("""UPDATE racing_folder_jobs SET state='manual'
                WHERE ordering='review_mixed' AND state IN ('manual_ready','running')""")
            conn.execute('UPDATE racing_schedule SET enabled=0')
        elif action in ('resume', 'now'):
            if conn.execute("SELECT 1 FROM racing_folder_jobs WHERE state='manual_ready'").fetchone():
                raise ValueError('Pausa antes el reanálisis manual.')
            if last and last['state'] == 'running':
                raise ValueError('Ya hay un lote en marcha.')
            if last and last['state'] == 'interrupted' and action != 'resume':
                raise ValueError('Reanuda explícitamente el lote interrumpido.')
            conn.execute("UPDATE racing_schedule SET enabled=1,due=?,message=''", (now,))
            if last and last['state'] == 'interrupted':
                conn.execute("UPDATE racing_runs SET state='resumed' WHERE id=?", (last['id'],))
        else:
            raise ValueError('Acción desconocida.')


def selection(app, conn, settings, now, *, preview=False, discarded=None, inventory=None):
    root = Path(app.config.get('RACING_ROOT', r'G:\Fotos\Carreras'))
    if not root.is_dir():
        raise FileNotFoundError('La carpeta de Carreras no está disponible.')
    prefix = os.path.normcase(os.path.abspath(root)) + os.sep
    seen = {r[0] for r in conn.execute('SELECT DISTINCT sha256 FROM dot_progress')}
    retry = {r[0] for r in conn.execute('SELECT sha256 FROM racing_retry WHERE retry_at>?', (now,))}
    requested = {(r[0], r[1]) for r in conn.execute(
        "SELECT path,sha256 FROM dot_progress WHERE result='reanalysis'")}
    priority = []
    groups = defaultdict(deque)
    omitted = {name.lower() for name in plan.omissions(conn)}
    eligible = set()
    rules = folder_rules(location(app))
    labels = {}
    folders = {}
    files = db.session.query(MultimediaFile.id, MultimediaFile.path, MultimediaFile.folder_path,
                             MultimediaFile.sha256).filter(
        exact_indexed_condition(), MultimediaFile.media_type == 'image',
        MultimediaFile.path.startswith(prefix, autoescape=True)).order_by(MultimediaFile.path)
    for ident, path, folder, digest in files.yield_per(1000):
        if not os.path.normcase(os.path.abspath(path)).startswith(prefix):
            continue
        if inventory is not None:
            inventory.append((ident,path,folder,digest))
        if folder not in labels:
            label = scope(folder)
            reason = blocked(folder, rules)
            if folder.lower() in omitted:
                reason = 'Omitida manualmente'
            elif not label:
                reason = 'Temporada o campeonato no reconocido, ambiguo o fuera del alcance'
            labels[folder] = None if reason else label
            if reason and discarded is not None:
                discarded[folder] = reason
        label = labels[folder]
        repeat = (path, digest) in requested
        # Solo una solicitud explícita puede recuperar una foto fuera del alcance.
        if repeat and not label and folder.lower() not in omitted and not blocked(folder, rules):
            label = (None, 'Sin categoría reconocida')
            if discarded is not None:
                discarded.pop(folder, None)
        if preview and label and (repeat or (digest not in eligible and digest not in seen)):
            row = folders.setdefault(folder, dict(folder=folder, year=label[0], category=label[1],
                                                   pending=0, waiting=0, batch=0))
            row['pending'] += 1
            row['waiting'] += int(digest in retry)
        if label and repeat and digest not in retry:
            priority.append((ident, path, digest, settings['cursor']))
        if not label or digest in eligible:
            continue
        eligible.add(digest)
        if digest not in seen and digest not in retry:
            year, category = label
            group = category if category in ('Fórmula 1', 'Fórmula 2', 'Fórmula 3', 'ELMS', 'WorldSBK') else 'Motos GP'
            groups[group, year].append((ident, path, digest))
    db.session.remove()
    if not preview:
        with conn:
            conn.execute('UPDATE racing_schedule SET available=?, covered=?',
                         (len(eligible), len(eligible & seen)))
    # Intercalar disciplinas y años, incluso cuando el lote es muy pequeño.
    rounds = defaultdict(list)
    for key in sorted(groups):
        rounds[key[0]].append(key)
    order = deque()
    while any(rounds.values()):
        for keys in rounds.values():
            if keys:
                order.append(keys.pop(0))
    if any(str(key) == settings['cursor'] for key in order):
        while str(order[0]) != settings['cursor']:
            order.rotate(-1)
        order.rotate(-1)
    batch = priority[:settings['quantity']]
    while order and len(batch) < settings['quantity']:
        key = order.popleft()
        batch.append((*groups[key].popleft(), str(key)))
        if groups[key]:
            order.append(key)
    if preview:
        if discarded is not None:
            for folder, label in labels.items():
                if label and folder not in folders:
                    discarded[folder] = 'Sin pendientes únicos (revisadas o duplicadas)'
        for index, (_, path, _, _) in enumerate(batch, 1):
            row = folders[str(Path(path).parent)]
            row.setdefault('first', index)
            row['batch'] += 1
        return sorted(folders.values(), key=lambda r: (r.get('first', len(batch)+1), r['folder'].casefold()))
    return batch


def prepare_mixed(app, items):
    """Snapshot of the unidentified tab. A stopped schedule never starts this job."""
    from app.services.racing_vision import f1_folder
    path = location(app)
    root = Path(app.config.get('RACING_ROOT', r'G:\Fotos\Carreras'))
    rules = folder_rules(path)
    with closing(connect(path)) as conn, conn:
        conn.execute('BEGIN IMMEDIATE')
        if schedule(conn)['enabled'] or conn.execute(
                "SELECT 1 FROM racing_runs WHERE state='running'").fetchone():
            raise ValueError('Pausa el Dot antes de preparar este trabajo.')
        existing = conn.execute("""SELECT id FROM racing_folder_jobs WHERE ordering='review_mixed'
                                  AND state IN ('manual','manual_ready','running')""").fetchone()
        if existing:
            return existing[0]
        omitted = {f.casefold() for f in plan.omissions(conn)}
        photos = {r['photo'].sha256:r['photo'] for r in items if not r['queued']
                  and f1_folder(r['photo'].folder_path)
                  and Path(r['photo'].path).is_relative_to(root)
                  and r['photo'].folder_path.casefold() not in omitted
                  and not blocked(r['photo'].folder_path,rules)}
        if not photos:
            raise ValueError('No quedan fotos de F1 sin identificar disponibles.')
        job = conn.execute("""INSERT INTO racing_folder_jobs(folder,max_id,target,ordering,state)
             VALUES(?,?,?,'review_mixed','manual')""",
             (str(root),max(r.id for r in photos.values()),len(photos))).lastrowid
        ordered = sorted(photos.values(),key=lambda f:(f.folder_path.casefold(),f.path.casefold()))
        conn.executemany("""INSERT INTO racing_folder_files(job_id,position,file_id,folder,path,sha256)
            VALUES(?,?,?,?,?,?)""", ((job,i,f.id,f.folder_path,f.path,f.sha256) for i,f in enumerate(ordered)))
        return job


def process(app, conn, reader_factory, job=None):
    now = int(time.time())
    with conn:
        conn.execute('BEGIN IMMEDIATE')
        current = schedule(conn)
        mixed = bool(job and job['ordering']=='review_mixed')
        if mixed:
            if current['enabled'] or not conn.execute(
                    "SELECT 1 FROM racing_folder_jobs WHERE id=? AND state='manual_ready'",(job['id'],)).fetchone():
                return
        elif not current['enabled'] or (not job and current['due'] > now):
            return
        settings = current
        run = conn.execute("""INSERT INTO racing_runs(started,state,target)
                              VALUES(?,'running',?)""", (now, settings['quantity'])).lastrowid
        if job:
            conn.execute("UPDATE racing_folder_jobs SET state='running' WHERE id=?", (job['id'],))
        else:
            conn.execute("UPDATE racing_schedule SET due=?, message=''",
                     (now + settings['minutes'] * 60,))
    state, message = 'completed', ''
    try:
        batch = (folder_batch(conn, job, settings['quantity']) if job else
                 selection(app, conn, settings, now))
        with conn:
            conn.execute('UPDATE racing_runs SET target=? WHERE id=?', (len(batch), run))
        if not batch:
            state = 'empty'
        else:
            reader = reader_factory()
            rules_path = location(app)
            for pos, (ident, path, digest, cursor) in enumerate(batch):
                active = (conn.execute("SELECT 1 FROM racing_folder_jobs WHERE id=? AND state='running'",
                                       (job['id'],)).fetchone() if mixed else schedule(conn)['enabled'])
                if not active:
                    state = 'paused'
                    break
                with conn:
                    conn.execute('BEGIN IMMEDIATE')
                    folder = str(Path(path).parent)
                    if ((not job and blocked(folder, folder_rules(rules_path))) or
                            conn.execute('SELECT 1 FROM racing_omitted_folders WHERE folder=?',
                                         (folder,)).fetchone()):
                        conn.execute('UPDATE racing_runs SET target=target-1 WHERE id=?', (run,))
                        continue
                    if job and job['ordering'].startswith('review_'):
                        from app.services.racing_reanalysis import still_selected
                        if not still_selected(conn, 'unidentified' if mixed else job['ordering'][7:], digest):
                            advance_folder(conn, job, ident)
                            conn.execute("UPDATE racing_folder_files SET state='skipped' WHERE job_id=? AND file_id=?",
                                         (job['id'],ident))
                            conn.execute('UPDATE racing_runs SET target=target-1 WHERE id=?', (run,))
                            continue
                    conn.execute('UPDATE racing_runs SET current_file=? WHERE id=?',
                                 (path, run))
                app.extensions['racing_batch_paths'] = (run, bool(job), tuple(
                    dict.fromkeys(str(Path(item[1]).parent) for item in batch[pos:])))
                try:
                    result, proposals, findings, visual = analyze(app, ident, digest, reader)
                except Exception as exc:
                    db.session.rollback()
                    app.logger.exception('Error de análisis local en el registro %s', ident)
                    with conn:
                        conn.execute('INSERT OR REPLACE INTO racing_retry VALUES(?,?,?,?)',
                                     (digest, path, str(exc)[:240], int(time.time()) + 3600))
                        conn.execute('INSERT INTO racing_run_results VALUES(?,?,?,?)',
                                     (run, path, digest, 'error'))
                        conn.execute('UPDATE racing_runs SET errors=errors+1 WHERE id=?', (run,))
                        if job:
                            advance_folder(conn, job, ident, errors=1)
                        else:
                            conn.execute('UPDATE racing_schedule SET cursor=?', (cursor,))
                    continue
                finally:
                    db.session.remove()
                with conn:
                    conn.execute('INSERT INTO racing_run_results VALUES(?,?,?,?)',
                                 (run, path, digest, result))
                    new = conn.execute('INSERT OR IGNORE INTO dot_progress(path,sha256,result) VALUES(?,?,?)',
                                       (path, digest, result)).rowcount
                    if not new:
                        conn.execute("""UPDATE dot_progress SET result=?, processed_at=CURRENT_TIMESTAMP
                                        WHERE path=? AND sha256=? AND (result='reanalysis' OR (? AND result='unidentified'))""",
                                     (result, path, digest, bool(job)))
                    conn.execute('DELETE FROM racing_retry WHERE sha256=?', (digest,))
                    if job:
                        advance_folder(conn, job, ident, proposals=proposals, findings=findings)
                    else:
                        conn.execute('UPDATE racing_schedule SET cursor=?, covered=covered+?', (cursor,new))
                    conn.execute("""UPDATE racing_runs SET processed=processed+1,
                                    proposals=proposals+?, findings=findings+?, visual=visual+? WHERE id=?""",
                                 (proposals, findings, visual, run))
    except Exception as exc:
        app.logger.exception('No se pudo completar el lote de competición')
        state, message = 'failed', str(exc)[:240] or type(exc).__name__
    app.extensions.pop('racing_batch_paths', None)
    with conn:
        conn.execute("UPDATE racing_runs SET finished=?, state=?, current_file='' WHERE id=?",
                     (int(time.time()), state, run))
        if job:
            status = 'queued'
            if state == 'failed':
                status = 'failed'
            elif not plan.pending(conn, job['id'], 1):
                remaining = conn.execute("SELECT 1 FROM racing_folder_files WHERE job_id=? AND state='pending' LIMIT 1",
                                         (job['id'],)).fetchone()
                status = 'omitted' if remaining else 'completed'
            if mixed:
                if status=='queued':
                    running=conn.execute("SELECT state FROM racing_folder_jobs WHERE id=?",(job['id'],)).fetchone()[0]
                    status='manual_ready' if state=='completed' and running=='running' else 'manual'
                elif status in ('failed','omitted'):
                    status='manual'
            conn.execute("UPDATE racing_folder_jobs SET state=?, message=? WHERE id=?",
                         (status, message, job['id']))
        conn.execute('UPDATE racing_schedule SET message=?', (message,))


def tick(app, path, reader_factory=LocalReader):
    with exclusive(path) as acquired:
        if not acquired:
            return
        with closing(connect(path)) as conn, app.app_context():
            with conn:
                stopped = conn.execute("""UPDATE racing_runs SET state='interrupted',finished=?
                                          WHERE state='running'""", (int(time.time()),))
                if stopped.rowcount:
                    conn.execute("""UPDATE racing_folder_jobs SET state=CASE WHEN ordering='review_mixed'
                                  THEN 'manual' ELSE 'queued' END WHERE state='running'""")
                    conn.execute("UPDATE racing_schedule SET enabled=0, message='Lote interrumpido. "
                                 "Reanuda para continuar con los archivos pendientes.'")
            settings = schedule(conn)
            if not settings['enabled']:
                manual=conn.execute("SELECT * FROM racing_folder_jobs WHERE state='manual_ready' AND ordering='review_mixed'").fetchone()
                if manual:
                    process(app,conn,reader_factory,manual)
                return
            job = conn.execute("SELECT * FROM racing_folder_jobs WHERE state='queued' ORDER BY id LIMIT 1").fetchone()
            if settings['enabled'] and (job or settings['due'] <= time.time()):
                process(app, conn, reader_factory, job)


def start(app):
    if app.testing or app.extensions.get('racing_scheduler'):
        return
    path = location(app)
    initialize(path)
    from app.services.racing_support import start as start_support
    start_support(app)
    wake = threading.Event()
    app.extensions['racing_scheduler'] = wake

    def supervise():
        while True:
            try:
                tick(app, path)
            except Exception:
                app.logger.exception('Error al supervisar el catálogo de competición')
            wake.wait(10)
            wake.clear()

    threading.Thread(target=supervise, daemon=True, name='racing-scheduler').start()


def snapshot(path):
    with closing(connect(path)) as conn:
        data = dict(schedule(conn))
        data['omitted'] = plan.omissions(conn)
        mixed=conn.execute("""SELECT id,state,target,processed FROM racing_folder_jobs
                 WHERE ordering='review_mixed' ORDER BY id DESC LIMIT 1""").fetchone()
        data['mixed_job']=dict(mixed) if mixed else None
        runs = [dict(r) for r in conn.execute('SELECT * FROM racing_runs ORDER BY id DESC LIMIT 10')]
        for run in runs:
            count, unknown, identified = conn.execute("""
                SELECT COUNT(*), SUM(result='unidentified'), SUM(result='pending')
                FROM racing_run_results WHERE run_id=? AND result!='error'""", (run['id'],)).fetchone()
            complete = count == run['processed'] and count > 0
            run['unknown'] = unknown if complete else None
            run['identified_pct'] = round(100*identified/count, 1) if complete else None
        failures = [dict(r) for r in conn.execute(
            'SELECT * FROM racing_retry ORDER BY retry_at DESC LIMIT 5')]
        data['retry'] = conn.execute('SELECT COUNT(*) FROM racing_retry').fetchone()[0]
        data['total'] = conn.execute('SELECT COUNT(DISTINCT sha256) FROM dot_progress').fetchone()[0]
    def local(value):
        return datetime.fromtimestamp(value).strftime('%d/%m %H:%M') if value else '—'
    for run in runs:
        current = run['current_file']
        run['folder'] = str(Path(current).parent) if current and Path(current).is_absolute() else ''
        if current:
            run['current_file'] = Path(current).name
        for key in ('started', 'finished'):
            run[key] = local(run[key])
    data['next_due'] = data['due'] <= time.time()
    data.update(runs=runs, failures=failures, next_run=local(data['due']))
    return data
