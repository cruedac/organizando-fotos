"""Plan persistente y estadísticas de los análisis de carpeta."""
from collections import defaultdict
from pathlib import Path

from app import db
from app.models.multimedia import MultimediaFile as File, MultimediaMetadata as Metadata
from app.models.racing import RaceEntry, RiderPhoto
from app.services.racing_vision import scope

ORDERS = {
    'folder': 'Carpetas de la A a la Z',
    'oldest': 'Captura más antigua primero',
    'newest': 'Captura más reciente primero',
    'championship': 'Campeonato',
    'inventory': 'Incorporación al inventario',
}


def upgrade_omissions(conn):
    conn.execute("""CREATE TABLE IF NOT EXISTS racing_omitted_folders(
        folder TEXT PRIMARY KEY COLLATE NOCASE)""")


def omissions(conn):
    return [r[0] for r in conn.execute('SELECT folder FROM racing_omitted_folders ORDER BY folder')]


def set_omitted(conn, folder, omit, *, automatic=False):
    with conn:
        conn.execute('BEGIN IMMEDIATE')
        if omit:
            if not automatic and not conn.execute('SELECT 1 FROM racing_folder_files WHERE folder=? LIMIT 1',
                                (folder,)).fetchone():
                raise ValueError('Carpeta desconocida')
            conn.execute('INSERT OR IGNORE INTO racing_omitted_folders(folder) VALUES(?)', (folder,))
        else:
            conn.execute('DELETE FROM racing_omitted_folders WHERE folder=?', (folder,))
            # No reactivar trabajos fallidos, ni cambiar la pausa global.
            conn.execute("""UPDATE racing_folder_jobs SET state='queued'
                WHERE state='omitted' AND id IN (
                    SELECT job_id FROM racing_folder_files
                    WHERE state='pending' AND folder=? COLLATE NOCASE)""", (folder,))


def upgrade(conn):
    upgrade_omissions(conn)
    if 'ordering' not in {r[1] for r in conn.execute('PRAGMA table_info(racing_folder_jobs)')}:
        conn.execute("ALTER TABLE racing_folder_jobs ADD COLUMN ordering TEXT NOT NULL DEFAULT 'folder'")
    conn.execute("""CREATE TABLE IF NOT EXISTS racing_folder_files(
        job_id INTEGER NOT NULL, position INTEGER NOT NULL, file_id INTEGER NOT NULL,
        folder TEXT NOT NULL, path TEXT NOT NULL, sha256 TEXT NOT NULL,
        state TEXT NOT NULL DEFAULT 'pending', proposals INTEGER DEFAULT 0,
        findings INTEGER DEFAULT 0, PRIMARY KEY(job_id,position), UNIQUE(job_id,file_id))""")
    conn.execute("""CREATE INDEX IF NOT EXISTS racing_pending_order
                    ON racing_folder_files(job_id,state,position)""")


def ordered_files(query, ordering):
    query = query.add_columns(File.folder_path)
    alpha = (File.folder_path.collate('NOCASE'), File.folder_path,
             File.filename.collate('NOCASE'), File.id)
    if ordering == 'inventory':
        return query.order_by(File.id)
    if ordering in ('oldest', 'newest'):
        stamp = Metadata.captured_at
        query = query.outerjoin(Metadata, (Metadata.path == File.path) &
            (Metadata.sha256 == File.sha256) & (Metadata.origin == 'embedded'))
        return query.order_by(stamp.is_(None), stamp.desc() if ordering == 'newest' else stamp, *alpha)
    rows = query.order_by(*alpha)
    if ordering == 'championship':
        labels = {}

        def championship(row):
            if row.folder_path not in labels:
                label = scope(row.folder_path)
                if not label:
                    labels[row.folder_path] = '\uffff'
                elif label[1] in ('Fórmula 1', 'Fórmula 2', 'Fórmula 3', 'ELMS', 'WorldSBK'):
                    labels[row.folder_path] = label[1].casefold()
                else:
                    labels[row.folder_path] = 'mundial de motociclismo'
            return labels[row.folder_path]
        return sorted(rows, key=championship)
    return rows


def prepare(conn, job, query):
    # El cursor antiguo solo es válido antes de crear el plan por primera vez.
    if conn.execute('SELECT 1 FROM racing_folder_files WHERE job_id=? LIMIT 1', (job['id'],)).fetchone():
        return
    rows = ordered_files(query.filter(File.id <= job['max_id']), job['ordering'])
    with conn:
        conn.executemany("""INSERT INTO racing_folder_files
            (job_id,position,file_id,folder,path,sha256,state) VALUES(?,?,?,?,?,?,?)""",
            ((job['id'], pos, ident, folder, path, digest,
              'legacy' if ident <= job['last_id'] else 'pending')
             for pos, (ident, path, digest, folder) in enumerate(rows)))
    db.session.remove()


def pending(conn, job_id, limit):
    return conn.execute("""SELECT file_id,path,sha256,NULL FROM racing_folder_files
        WHERE job_id=? AND state='pending'
        AND NOT EXISTS (SELECT 1 FROM racing_omitted_folders o WHERE o.folder=racing_folder_files.folder)
        ORDER BY position LIMIT ?""", (job_id, limit)).fetchall()


def progress(conn, job):
    rows = conn.execute("""SELECT folder, COUNT(*) total, SUM(state!='pending') done,
        SUM(state='error') errors, SUM(state='skipped') skipped, SUM(state='legacy') legacy, SUM(proposals) proposals,
        SUM(findings) findings, MIN(CASE WHEN state='pending' THEN position END) next_pos
        FROM racing_folder_files WHERE job_id=? GROUP BY folder ORDER BY MIN(position)""",
        (job['id'],)).fetchall()
    # Contar personas distintas, incluso tras una revisión manual del catálogo.
    riders = defaultdict(set)
    if rows:
        matches = defaultdict(set)
        for digest, rider in db.session.query(RiderPhoto.sha256, RaceEntry.rider_id).join(
                RaceEntry, RiderPhoto.entry_id == RaceEntry.id).filter(RiderPhoto.status != 'rejected'):
            matches[digest].add(rider)
        for folder, digest in conn.execute("""SELECT folder,sha256 FROM racing_folder_files
                WHERE job_id=? AND state IN ('done','legacy')""", (job['id'],)):
            riders[folder].update(matches.get(digest, ()))
    omitted = {name.lower() for name in omissions(conn)}
    first = pending(conn, job['id'], 1)
    result = []
    for row in rows:
        name = str(Path(row['folder']).relative_to(job['folder']))
        result.append(dict(row, omitted=row['folder'].lower() in omitted, name=name if name != '.' else 'Carpeta raíz',
                           riders=len(riders[row['folder']])))
    return result, first[0][1] if first else None
