"""Movimientos locales por lote. El diario se confirma antes del primer cambio físico."""
import hashlib
import json
import os
import re
import sqlite3
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

from app.services import racing_scheduler as jobs
from app.services.duplicate_review import validated_media_path, _configured_roots, _root_for_path
from app.services.multimedia_indexer import normalize_path


def install(c):
    c.execute("""CREATE TABLE IF NOT EXISTS photo_move_log(
        id INTEGER PRIMARY KEY, created TEXT DEFAULT CURRENT_TIMESTAMP,
        state TEXT NOT NULL, payload TEXT NOT NULL, queued INTEGER)""")


def require(ok, message):
    if not ok:
        raise ValueError(message)


def directory(config, path):
    p = Path(path)
    roots = _configured_roots(config)
    require(p.is_absolute() and '..' not in p.parts and
            (not roots or _root_for_path(str(p),roots)[0]), 'Ruta no autorizada.')
    for part in (p, *p.parents):
        require(not part.is_symlink() and not part.is_junction(), 'No se admiten enlaces ni uniones.')
    require(p.is_dir() and p.resolve(strict=True)==p, 'Carpeta no disponible.')
    return p


def check(config, name, item):
    p = validated_media_path(config, SimpleNamespace(path=name, size_bytes=item['size_bytes'],
                                                     mtime_ns=item['mtime_ns']))
    st = p.stat()
    require(st.st_nlink==1 and st.st_ino==item['inode'], 'Ha cambiado el archivo original.')
    with p.open('rb') as stream:
        require(hashlib.file_digest(stream,'sha256').hexdigest()==item['sha256'],
                'El contenido ha cambiado. Actualiza el inventario.')
    return p


def folder(c, ident):
    row = c.execute("""SELECT f.*,r.root_path,r.candidate_generation FROM multimedia_folder f
        JOIN multimedia_root r ON f.root_id=r.id AND f.discovery_generation=r.active_generation
        WHERE f.id=?""",(ident,)).fetchone()
    require(row and row['candidate_generation'] is None, 'Carpeta no disponible o descubrimiento en curso.')
    return dict(row)


def plan(c, config, form):
    src = folder(c, form.get('source'))
    dst = folder(c, form.get('target'))
    require(src['root_id']==dst['root_id'], 'Elige una carpeta de la misma raíz.')
    parent = directory(config,dst['path'])
    source = directory(config,src['path'])
    root = Path(src['root_path'])
    require(source.is_relative_to(root) and parent.is_relative_to(root) and
            parent.stat().st_dev==source.stat().st_dev, 'Las carpetas deben compartir raíz y volumen.')
    child = form.get('child','').strip()
    require(not child or (re.fullmatch(r'[^<>:"/\\|?*\x00-\x1f]{1,150}',child)
            and not child.endswith('.') and not Path(child).is_reserved()), 'Nombre de subcarpeta no válido.')
    dest = parent/child if child else parent
    require(not child or not os.path.lexists(dest), 'La subcarpeta ya existe. Selecciónala como destino.')
    keys = form.getlist('selected')
    require((form.get('action')=='create') == (not keys), 'Acción incompatible con la selección.')
    require(0<len(keys)<=100 or (child and not keys and form.get('action')=='create'),
            'Selecciona entre 1 y 100 imágenes.')
    names = {os.path.normcase(p.name):p.name for p in source.iterdir()}
    items = []
    for key in dict.fromkeys(keys):
        ident, _, digest = key.partition(':')
        row = c.execute("""SELECT id,path,sha256,size_bytes,mtime_ns FROM multimedia_file
          WHERE id=? AND sha256=? AND status='indexed' AND media_type='image' AND folder_path=?""",
          (ident,digest,str(source))).fetchone()
        require(row and re.fullmatch('[a-f0-9]{64}',digest), 'Ha cambiado la selección.')
        item = dict(row)
        old = Path(item['path'])
        require(old.parent==source, 'Ruta incoherente.')
        item['name'] = names.get(os.path.normcase(old.name))
        require(item['name'], 'No se encuentra el archivo original.')
        item['inode'] = old.stat().st_ino
        check(config,str(old),item)
        require(not any(p.exists() for p in (old.with_suffix('.xmp'),Path(str(old)+'.xmp'))),
                'Foto con XMP asociado. No se separará de su archivo auxiliar.')
        item['new'] = normalize_path(dest/old.name)
        require(not os.path.lexists(item['new']), 'Ya existe '+old.name+' en el destino.')
        items.append(item)
    return dict(src=src,dst=dst,child=child,dest=normalize_path(dest),items=items,
                retry=bool(items and form.get('retry')))


