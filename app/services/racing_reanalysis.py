"""Selección por contenido para reanálisis manual de carpetas descartadas."""
from collections import Counter, defaultdict
from hashlib import sha256
from pathlib import Path

from app import db
from app.models.racing import RiderPhoto
from app.models.racing_finding import RaceFinding
from app.services.racing_sync import linked_findings
from app.services.duplicate_review import _configured_roots, _root_for_path

MODES = {
    'unidentified': 'Solo sin identificar',
    'finding': 'Solo hallazgos sin piloto',
    'error': 'Solo errores pendientes',
    'unconfirmed': 'Todas excepto las confirmadas',
    'all': 'Todas las fotografías',
}


def classify(conn):
    confirmed = set()
    pilots = set()
    proposed = set()
    for digest, status in db.session.query(RiderPhoto.sha256, RiderPhoto.status):
        pilots.add(digest)
        if status != 'rejected':
            proposed.add(digest)
        if status == 'confirmed':
            confirmed.add(digest)
    findings = set()
    extra = {}
    linked_findings(additional=extra)
    additional = set()
    named = set()
    for ident, digest, driver, status in db.session.query(RaceFinding.id, RaceFinding.sha256, RaceFinding.driver, RaceFinding.status):
        if ident in extra and not driver:
            additional.add(digest)
        findings.add(digest)
        if driver and driver.strip() and status != 'rejected':
            named.add(digest)
            if status == 'confirmed':
                confirmed.add(digest)
    unknown = {r[0] for r in conn.execute("SELECT sha256 FROM dot_progress WHERE result='unidentified'")}
    return dict(confirmed=confirmed, unidentified=unknown-pilots-findings,
                finding=(findings-named-proposed) | additional, error={r[0] for r in conn.execute('SELECT sha256 FROM racing_retry')})


def describe(app, conn, discarded, inventory):
    flags = classify(conn)
    roots = _configured_roots(app.config)
    active = {r[0].casefold() for r in conn.execute(
        "SELECT folder FROM racing_folder_jobs WHERE state IN ('queued','running','omitted')")}
    rows = {}
    seen = set()
    for ident, path, folder, digest in inventory:
        duplicate = digest in seen
        seen.add(digest)
        if folder not in discarded:
            continue
        if folder not in rows:
            reason = discarded[folder]
            lock = ''
            if reason == 'Omitida manualmente':
                lock = 'Desmarca la omisión primero'
            elif folder.casefold() in active:
                lock = 'Trabajo en cola o activo'
            elif roots and not _root_for_path(path, roots)[0]:
                lock = 'Ubicación no autorizada'
            rows[folder] = dict(folder=folder, reason=reason, lock=lock, counts=Counter())
        counts = rows[folder]['counts']
        counts['total'] += 1
        counts['duplicates'] += int(duplicate)
        for key, group in flags.items():
            counts[key] += int(digest in group)
    return rows, flags


def prepare(conn, inventory, rows, flags, selected, mode):
    if (mode not in MODES and not (mode=='new' and mode in flags)) or not selected or any(f not in rows or rows[f]['lock'] for f in selected):
        raise ValueError('Selección no disponible. Actualiza la lista y revisa las rutas.')
    busy = {r[0] for r in conn.execute("""SELECT f.sha256 FROM racing_folder_files f
        JOIN racing_folder_jobs j ON j.id=f.job_id WHERE f.state='pending'
        AND j.state IN ('queued','running','omitted')""")}
    busy.update(r[0] for r in conn.execute("SELECT sha256 FROM dot_progress WHERE result='reanalysis'"))
    plans = defaultdict(list)
    for ident, path, folder, digest in inventory:
        if folder not in selected or digest in busy or str(Path(path).parent) != folder:
            continue
        if mode == 'unconfirmed' and digest in flags['confirmed']:
            continue
        if mode in flags and digest not in flags[mode]:
            continue
        busy.add(digest)
        plans[folder].append((ident,path,digest))
    fingerprint = sha256(repr((mode, list(plans.items()))).encode()).hexdigest()
    return plans, fingerprint


def enqueue(conn, plans, mode):
    ids = []
    with conn:
        conn.execute('BEGIN IMMEDIATE')
        busy = {r[0] for r in conn.execute("""SELECT f.sha256 FROM racing_folder_files f
            JOIN racing_folder_jobs j ON j.id=f.job_id WHERE f.state='pending'
            AND j.state IN ('queued','running','omitted')""")}
        if any(h in busy for files in plans.values() for _,_,h in files):
            raise ValueError('Ya hay copias en cola. Vuelve a calcular la selección.')
        for folder, files in plans.items():
            if conn.execute("""SELECT 1 FROM racing_folder_jobs WHERE folder=?
                    AND state IN ('queued','running','omitted')
                    UNION ALL SELECT 1 FROM racing_omitted_folders WHERE folder=?""",
                    (folder,folder)).fetchone():
                raise ValueError('La cola ha cambiado. Actualiza las carpetas.')
            job = conn.execute("""INSERT INTO racing_folder_jobs(folder,max_id,target,ordering)
                VALUES(?,?,?,?)""", (folder,max(f[0] for f in files),len(files),'review_'+mode)).lastrowid
            conn.executemany("""INSERT INTO racing_folder_files
                (job_id,position,file_id,folder,path,sha256) VALUES(?,?,?,?,?,?)""",
                ((job,n,ident,folder,path,digest) for n,(ident,path,digest) in enumerate(files)))
            ids.append(job)
    return ids


def still_selected(conn, mode, digest):
    if mode == 'new':
        return not conn.execute('SELECT 1 FROM dot_progress WHERE sha256=? UNION ALL SELECT 1 FROM racing_retry WHERE sha256=? LIMIT 1',(digest,digest)).fetchone()
    if mode == 'all':
        return True
    if mode == 'error':
        return bool(conn.execute('SELECT 1 FROM racing_retry WHERE sha256=?',(digest,)).fetchone())
    try:
        riders = RiderPhoto.query.filter_by(sha256=digest)
        findings = RaceFinding.query.filter_by(sha256=digest)
        if mode == 'unidentified':
            return (not riders.first() and not findings.first() and
                    bool(conn.execute("SELECT 1 FROM dot_progress WHERE sha256=? AND result='unidentified'",
                                      (digest,)).fetchone()))
        if mode == 'finding':
            extra = {}
            linked_findings(digest, extra)
            if extra and any(f.id in extra and not f.driver for f in findings.all()):
                return True
        if riders.filter_by(status='confirmed').first():
            return False
        if mode == 'finding' and riders.filter(RiderPhoto.status != 'rejected').first():
            return False
        facts = findings.all()
        return (mode == 'unconfirmed' or (mode == 'finding' and bool(facts))) and not any(
            (f.driver or '').strip() and (f.status == 'confirmed' or
             (mode == 'finding' and f.status != 'rejected')) for f in facts)
    finally:
        db.session.remove()
