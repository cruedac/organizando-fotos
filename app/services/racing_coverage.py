"""Cobertura por contenido y planificación de recuperaciones por carpeta exacta."""
import os
from collections import Counter
from pathlib import Path

from app import db
from app.models.racing import RiderPhoto
from app.services import racing_scheduler as jobs
from app.services.duplicate_review import _configured_roots, _root_for_path


def report(app, conn, only=None, inventory=None):
    root = os.path.normcase(os.path.abspath(app.config.get('RACING_ROOT', r'G:\Fotos\Carreras'))) + os.sep
    roots = _configured_roots(app.config)
    rules = jobs.folder_rules(jobs.location(app))
    omit = {s.casefold() for s in jobs.plan.omissions(conn)}
    manual = {r[0] for r in conn.execute('SELECT DISTINCT folder FROM racing_folder_files')}
    done = {r[0] for r in conn.execute("SELECT sha256 FROM dot_progress WHERE result!='reanalysis'")}
    repeats = {r[0] for r in conn.execute("SELECT sha256 FROM dot_progress WHERE result='reanalysis'")}
    retry = dict(conn.execute('SELECT sha256,reason FROM racing_retry'))
    confirmed = {r[0] for r in db.session.query(RiderPhoto.sha256).filter_by(status='confirmed')}
    file = jobs.MultimediaFile
    query = db.session.query(file.folder_path, file.id, file.path, file.sha256,
                             jobs.exact_indexed_condition()).filter(file.media_type=='image')
    if only:
        query = query.filter(file.folder_path == only)
    else:
        query = query.filter(file.path.startswith(root, autoescape=True) | file.folder_path.in_(manual))
    rows = {}
    seen = set()
    totals = Counter()
    candidates = []
    for folder, ident, path, digest, valid in query.order_by(file.path).yield_per(1000):
        auto = os.path.normcase(os.path.abspath(path)).startswith(root)
        if not auto and folder not in manual:
            continue
        if folder not in rows:
            reason = jobs.blocked(folder, rules)
            if auto and not jobs.scope(folder):
                reason = 'Fuera del alcance automático'
            if not auto:
                reason = 'Solo trabajo manual'
            if folder.casefold() in omit:
                reason = 'Omitida'
            if roots and not _root_for_path(path, roots)[0]:
                reason = 'Ubicación no autorizada'
            rows[folder] = dict(folder=folder, reason=reason, counts=Counter(), errors=Counter(), hashes=set())
        row = rows[folder]
        counts = row['counts']
        counts['files'] += 1
        if not valid:
            counts['invalid'] += 1
            continue
        if digest in row['hashes']:
            continue
        row['hashes'].add(digest)
        if inventory is not None:
            inventory.append((ident,path,folder,digest))
        status = ('done' if digest in done else 'error' if digest in retry else
                  'repeat' if digest in repeats else 'new')
        if status == 'error':
            row['errors'][retry[digest]] += 1
        metrics = Counter(total=1, confirmed=int(digest in confirmed))
        metrics[status] += 1
        counts.update(metrics)
        if not row['reason'] and digest not in seen:
            totals.update(metrics)
            seen.add(digest)
        if only and (not row['reason'] or (not auto and row['reason']=='Solo trabajo manual' and status=='error')):
            candidates.append((status, ident, path, digest))
    for counts in [totals]+[r['counts'] for r in rows.values()]:
        counts['attempted'] = counts['total'] - counts['new']
        counts['coverage'] = round(100*counts['attempted']/counts['total'],2) if counts['total'] else 0
    return totals, list(rows.values()), candidates


def enqueue(app, conn, folder, action):
    if not folder or action not in ('error','new'):
        raise ValueError('Selecciona una carpeta y una acción.')
    _, _, candidates = report(app, conn, folder)
    with conn:
        conn.execute('BEGIN IMMEDIATE')
        if conn.execute("SELECT 1 FROM racing_folder_jobs WHERE folder=? AND state IN ('queued','running','omitted')",
                        (folder,)).fetchone():
            raise ValueError('La carpeta ya tiene un trabajo activo.')
        busy = {r[0] for r in conn.execute("SELECT sha256 FROM racing_folder_files WHERE state='pending'")}
        busy.update(r[0] for r in conn.execute('SELECT sha256 FROM dot_progress'))
        retries = {r[0] for r in conn.execute('SELECT sha256 FROM racing_retry')}
        files = [(i,p,h) for status,i,p,h in candidates if status==action and h not in busy
                 and (h in retries)==(action=='error')]
        if not files:
            raise ValueError('No quedan fotos disponibles para esta acción. Comprueba los filtros y la cola.')
        job = conn.execute("""INSERT INTO racing_folder_jobs(folder,max_id,target,ordering)
                              VALUES(?,?,?,'coverage')""",(folder,max(i for i,_,_ in files),len(files))).lastrowid
        conn.executemany("""INSERT INTO racing_folder_files(job_id,position,file_id,folder,path,sha256,state)
                            VALUES(?,?,?,?,?,?,'pending')""",
                         ((job,n,i,folder,p,h) for n,(i,p,h) in enumerate(files)))
    return job