def create_folder(c, data):
    d = data['dst']
    if not data['child']:
        return d['id']
    path = Path(data['dest'])
    ident = c.execute("""INSERT INTO multimedia_folder(root_id,parent_id,path,relative_path,name,
        direct_file_count,direct_media_file_count,direct_subfolder_count,discovery_status,
        discovery_generation,error_count,updated_at)
        VALUES(?,?,?,?,?,0,0,0,'completed',?,0,CURRENT_TIMESTAMP)""",
        (d['root_id'],d['id'],str(path),path.relative_to(d['root_path']).as_posix(),
         data['child'],d['discovery_generation'])).lastrowid
    c.execute('UPDATE multimedia_folder SET direct_subfolder_count=direct_subfolder_count+1 WHERE id=?',(d['id'],))
    return ident


def update(c, item, old, new, data, target):
    digest = item['sha256']
    dest = str(Path(new).parent)
    args = (new,old,digest)
    require(not c.execute("SELECT 1 FROM multimedia_metadata WHERE path=? OR (path=? AND sidecar_path IS NOT NULL)",
                          (new,old)).fetchone(), 'Hay metadatos asociados que entrarían en conflicto.')
    require(not c.execute("""SELECT 1 FROM dot.racing_folder_files f JOIN dot.racing_folder_jobs j
        ON j.id=f.job_id WHERE f.file_id=? AND f.state='pending' AND j.state IN ('queued','running','omitted')""",
        (item['id'],)).fetchone(), 'Hay fotos pendientes en otro trabajo del Dot.')
    require(c.execute("""UPDATE multimedia_file SET path=?,folder_path=? WHERE path=? AND id=?
              AND sha256=? AND status='indexed'""",(new,dest,old,item['id'],digest)).rowcount==1,
            'El inventario ha cambiado.')
    c.execute('UPDATE multimedia_metadata SET path=? WHERE path=?',(new,old))
    src = data['src']
    row = c.execute("""SELECT id,folder_id FROM multimedia_discovered_file
            WHERE root_id=? AND discovery_generation=? AND path=?""",
            (src['root_id'],src['discovery_generation'],old)).fetchone()
    require(row, 'El manifiesto activo no contiene esta foto. Actualiza el inventario.')
    c.execute("""UPDATE multimedia_discovered_file SET folder_id=?,path=?,relative_path=?,
        updated_at=CURRENT_TIMESTAMP WHERE id=?""",
        (target,new,Path(new).with_name(item['name']).relative_to(src['root_path']).as_posix(),row['id']))
    for delta, ident in [(-1,row['folder_id']),(1,target)]:
        c.execute("""UPDATE multimedia_folder SET direct_file_count=direct_file_count+?,
          direct_media_file_count=direct_media_file_count+?,updated_at=CURRENT_TIMESTAMP WHERE id=?""",
          (delta,delta,ident))
    for table in ('dot_progress','racing_retry','racing_run_results'):
        c.execute(f'UPDATE dot.{table} SET path=? WHERE path=? AND sha256=?',args)


def rename(config,item,old,new):
    check(config,old,item)
    directory(config,str(Path(new).parent))
    require(os.name=='nt', 'Se requiere el movimiento sin reemplazo de Windows.')
    # Windows rechaza un destino existente incluso si aparece tras la comprobación.
    os.rename(old,Path(new).with_name(item['name']))
    check(config,new,item)

def busy(c):
    require(not c.execute('SELECT 1 FROM multimedia_operation_lock LIMIT 1').fetchone(),
            'Hay operaciones activas sobre el inventario.')
    require(not c.execute("SELECT 1 FROM dot.racing_runs WHERE state='running'").fetchone(),
            'Hay un lote activo. Espera o pausa el Dot entre fotos.')


def transfer(config, main, dot, form):
    action = form.get('action')
    require(action in ('move','create','undo','recover'), 'Acción desconocida.')
    with jobs.exclusive(dot) as dot_ok, jobs.exclusive(main.with_suffix('.quality.sqlite')) as quality_ok:
        require(dot_ok and quality_ok, 'El Dot o el análisis de calidad está trabajando.')
        with closing(sqlite3.connect(main.as_uri()+'?mode=rw',uri=True,timeout=8)) as c:
            c.row_factory = sqlite3.Row
            c.execute('PRAGMA foreign_keys=ON')
            c.execute('ATTACH DATABASE ? AS dot',(dot.as_uri()+'?mode=rw',))
            c.execute('BEGIN IMMEDIATE')
            busy(c)
            pending = c.execute("SELECT * FROM photo_move_log WHERE state IN ('moving','undoing')").fetchone()
            if action=='recover':
                require(pending and str(pending['id'])==form.get('id'), 'No hay recuperación pendiente.')
                data = json.loads(pending['payload'])
                reverse = pending['state']=='undoing'
                for item in reversed(data['items']):
                    old,new = item['path'],item['new']
                    if reverse:
                        old,new = new,old
                    if os.path.lexists(old):
                        check(config,old,item)
                    else:
                        rename(config,item,new,old)
                c.execute('UPDATE photo_move_log SET state=? WHERE id=?',
                          ('done' if reverse else 'restored',pending['id']))
                c.commit()
                return 'Rutas anteriores restauradas. Las carpetas creadas se conservan.'
            require(not pending, 'Recupera primero el movimiento interrumpido.')
            reverse = action=='undo'
            if reverse:
                last = c.execute("SELECT * FROM photo_move_log WHERE state='done' ORDER BY id DESC LIMIT 1").fetchone()
                require(last and str(last['id'])==form.get('id'), 'El último movimiento ha cambiado.')
                data = json.loads(last['payload'])
                ident = last['id']
                if last['queued']:
                    queued=c.execute('SELECT state,processed FROM dot.racing_folder_jobs WHERE id=?',(last['queued'],)).fetchone()
                    if queued and queued['state']=='queued' and not queued['processed']:
                        raise ValueError('Hay un reanálisis pendiente. Completa ese trabajo antes de deshacer.')
                for item in data['items']:
                    check(config,item['new'],item)
                    require(not os.path.lexists(item['path']), 'La ruta anterior está ocupada.')
            else:
                data = plan(c,config,form)
                ident = None
            # Ensayar todos los cambios SQL antes de tocar los originales.
            def prepare():
                busy(c)
                for key in ('src','dst'):
                    d = data[key]
                    require(folder(c,d['id'])['discovery_generation']==d['discovery_generation'],
                            'Cambió la generación de inventario.')
                target = data['src']['id'] if reverse else create_folder(c,data)
                for item in data['items']:
                    a,b = item['path'],item['new']
                    update(c,item,b if reverse else a,a if reverse else b,data,target)
                if data['retry'] and not reverse:
                    require(not c.execute('SELECT 1 FROM dot.racing_omitted_folders WHERE folder=?',
                                          (data['dest'],)).fetchone(),'Destino omitido por el Dot.')
                    job=c.execute("""INSERT INTO dot.racing_folder_jobs(folder,max_id,target,ordering)
                        VALUES(?,?,?,'review_all')""",(data['dest'],max(x['id'] for x in data['items']),
                                                       len(data['items']))).lastrowid
                    c.executemany("""INSERT INTO dot.racing_folder_files(job_id,position,file_id,folder,path,sha256)
                        VALUES(?,?,?,?,?,?)""",((job,i,x['id'],data['dest'],x['new'],x['sha256'])
                                               for i,x in enumerate(data['items'])))
                    return job
            c.execute('SAVEPOINT preview')
            prepare()
            c.execute('ROLLBACK TO preview')
            c.execute('RELEASE preview')
            if reverse:
                c.execute("UPDATE photo_move_log SET state='undoing' WHERE id=?",(ident,))
            else:
                ident=c.execute("INSERT INTO photo_move_log(state,payload) VALUES('moving',?)",
                                (json.dumps(data),)).lastrowid
            c.commit()
            c.execute('BEGIN IMMEDIATE')
            job=prepare()
            if data['child'] and not reverse:
                directory(config,data['dst']['path']).joinpath(data['child']).mkdir()
            for item in data['items']:
                a,b=item['path'],item['new']
                rename(config,item,b if reverse else a,a if reverse else b)
            state='undone' if reverse else 'done' if data['items'] else 'created'
            c.execute('UPDATE photo_move_log SET state=?,queued=coalesce(?,queued) WHERE id=?',
                      (state,job,ident))
            c.commit()
            return ('Carpeta creada.' if not data['items'] else
                    f"{len(data['items'])} fotos {'restauradas' if reverse else 'movidas'} y verificadas." +
                    (f' Reanálisis en cola #{job}.' if job else ''))
