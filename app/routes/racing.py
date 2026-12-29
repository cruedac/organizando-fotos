"""Fichas, galería y revisión manual de competición."""
import re
import secrets
from pathlib import Path

from flask import (Blueprint, abort, flash, redirect, render_template, request,
                   session, url_for)
from sqlalchemy import func, literal_column
from sqlalchemy.exc import IntegrityError

from app import db
from app.services import racing_folder_plan as folder_plan, racing_reanalysis
from app.models.multimedia import MultimediaFile as File
from app.models.racing_finding import FIELDS, RaceFinding
from app.services.racing_sync import linked_findings
from app.models.racing import Classification, RaceDocument, RaceEntry, RaceEvent, Rider, RiderPhoto
from app.services.duplicate_review import exact_indexed_condition
from app.services.multimedia_indexer import normalize_path
from app.services.racing_dates import conflicts

bp = Blueprint('racing', __name__, url_prefix='/photos/competition')
TABS = {'riders': 'Pilotos', 'confirmed': 'Fotografías',
        'pending': 'Pilotos pendientes', 'rejected': 'Rechazadas'}



@bp.route('/catalog-status/', methods=['GET','POST'])
def catalog_status():
    import csv
    import io
    from contextlib import closing
    from flask import current_app, Response, jsonify
    from app.services import racing_coverage, racing_scheduler as jobs

    token = session.setdefault('racing_token', secrets.token_hex(24))
    post = request.method == 'POST'
    if post and request.form.get('token') != token:
        abort(403)
    inventory = [] if post else None
    with closing(jobs.connect(jobs.location(current_app))) as conn:
        conn.execute('BEGIN')
        _, rows, _ = racing_coverage.report(current_app, conn, inventory=inventory)
        active = {r[0].casefold() for r in conn.execute(
            "SELECT folder FROM racing_folder_jobs WHERE state IN ('queued','running','omitted')")}
        omitted = {f.casefold() for f in folder_plan.omissions(conn)}
        for row in rows:
            folder, c = row['folder'], row['counts']
            label = jobs.scope(folder)
            match = re.search(r'temporada[ _-]+(\d{4})', folder, re.I)
            row['year'] = str(label[0]) if label else (match[1] if match else 'Sin temporada')
            row['category'] = label[1] if label else 'Sin categoría reconocida'
            row['omitted'] = folder.casefold() in omitted
            row['lock'] = ('Omitida' if row['omitted'] else 'Trabajo activo' if folder.casefold() in active
                           else row['reason'] if row['reason']=='Ubicación no autorizada'
                           else 'Sin índice válido' if not c['total'] else '')
            row['state'] = ('Sin índice válido' if not c['total'] else 'Sin analizar' if not c['attempted']
                            else 'Completa' if c['done']==c['total'] and not c['invalid']
                            else 'Parcial')
            row['analysed'] = round(100*c['done']/c['total'],2) if c['total'] else None
            row['identified'] = round(100*c['confirmed']/c['total'],2) if c['total'] else None
            row['pending'] = c['total']-c['done']
        if post:
            mode = request.form.get('mode')
            selected = set(request.form.getlist('folder'))
            if mode not in ('new','all','error','unconfirmed'):
                abort(400)
            flags = racing_reanalysis.classify(conn)
            flags['new'] = {h for _,_,_,h in inventory} - {r[0] for r in conn.execute(
                'SELECT sha256 FROM dot_progress UNION SELECT sha256 FROM racing_retry')}
            try:
                plans, stamp = racing_reanalysis.prepare(conn,inventory,{r['folder']:r for r in rows},
                                                        flags,selected,mode)
                if not plans:
                    raise ValueError('No quedan fotos disponibles con ese criterio.')
                if 'stamp' not in request.form:
                    return jsonify(stamp=stamp, folders=len(plans), photos=sum(map(len,plans.values())))
                if request.form['stamp'] != stamp:
                    raise ValueError('Ha cambiado la selección. Actualiza la página.')
                conn.rollback()
                ids = racing_reanalysis.enqueue(conn,plans,mode)
            except ValueError as exc:
                return jsonify(error=str(exc)),400
            wake = current_app.extensions.get('racing_scheduler')
            if wake:
                wake.set()
            return jsonify(link=url_for('.folder_progress',id=ids[0]))
    args = {k:request.args.get(k,'') for k in ('year','category','state','q','access')}
    years = sorted({r['year'] for r in rows}, reverse=True)
    categories = sorted({r['category'] for r in rows})
    visible = [r for r in rows if all(not args[k] or args[k]==r[k] for k in ('year','category','state'))
               and args['q'].casefold() in r['folder'].casefold()
               and (not args['access'] or args['access'] in
                    ('omitted' if r['omitted'] else 'outside' if r['reason'] else 'auto',
                     'errors' if r['counts']['error'] else '', 'invalid' if r['counts']['invalid'] else ''))]
    if request.args.get('export')=='csv':
        stream = io.StringIO()
        writer = csv.writer(stream,delimiter=';')
        writer.writerow(['Carpeta','Temporada','Categoría','Estado','Programación','Archivos','Sin índice',
                         'Únicas','Analizadas','Con piloto','Pendientes','Errores','Sin intento','Análisis %','Identificación %'])
        for r in visible:
            c = r['counts']
            writer.writerow([r['folder'],r['year'],r['category'],r['state'],r['reason'] or 'Automática',
                             c['files'],c['invalid'],c['total'],c['done'],c['confirmed'],r['pending'],
                             c['error'],c['new'],*[str(r[k]).replace('.',',') if r[k]!=None else '' for k in ('analysed','identified')]])
        return Response(stream.getvalue().encode('utf-8-sig'),mimetype='text/csv',
                        headers={'Content-Disposition':'attachment; filename=estado-racing.csv'})
    return render_template('photos/racing_status.html',rows=visible,years=years,categories=categories,
                           filters=args,token=token)



@bp.get('/organize/original/<int:ident>/<digest>')
def organize_original(ident,digest):
    return _open_copies(File.query.filter_by(id=ident,sha256=digest,status='indexed',media_type='image'))


@bp.route('/organize/',methods=['GET','POST'])
def organize():
    import json
    import sqlite3
    from flask import current_app
    from app.models.multimedia import MultimediaFolder as Folder, MultimediaRoot as Root
    from app.services import photo_moves as moves
    from app.services.racing_vision import scope
    from app.services.duplicate_review import _configured_roots, _root_for_path
    token=session.setdefault('organizer_token',secrets.token_hex(24))
    main=Path(db.engine.url.database)
    dot=moves.jobs.location(current_app)
    if request.method=='POST':
        if request.form.get('token')!=token:
            abort(403)
        try:
            message=moves.transfer(current_app.config,main,dot,request.form)
            flash(message,'success')
            if current_app.extensions.get('racing_scheduler'):
                current_app.extensions['racing_scheduler'].set()
        except (OSError,ValueError,sqlite3.Error) as exc:
            flash(str(exc),'danger')
        return redirect(request.full_path)
    roots=_configured_roots(current_app.config)
    folders=Folder.query.join(Root,Root.id==Folder.root_id).filter(
        Root.active_generation==Folder.discovery_generation).order_by(Folder.path).all()
    folders=[f for f in folders if not roots or _root_for_path(f.path,roots)[0]]
    source=next((f for f in folders if f.id==request.args.get('folder',type=int)),None)
    if not source and folders:
        root=Path(current_app.config.get('RACING_ROOT',r'G:\Fotos\Carreras'))
        source=next((f for f in folders if Path(f.path)==root),folders[0])
    children={}
    for f in folders:
        children.setdefault(f.parent_id,[]).append(f)
    ancestors=set()
    by_id={f.id:f for f in folders}
    node=source
    while node and node.id not in ancestors:
        ancestors.add(node.id)
        node=by_id.get(node.parent_id)
    filters={key:request.args.get(key,'').strip() for key in ('pilot','number','category','day','status')}
    files=[]
    info={}
    total=0
    page=max(1,request.args.get('page',1,type=int))
    if source:
        query=File.query.filter(File.folder_path==source.path,File.media_type=='image',exact_indexed_condition())
        from app.models.multimedia import MultimediaMetadata as Meta
        query=query.outerjoin(Meta,(Meta.path==File.path) & (Meta.origin=='embedded') &
                              ((Meta.sha256==File.sha256) | (Meta.sha256.is_(None) &
                              (Meta.size_bytes==File.size_bytes) & (Meta.mtime_ns==File.mtime_ns))))
        if filters['day']:
            query=query.filter(func.date(Meta.captured_at)==filters['day'])
        links=db.session.query(RiderPhoto.sha256,Rider.name,RaceEntry.number,RaceEvent.category,RiderPhoto.status
            ).select_from(RiderPhoto).join(RaceEntry,RiderPhoto.entry_id==RaceEntry.id).join(
                Rider,Rider.id==RaceEntry.rider_id).join(RaceEvent,RaceEvent.id==RaceEntry.event_id)
        riders=links
        facts=RaceFinding.query
        for key,a,b in [('pilot',Rider.name,RaceFinding.driver),('number',RaceEntry.number,RaceFinding.number),
                        ('category',RaceEvent.category,RaceFinding.category)]:
            if filters[key]:
                value=filters[key]
                riders=riders.filter(a==value if key=='number' else a.contains(value,autoescape=True))
                facts=facts.filter(b==value if key=='number' else b.contains(value,autoescape=True))
        state=filters['status']
        if state in ('pending','confirmed','rejected'):
            riders=riders.filter(RiderPhoto.status==state)
            facts=facts.filter(RaceFinding.status==state)
        if state=='unknown':
            query=query.filter(~File.sha256.in_(links.with_entities(RiderPhoto.sha256)),
                               ~File.sha256.in_(db.session.query(RaceFinding.sha256)))
        if any(filters[k] for k in ('pilot','number','category')) or state not in ('','unknown'):
            match=File.sha256.in_(facts.with_entities(RaceFinding.sha256))
            if state!='finding':
                match=match | File.sha256.in_(riders.with_entities(RiderPhoto.sha256))
            query=query.filter(match)
        total=query.count()
        page=min(page,max(1,(total+47)//48))
        files=query.with_entities(File.id,File.path,File.sha256,File.filename,Meta.captured_at).order_by(
            File.filename,File.id).offset(48*(page-1)).limit(48).all()
        hashes=[f.sha256 for f in files]
        for digest,name,number,category,status in links.filter(RiderPhoto.sha256.in_(hashes)):
            info.setdefault(digest,[]).append((name,number,category,status))
        for fact in RaceFinding.query.filter(RaceFinding.sha256.in_(hashes)):
            info.setdefault(fact.sha256,[]).append((fact.driver or 'Hallazgo',fact.number,fact.category,fact.status))
    log=db.session.execute(db.text("SELECT * FROM photo_move_log ORDER BY id DESC LIMIT 20")).mappings()
    history=[dict(row,data=json.loads(row['payload'])) for row in log]
    last=db.session.execute(db.text("SELECT max(id) FROM photo_move_log WHERE state='done'")).scalar()
    return render_template('photos/organize.html',source=source,children=children,ancestors=ancestors,
        folders=[(f,scope(f.path)) for f in folders if source and f.root_id==source.root_id],
        files=files,info=info,total=total,page=page,filters=filters,history=history,last=last,token=token)

@bp.get('/statistics/')
def statistics():
    return _racing_browser(True)


@bp.get('/view/')
def gallery():
    return _racing_browser(False)


def _session_summary(filters, options):
    from app.models.racing import RaceEdition
    from app.services.racing_editions import SESSIONS
    from app.services.racing_vision import normalize
    from collections import defaultdict

    races = Classification.query.order_by(Classification.start.desc(), Classification.event).all()
    versions = defaultdict(list)
    for ed in RaceEdition.query:
        versions[ed.race_id].append(ed)
    order = [*SESSIONS.values(), 'Resultados', 'Libres', 'Práctica', 'Entrenamiento 1', 'Entrenamiento 2', 'E-Pole', 'Clasificación 1', 'Clasificación 2', 'Carrera', 'Carrera 1', 'Carrera 2', 'Sprint', 'Sprint 1', 'Sprint 2', 'Carrera principal']
    rider = dict(options['rider']).get(filters['rider'])
    groups = defaultdict(list)
    selected = request.args.get('race', type=int)
    detail = None
    photos = _document_gallery()
    for race in races:
        if filters['season'] and filters['season'] != str(race.start.year):
            continue
        if filters['category'] and filters['category'] != race.category:
            continue
        editions = versions[race.id]
        if not any(ed.source == race.source for ed in editions):
            editions.append(race)
        editions.sort(key=lambda ed: order.index(ed.label) if getattr(ed,'label',None) in order else len(order))
        people = {}
        for index, ed in enumerate(editions):
            for row in ed.participants:
                number, name, team = row[:3]
                if rider and not _same_driver(name, rider):
                    continue
                if filters['team'] and normalize(team or '') != normalize(filters['team']):
                    continue
                key = (number, normalize(name))
                person = people.setdefault(key, dict(number=number, name=name, team=team,
                                                      results={}, photos=[]))
                person['results'][index] = (row[4] if len(row)>4 else None, row[5] if len(row)>5 else None)
        if not people:
            continue
        groups[race.category].append((race, len(editions), len(people)))
        if selected == race.id:
            for person in people.values():
                person['photos'] = sorted(photos(race, person['number'], person['name']), key=lambda row: row[1])
            def position(person):
                pos = str(person['results'].get(len(editions)-1, (None,))[0])
                return int(pos) if pos.isdecimal() else 10000
            originals = dict(db.session.query(RaceDocument.source, RaceDocument.id).filter(
                RaceDocument.source.in_([ed.source for ed in editions])).all())
            for ed in editions:
                if ed.source.split('#')[0] in originals:
                    originals[ed.source]=originals[ed.source.split('#')[0]]
            detail = dict(race=race, sessions=editions, people=sorted(people.values(),key=position),
                          originals=originals)
    return sorted(groups.items()), detail


def _same_driver(name, person):
    from app.services.racing_vision import normalize
    if normalize(name)==normalize(person):
        return True
    for short, full in ((name,person),(person,name)):
        match = re.match(r'^([A-Z])\.\s*(.+)',short)
        if match and normalize(full).startswith(normalize(match[1])) and normalize(full.partition(' ')[2])==normalize(match[2]):
            return True
    return False


def _document_gallery():
    photos = db.session.query(RaceEvent, RaceEntry, Rider, RiderPhoto.status,
        func.count(func.distinct(RiderPhoto.sha256))).select_from(RaceEvent).join(
        RaceEntry, RaceEntry.event_id == RaceEvent.id).join(Rider, Rider.id == RaceEntry.rider_id).join(
        RiderPhoto, RiderPhoto.entry_id == RaceEntry.id).filter(
        RiderPhoto.status.in_(['confirmed','pending'])).group_by(RaceEntry.id, RiderPhoto.status)
    links = {}
    for event, entry, rider, status, count in photos:
        key = (event.season, event.category, event.name, event.circuit, entry.number)
        links.setdefault(key, []).append((rider.id, rider.name, status, count, event.id))

    def gallery(race, number, name):
        key = (race.start.year, race.category, race.event, race.circuit, number)
        for ident, person, status, count, event_id in links.get(key, []):
            if _same_driver(name, person):
                yield url_for('.catalog', rider=ident, season=race.start.year,
                              event_id=event_id, tab=status), status, count
    return gallery


def _racing_browser(stats):
    from collections import defaultdict
    fields = {'season': 'Temporada', 'category': 'Competición', 'rider': 'Piloto', 'team': 'Equipo'}
    columns = dict(season=RaceEvent.season, category=RaceEvent.category,
                   rider=Rider.id, team=RaceEntry.team)
    filters = {k: request.args.get(k, '') for k in fields}
    base = db.session.query(RiderPhoto.sha256, RiderPhoto.status, Rider.name,
        Rider.id.label('rider'), RaceEntry.number, RaceEntry.team, RaceEvent.season,
        RaceEvent.category, RaceEvent.name.label('event')).select_from(RiderPhoto).join(
        RaceEntry, RiderPhoto.entry_id == RaceEntry.id).join(
        Rider, Rider.id == RaceEntry.rider_id).join(RaceEvent, RaceEntry.event_id == RaceEvent.id)
    options = {}
    for key, col in columns.items():
        labels = (col, Rider.name) if key == 'rider' else (col,)
        choices = base.with_entities(*labels).filter(col.isnot(None)).distinct().order_by(
            col.desc() if key == 'season' else labels[-1])
        options[key] = [(str(row[0]),row[-1]) for row in choices if row[0]]
    for year, category in db.session.query(Classification.start, Classification.category):
        if (str(year.year), year.year) not in options['season']:
            options['season'].append((str(year.year),year.year))
        if (category,category) not in options['category']:
            options['category'].append((category,category))
    options['season'].sort(reverse=True)
    options['category'].sort()
    query = base
    for key,value in filters.items():
        if value:
            if value not in dict(options[key]):
                abort(400)
            query = query.filter(columns[key] == value)
    confirmed = query.filter(RiderPhoto.status == 'confirmed')
    groups = {}
    counts = {}
    cards = defaultdict(list)
    pages = page = 1
    if stats:
        counts = dict(query.with_entities(RiderPhoto.status,func.count(func.distinct(
            RiderPhoto.sha256))).group_by(RiderPhoto.status))
        for key,col in columns.items():
            label = Rider.name if key == 'rider' else col
            total = func.count(func.distinct(RiderPhoto.sha256))
            groups[key] = confirmed.with_entities(col,label,total).filter(
                col.isnot(None),col!='').group_by(col,label).order_by(
                col.desc() if key=='season' else total.desc(),label).all()
    else:
        photos = confirmed.with_entities(RiderPhoto.sha256).group_by(RiderPhoto.sha256)
        counts['confirmed'] = photos.count()
        pages = max(1,(counts['confirmed']+23)//24)
        page = min(pages,max(1,request.args.get('page',1,type=int)))
        hashes = [h for h, in photos.order_by(func.max(RaceEvent.season).desc(),
            RiderPhoto.sha256).offset((page-1)*24).limit(24)]
        for digest in hashes:
            cards[digest] = []
        if hashes:
            for row in confirmed.filter(RiderPhoto.sha256.in_(hashes)).order_by(Rider.name):
                cards[row.sha256].append(row)
    def link(endpoint, **changes):
        return url_for('.'+endpoint, **{k:v for k,v in dict(filters,**changes).items() if v!=''})
    summaries, detail = ([],None) if stats else _session_summary(filters,options)
    return render_template('photos/racing_browser.html', stats=stats, fields=fields,
        summaries=summaries, detail=detail,
        filters=filters, options=options, groups=groups, counts=counts, cards=cards,
        images=_page_images(list(cards)) if cards else {}, link=link, page=page, pages=pages)

def _manual_categories():
    rows = db.session.query(RaceEvent.category).union(
        db.session.query(Classification.category), db.session.query(RaceFinding.category))
    names = {name.strip().casefold(): name.strip() for name, in rows if name and name.strip()}
    for category in ('Fórmula 2', 'Fórmula 3', 'ELMS'):
        names.setdefault(category.casefold(), category)
    names.pop('todas', None)
    return sorted(names.values(), key=str.casefold)



@bp.post('/folder-omission/')
def folder_omission():
    from contextlib import closing
    from flask import current_app, jsonify
    from app.services import racing_scheduler as scheduler

    if not session.get('racing_token') or request.form.get('token') != session['racing_token']:
        abort(403)
    folder = request.form.get('folder')
    value = request.form.get('omit')
    if not folder or value not in ('0', '1'):
        abort(400)
    with closing(scheduler.connect(scheduler.location(current_app))) as conn:
        try:
            automatic = value == '1' and request.form.get('automatic') == '1'
            if automatic:
                from app.services.racing_vision import scope
                root = Path(current_app.config.get('RACING_ROOT', r'G:\Fotos\Carreras')).resolve()
                if not Path(folder).resolve().is_relative_to(root) or not scope(folder):
                    abort(400)
                if not db.session.query(File.id).filter(exact_indexed_condition(),
                        File.media_type == 'image', File.folder_path == folder).first():
                    abort(400)
            folder_plan.set_omitted(conn, folder, value == '1', automatic=automatic)
        except ValueError:
            abort(400)
    wake = current_app.extensions.get('racing_scheduler')
    if wake:
        wake.set()
    return jsonify(omitted=value == '1')


@bp.get('/folder-progress/')
def folder_progress():
    from contextlib import closing
    from flask import current_app
    from app.services import racing_scheduler as scheduler

    with closing(scheduler.connect(scheduler.location(current_app))) as conn:
        jobs = conn.execute("""SELECT * FROM racing_folder_jobs ORDER BY
            CASE state WHEN 'running' THEN 0 WHEN 'queued' THEN 1 ELSE 2 END,
            CASE WHEN state='queued' THEN id ELSE -id END""").fetchall()
        ident = request.args.get('id', type=int)
        job = next((j for j in jobs if ident is None or j['id'] == ident), None)
        if ident is not None and not job:
            abort(404)
        rows, current = folder_plan.progress(conn, job) if job else ([], None)
        enabled = scheduler.schedule(conn)['enabled']
    return render_template('photos/racing_progress.html', jobs=jobs, job=job, rows=rows,
        token=session.setdefault('racing_token', secrets.token_hex(24)),
        enabled=enabled, current=current, current_folder=str(Path(current).parent) if current else None,
        orders=dict(folder_plan.ORDERS, review_mixed='F1 y categorías de apoyo · Sin identificar', coverage='Auditoría de cobertura', review_new='Sin intento registrado',
                    **{'review_'+k:v for k,v in racing_reanalysis.MODES.items()}), states={'manual':'Preparado · En pausa','manual_ready':'Inicio manual','queued': 'En cola', 'running': 'En curso',
        'completed': 'Finalizado', 'omitted': 'Con carpetas omitidas', 'failed': 'Error'})


@bp.route('/folder-analysis/', methods=['GET', 'POST'])
def folder_analysis():
    from contextlib import closing
    from flask import current_app, jsonify
    from app.services import racing_scheduler as jobs

    if request.method == 'POST':
        if not session.get('racing_token') or request.form.get('token') != session['racing_token']:
            abort(403)
        if request.form.get('category') != 'Todas':
            abort(400)
    with closing(jobs.connect(jobs.location(current_app))) as conn:
        ident = request.args.get('id', type=int)
        if request.method == 'POST':
            try:
                ident = jobs.enqueue_folder(conn, request.form.get('folder', ''),
                                             request.form.get('ordering', 'folder'))
            except ValueError as exc:
                return jsonify(error=str(exc)), 400
            wake = current_app.extensions.get('racing_scheduler')
            if wake:
                wake.set()
        row = conn.execute("""SELECT * FROM racing_folder_jobs
            WHERE ? IS NULL OR id=? ORDER BY id DESC LIMIT 1""", (ident, ident)).fetchone()
        response = jsonify(job=dict(row) if row else None, enabled=bool(jobs.schedule(conn)['enabled']))
        response.cache_control.no_store = True
        return response


@bp.get('/manual-options/')
def manual_options():
    from flask import jsonify
    from app.services.racing_vision import scope
    folder = request.args.get('folder')
    if folder is None:
        query = db.session.query(File.folder_path).filter(
            File.status == 'indexed', File.media_type == 'image').distinct().order_by(File.folder_path)
        folders = [name for name, in query if name]
        labels = {label[1] for name in folders if (label := scope(name))}
        labels.discard('Mundial de motociclismo')
        if any('motogp' in re.sub(r'[\s_-]', '', name.lower()) for name in folders):
            labels.add('MotoGP')
        parents = {str(parent) for name in folders for parent in Path(name).parents
                   if parent != parent.parent}
        folders = sorted(set(folders) | parents, key=str.casefold)
        response = jsonify(folders=folders, categories=sorted(labels))
    else:
        query = db.session.query(File.id, File.filename, File.path, File.sha256).filter(
            File.folder_path == folder, File.media_type == 'image', exact_indexed_condition()
        ).order_by(File.filename, File.path)
        response = jsonify(photos=[dict(id=i, filename=name, path=path, digest=digest)
                                   for i, name, path, digest in query])
    response.cache_control.no_store = True
    return response


def _resolve_category(year, number, name, event, circuit, folder):
    from app.services.racing_vision import normalize, scope
    from datetime import date
    # Buscar en todas las inscripciones sin crear una categoría ficticia ni duplicar propuestas.
    matches = set()
    exact = set()
    def consider(category, race, track, pilot):
        if normalize(pilot) == normalize(name):
            matches.add(category)
            if normalize(event) == normalize(race) and normalize(circuit) == normalize(track):
                exact.add(category)

    entries = db.session.query(RaceEvent.category, RaceEvent.name, RaceEvent.circuit, Rider.name
        ).select_from(RaceEntry).join(RaceEvent, RaceEntry.event_id == RaceEvent.id
        ).join(Rider, Rider.id == RaceEntry.rider_id).filter(
            RaceEvent.season == year, RaceEntry.number == number)
    for row in entries:
        consider(*row)
    for race in Classification.query.filter(Classification.start.between(date(year, 1, 1), date(year, 12, 31))):
        for n, pilot, *_ in race.participants:
            if n == number:
                consider(race.category, race.event, race.circuit, pilot)
    choices = exact or matches
    label = scope(folder) if folder else None
    if label and label[0] == year and label[1] != 'Mundial de motociclismo':
        if choices and label[1] not in choices:
            raise ValueError('La carpeta y la inscripción indican categorías distintas. Elige la categoría.')
        return label[1]
    if len(choices) == 1:
        return next(iter(choices))
    if choices:
        raise ValueError('Hay varias categorías posibles. Elige una entre ' + ', '.join(sorted(choices)) + '.')
    raise ValueError('No se encontró una categoría inequívoca. Selecciona una en el desplegable.')


def propose():
    def field(key):
        return request.form.get(key, '').strip()

    path = field('path').strip('"')
    photo = File.query.filter(File.path.in_([path, normalize_path(Path(path))]),
                              exact_indexed_condition(), File.media_type == 'image').first()
    if not photo:
        raise ValueError('Comprueba la ruta. La foto debe estar inventariada con SHA-256.')
    if 'folder' in request.form and request.form['folder'] != photo.folder_path:
        raise ValueError('La imagen no pertenece a la carpeta seleccionada.')
    entry = _manual_entry(photo.folder_path)
    db.session.add(RiderPhoto(sha256=photo.sha256, entry_id=entry.id,
                              evidence=field('evidence') or 'Propuesta manual'))


def _manual_entry(folder=None):
    def field(key):
        return request.form.get(key, '').strip()

    year = request.form.get('year', type=int)
    number = request.form.get('number', type=int)
    if not (year and 1900 <= year <= 9999 and number is not None and 0 <= number <= 999):
        raise ValueError('Comprueba la temporada y el dorsal.')
    if not all(field(k) for k in ('name', 'event', 'circuit', 'category')):
        raise ValueError('Faltan datos del piloto o de la prueba.')
    category = field('category')
    if category == '__new__':
        category = field('custom_category')
        if not category or len(category) > 100 or category.casefold() in ('todas', '__new__'):
            raise ValueError('Indica el nombre de la nueva categoría.')
    if category.casefold() == 'todas':
        category = _resolve_category(year, number, field('name'), field('event'), field('circuit'), folder)
    event_data = dict(season=year, name=field('event'), circuit=field('circuit'), category=category)
    event = RaceEvent.query.filter_by(**event_data).first() or RaceEvent(**event_data)
    rider = Rider.query.filter_by(name=field('name')).first() or Rider(name=field('name'))
    db.session.add_all([event, rider])
    db.session.flush()
    entry = RaceEntry.query.filter_by(event_id=event.id, rider_id=rider.id).first()
    if entry and entry.number != number:
        raise ValueError('Ese piloto ya tiene otro dorsal en esta prueba.')
    if not entry:
        entry = RaceEntry(event_id=event.id, rider_id=rider.id, number=number)
        db.session.add(entry)
    for key in ('team', 'manufacturer'):
        if field(key) and getattr(entry, key) not in (None, '', field(key)):
            raise ValueError('El equipo o fabricante no coincide con la inscripción.')
        if field(key):
            setattr(entry, key, field(key))
    db.session.flush()
    return entry


@bp.route('/', methods=['GET', 'POST'])
def catalog():
    token = session.setdefault('racing_token', secrets.token_hex(24))
    tab = request.args.get('tab', 'riders')
    if tab not in TABS:
        abort(404)
    season = request.args.get('season', type=int)
    rider_id = request.args.get('rider', type=int)
    rider = Rider.query.filter_by(id=rider_id).first_or_404() if rider_id else None
    event_id = request.args.get('event_id', type=int)
    filters = dict(season=season, rider=rider_id, event_id=event_id)
    page = max(1, min(1000000, request.args.get('page', 1, type=int)))
    failed = False
    if request.method == 'POST':
        if request.form.get('token') != token:
            abort(403)
        if request.form.get('action') in ('bulk', 'reassign'):
            selected = request.form.getlist('selected')
            allowed_tabs = ('pending', 'rejected', 'confirmed') if request.form['action'] == 'reassign' else ('pending',)
            if tab not in allowed_tabs or not 1 <= len(selected) <= 24:
                abort(400)
            keys = set()
            for item in selected:
                if not re.fullmatch(r'[1-9][0-9]{0,17}:[0-9a-f]{64}', item):
                    abort(400)
                entry, digest = item.split(':')
                keys.add((int(entry), digest))
            valid = db.session.query(RaceEntry.id).join(RaceEvent)
            if season:
                valid = valid.filter(RaceEvent.season == season)
            if event_id:
                valid = valid.filter(RaceEntry.event_id == event_id)
            if rider_id:
                valid = valid.filter(RaceEntry.rider_id == rider_id)
            from sqlalchemy import tuple_
            if request.form.get('action') == 'reassign':
                try:
                    _reassign_photos(keys, valid, tab)
                except (IntegrityError, ValueError) as exc:
                    db.session.rollback()
                    flash(str(exc) if isinstance(exc, ValueError) else
                          'El dorsal o la identificación ya existe. No se modificaron las fotos.', 'danger')
                else:
                    flash(f'Fotos reasignadas y confirmadas: {len(keys)}.', 'success')
                return redirect(url_for('.catalog', tab=tab, page=page, **filters))
            changed = RiderPhoto.query.filter(
                RiderPhoto.status == 'pending', RiderPhoto.entry_id.in_(valid),
                tuple_(RiderPhoto.entry_id, RiderPhoto.sha256).in_(keys)
            ).update({'status': 'confirmed'}, synchronize_session=False)
            db.session.commit()
            flash(f'Identificaciones confirmadas: {changed} de {len(keys)}.',
                  'success' if changed == len(keys) else 'warning')
            return redirect(url_for('.catalog', tab=tab, page=page, **filters))
        if request.form.get('action') == 'propose':
            try:
                propose()
                db.session.commit()
            except (IntegrityError, ValueError) as exc:
                db.session.rollback()
                failed = True
                flash(str(exc) if isinstance(exc, ValueError) else
                      'La identificación ya existe o el dorsal está ocupado.', 'danger')
            else:
                flash('Propuesta guardada para revisión.', 'success')
                return redirect(url_for('.catalog', tab='pending'))
        else:
            target = request.form.get('action')
            allowed = ('confirmed', 'rejected') if tab == 'pending' else ('pending',)
            if tab == 'riders' or target not in allowed:
                abort(400)
            changed = RiderPhoto.query.filter_by(
                entry_id=request.form.get('entry', type=int),
                sha256=request.form.get('digest'), status=tab
            ).update({'status': target})
            db.session.commit()
            flash('Decisión guardada.' if changed else 'La identificación ya cambió.',
                  'success' if changed else 'warning')
            return redirect(url_for('.catalog', tab=tab, page=page, **filters))

    years = db.session.query(RaceEvent.season).distinct().order_by(RaceEvent.season.desc())
    entries = db.session.query(Rider, RaceEntry, RaceEvent).select_from(Rider).join(
        RaceEntry, Rider.id == RaceEntry.rider_id).join(RaceEvent, RaceEntry.event_id == RaceEvent.id)
    if event_id:
        entries = entries.filter(RaceEntry.event_id == event_id)
    if season:
        entries = entries.filter(RaceEvent.season == season)
    if rider:
        entries = entries.filter(Rider.id == rider.id)
    photos = entries.join(RiderPhoto, RiderPhoto.entry_id == RaceEntry.id)
    counts = _counts(photos, season)
    unknown_count = sum(not season or r['year'] == season for r in _unidentified())
    if tab == 'riders':
        query = entries.with_entities(Rider, func.count(RiderPhoto.entry_id).filter(
            RiderPhoto.status == 'confirmed'), func.count(RiderPhoto.entry_id).filter(
            RiderPhoto.status == 'pending')).outerjoin(
                RiderPhoto, RiderPhoto.entry_id == RaceEntry.id).group_by(Rider.id).order_by(Rider.name, Rider.id)
    else:
        query = photos.add_entity(RiderPhoto).filter(RiderPhoto.status == tab).order_by(
                RaceEvent.season.desc(), Rider.name, RaceEntry.id, RiderPhoto.sha256)
        if tab == 'pending':
            query = query.order_by(None).order_by(literal_column('racing_rider_photo.rowid').desc())
    total = query.order_by(None).count() if tab == 'riders' else counts.get(tab, 0)
    pages = max(1, (total + 23) // 24)
    page = min(page, pages)
    rows = query.limit(24).offset((page - 1) * 24).all()
    if tab != 'riders' and rows:
        images = _page_images([row[3].sha256 for row in rows])
        rows = [(*row, images.get(row[3].sha256)) for row in rows]
    ids = [row[0].id for row in rows] if tab == 'riders' else []
    history = {}
    if ids:
        for person, entry, event in entries.filter(Rider.id.in_(ids)).order_by(
                RaceEvent.season.desc(), RaceEvent.name):
            history.setdefault(person.id, []).append((entry, event))
    sources = {}
    if tab != 'riders' and rows:
        urls = {url for _, _, _, link, _ in rows
                for url in re.findall(r'https://[^\s]+', link.evidence or '')}
        sources = dict(db.session.query(RaceDocument.source, RaceDocument.id).filter(
            RaceDocument.source.in_(urls)).all())
    assignment = {}
    if tab in ('pending', 'rejected', 'confirmed') and rows:
        contexts = {link.sha256: _pending_context(photo, event)
                    for _, _, event, link, photo in rows if photo}
        drivers, undated = _documented_drivers(list(contexts.values()))
        assignment = dict(drivers=drivers, undated=undated, contexts=contexts,
                          entries=_assignment_entries(), reassign=True)
    return render_template('photos/racing.html', **assignment, folder_orders=folder_plan.ORDERS, manual_categories=_manual_categories(), unknown_count=unknown_count, alerts=conflicts(), sources=sources, rows=rows, tab=tab, tabs=TABS,
                           filters=filters, years=years, rider=rider, history=history,
                           counts=counts, token=token, page=page, pages=pages, failed=failed)



def catalog_records():
    """Unifica la consulta sin copiar las decisiones del catálogo de pilotos."""
    from sqlalchemy import String, cast, literal, select, union_all

    existing = dict(driver=Rider.name, season=RaceEvent.season, event=RaceEvent.name,
                    circuit=RaceEvent.circuit, category=RaceEvent.category, team=RaceEntry.team,
                    number=cast(RaceEntry.number, String), manufacturer=RaceEntry.manufacturer)
    partial = select(
        RaceFinding.id.label('finding_id'), literal(None).label('pilot_entry'), RaceFinding.sha256, RaceFinding.status,
        RaceFinding.source, RaceFinding.evidence, RaceFinding.confidence,
        *[getattr(RaceFinding, key) for key in FIELDS]
    )
    pilots = select(
        literal(None), RiderPhoto.entry_id, RiderPhoto.sha256, RiderPhoto.status, literal(None),
        RiderPhoto.evidence, RiderPhoto.confidence,
        *[existing.get(key, literal(None)) for key in FIELDS]
    ).select_from(RiderPhoto).join(RaceEntry, RiderPhoto.entry_id == RaceEntry.id).join(
        RaceEvent, RaceEvent.id == RaceEntry.event_id).join(Rider, Rider.id == RaceEntry.rider_id)
    return union_all(partial, pilots).subquery()



@bp.route('/training/',methods=['GET','POST'])
@bp.route('/training/<digest>/<int:entry>/',methods=['GET','POST'])
def training(digest=None, entry=None):
    import json
    from app.services import racing_training as models
    token=session.setdefault('racing_token',secrets.token_hex(24))
    number=None
    if digest is not None:
        if not re.fullmatch('[a-f0-9]{64}',digest):
            abort(404)
        number=models.confirmed(digest,entry)
        if number is None:
            abort(404)
    if request.method=='POST':
        if request.form.get('token')!=token:
            abort(403)
        action=request.form.get('action')
        try:
            if action in ('save','remove') and digest:
                box=json.loads(request.form.get('box','null')) if action=='save' else None
                if action=='save':
                    models.bounds(box)
                if request.form.get('number')!=str(number):
                    raise ValueError('Ha cambiado el dorsal. Vuelve a abrir la fotografía.')
                models.save_label(digest,entry,number,box)
                flash('Marca guardada.' if box else 'Marca retirada. Vuelve a entrenar para actualizar el detector.', 'success')
            elif action=='train':
                model=models.train()
                flash(f"Modelo activo con {len(model['labels'])} marcas. Omitidas: {model['skipped']}.",'success')
            elif action=='activate':
                name=request.form.get('version','')
                if name:
                    models.version(name)
                models.write(models.root()/'active.json',name)
                flash('Detector actualizado.','success')
            else:
                abort(400)
        except (ValueError,OSError) as exc:
            flash(str(exc) if isinstance(exc,ValueError) else 'No se pudo acceder al almacenamiento local.', 'danger')
        return redirect(request.path)
    folder=models.root()
    mark=models.read(models.label_path(digest,entry),{}) if digest else {}
    versions=sorted((folder/'versions').glob('*.json'),reverse=True)
    marks=models.labels()
    valid={(r.sha256,r.entry_id) for r in RiderPhoto.query.filter(RiderPhoto.status=='confirmed',
            RiderPhoto.sha256.in_([m['digest'] for m in marks]))} if marks else set()
    return render_template('photos/racing_training.html',token=token,digest=digest,number=number,
        mark=mark.get('box'),count=len(marks),marks=marks,valid=valid,active=models.read(folder/'active.json',''),
        versions=[(p.stem,len(models.read(p)['labels'])) for p in versions])

@bp.post('/dorsal/<int:file_id>/<digest>')
def analyze_dorsal(file_id, digest):
    from flask import current_app, jsonify
    from app.services.racing_dorsal import inspect_photo, review_lock
    if not session.get('racing_token') or request.form.get('token') != session['racing_token']:
        abort(403)
    photo = File.query.filter_by(id=file_id, sha256=digest, status='indexed', media_type='image').first_or_404()
    if not review_lock.acquire(blocking=False):
        return jsonify(error='Hay otra lectura exhaustiva en curso. Inténtalo en unos instantes.'), 409
    try:
        response = jsonify(inspect_photo(current_app,photo))
        response.cache_control.no_store = True
        return response
    except Exception:
        db.session.rollback()
        current_app.logger.exception('Error al revisar dorsal de la foto %s', file_id)
        return jsonify(error='No se pudo analizar esta imagen. Comprueba el original y el inventario.'), 422
    finally:
        review_lock.release()


def _pilot_suggestions():
    from app.services.racing_vision import normalize
    names = {}

    def add(value):
        name = ' '.join((value or '').split())
        if name and len(name) <= 150 and '/' not in name:
            names.setdefault(normalize(name) or name.casefold(), name)

    for name, in db.session.query(Rider.name).order_by(Rider.id):
        add(name)
    for name, in db.session.query(RaceFinding.driver).filter(
            RaceFinding.status != 'rejected', RaceFinding.driver.isnot(None)).distinct():
        add(name)
    for participants, in db.session.query(Classification.participants).filter(Classification.category != 'ELMS'):
        for person in participants:
            add(person[1])
    return list(names.values())


@bp.route('/findings/exif/<int:file_id>/<digest>', methods=['GET', 'POST'])
def finding_exif(file_id, digest):
    from app.models.multimedia import MultimediaMetadata as Meta
    from app.services.multimedia_metadata_view import metadata_state, STATUS_LABELS
    from app.services.multimedia_places import place_name
    query = db.session.query(File, Meta, metadata_state(File, db.and_(
        Meta.sha256.isnot(None), Meta.sha256 != File.sha256))).outerjoin(
        Meta, db.and_(Meta.path == File.path, Meta.origin == 'embedded'))
    photo, metadata, state = query.filter(File.id == file_id, File.sha256 == digest,
        File.status == 'indexed', File.media_type == 'image').first_or_404()
    token = session.setdefault('racing_token', secrets.token_hex(24))
    if request.method == 'POST':
        from sqlalchemy.exc import SQLAlchemyError
        from app.services.multimedia_metadata import extract_indexed_photo, MetadataError
        if request.form.get('token') != token:
            abort(403)
        if state != 'current':
            try:
                result = extract_indexed_photo(photo, metadata)
            except (MetadataError, OSError, ValueError, SQLAlchemyError) as exc:
                db.session.rollback()
                message = {
                    'busy': 'Hay un trabajo activo en esta ruta. Inténtalo cuando termine.',
                    'changed': 'El archivo ha cambiado. Actualiza el inventario antes de extraer los EXIF.',
                    'updated': 'Otro proceso ha actualizado la ficha. Revisa los datos actuales.',
                    'exiftool_unavailable': 'ExifTool no está disponible. Comprueba su configuración.',
                }.get(str(exc), 'No se pudieron guardar los EXIF. Comprueba que el original esté disponible y vuelve a intentarlo.')
                flash(message, 'exif_warning')
            else:
                flash('Datos EXIF guardados en el inventario.' if result == 'processed' else
                      'Lectura completada. La foto no contiene metadatos relevantes.', 'exif_success')
        return redirect(url_for('.finding_exif', file_id=file_id, digest=digest), code=303)
    if state == 'outdated' and metadata.sha256 and metadata.sha256 != digest:
        metadata = None
    return render_template('photos/metadata_detail.html', file=photo, metadata=metadata,
        state=state, status_label=STATUS_LABELS[state], racing_exif=True, exif_token=token,
        location_name=place_name(metadata.payload, metadata.latitude, metadata.longitude) if metadata else None)


@bp.post('/findings/investigate/')
def investigate_finding():
    from flask import jsonify
    from app.services.racing_investigation import investigate
    if not session.get('racing_token') or request.form.get('token') != session['racing_token']:
        abort(403)
    finding = RaceFinding.query.filter_by(id=request.form.get('id', type=int), status='pending').first_or_404()
    number = request.form.get('number', '').strip()
    if not re.fullmatch('[0-9]{1,3}', number):
        return jsonify(message='Introduce un dorsal de 0 a 999 y pulsa Buscar.')
    return jsonify(investigate(finding, int(number)))


def _finding_context(row, photo):
    from app.services.racing_vision import scope
    year, category = scope(photo.folder_path) or (row.season, row.category)
    return dict(photo=photo, year=year, category=category or '')


def _reassign_findings():
    keys = request.form.getlist('selected')
    if not 1 <= len(keys) <= 24:
        abort(400)
    records = catalog_records()
    cols = records.c
    selected = []
    seen = set()
    for key in keys:
        match = re.fullmatch(r'([fp])([1-9][0-9]{0,17}):([0-9a-f]{64}):(pending|rejected|confirmed)', key)
        if not match:
            abort(400)
        kind, ident, digest, previous = match.groups()
        if digest in seen:
            raise ValueError('Selecciona un solo registro por fotografía.')
        seen.add(digest)
        ident = int(ident)
        column = cols.finding_id if kind == 'f' else cols.pilot_entry
        record = db.session.query(records).filter(column == ident, cols.sha256 == digest,
                                                   cols.status == previous).first()
        photo = _page_images([digest]).get(digest)
        if not record or not photo or (kind=='f' and ident in linked_findings(digest)):
            raise ValueError('La selección ha cambiado. Revisa las fotos antes de continuar.')
        if kind == 'f':
            original = RaceFinding.query.filter_by(id=ident, sha256=digest, status=previous)
        else:
            original = RiderPhoto.query.filter_by(entry_id=ident, sha256=digest, status=previous)
        if not original.update({'status':'rejected'}, synchronize_session=False):
            raise ValueError('El registro ha cambiado. No se modificó la selección.')
        selected.append(_finding_context(record, photo))
    _assign_unknown(selected, reassign='findings')
    return len(selected)


@bp.route('/findings/', methods=['GET', 'POST'])
def findings():
    from sqlalchemy import or_

    token = session.setdefault('racing_token', secrets.token_hex(24))
    states = {'pending': 'Pendientes', 'confirmed': 'Confirmados', 'rejected': 'Rechazados'}
    additional = {}
    linked = linked_findings(additional=additional)
    if request.method == 'POST':
        if request.form.get('token') != token:
            abort(403)
        old, new = request.form.get('previous'), request.form.get('action')
        if new == 'reassign':
            try:
                count = _reassign_findings()
            except (IntegrityError, ValueError) as exc:
                db.session.rollback()
                flash(str(exc) if isinstance(exc, ValueError) else
                      'El dorsal o la identificación ya existe. No se modificaron las fotos.', 'danger')
            else:
                flash(f'Fotos reasignadas y confirmadas: {count}.', 'success')
            return redirect(url_for('.findings', **{k: request.args[k] for k in
                ('field','q','season','status','kind','page') if k in request.args}))
        if new in ('driver', 'driver_confirm') and old == 'pending':
            name = ' '.join(request.form.get('driver', '').split())
            if not 1 <= len(name) <= 150:
                abort(400)
            updates = {'driver': name}
            if 'number' in request.form:
                number = request.form['number'].strip()
                if not re.fullmatch('[0-9]{1,3}', number):
                    abort(400)
                updates['number'] = number
            if new == 'driver_confirm':
                updates['status'] = 'confirmed'
        elif old in states and new in states and (old == 'pending') != (new == 'pending'):
            updates = {'status': new}
        else:
            abort(400)
        query = RaceFinding.query.filter_by(id=request.form.get('id', type=int), status=old)
        if old == 'pending' and request.form.get('id',type=int) in linked:
            flash('El hallazgo ya está vinculado a un piloto. Revisa la ficha del piloto.', 'warning')
            return redirect(request.full_path)
        if 'driver' in updates:
            query = query.filter(func.coalesce(RaceFinding.driver, '') == request.form.get('before', ''))
        if 'number' in updates:
            query = query.filter(func.coalesce(RaceFinding.number, '') == request.form.get('before_number', ''))
        changed = query.update(updates, synchronize_session=False)
        db.session.commit()
        flash('Decisión guardada.' if changed else 'El hallazgo ya cambió.',
              'success' if changed else 'warning')
        return redirect(url_for('.findings', **{k: request.args[k] for k in
                        ('field', 'q', 'season', 'status', 'kind', 'page') if k in request.args}))

    states.update(linked='Con piloto pendiente', resolved='Resueltos por piloto', additional='Otros dorsales por comprobar')
    data = catalog_records()
    cols = data.c
    filters = {k: request.args.get(k, '').strip() for k in ('field', 'q', 'season', 'status', 'kind')}
    field, term = filters['field'], filters['q']
    if (field and field not in FIELDS) or (filters['status'] and filters['status'] not in states):
        abort(400)
    query = db.session.query(data)
    if filters['kind'] == 'finding':
        query = query.filter(cols.finding_id.isnot(None))
    elif filters['kind'] == 'pilot':
        query = query.filter(cols.finding_id.is_(None))
    elif filters['kind']:
        abort(400)
    if term:
        keys = [field] if field else FIELDS
        query = query.filter(or_(*[cols[k].cast(db.Text).contains(term, autoescape=True)
                                   for k in keys]))
    if filters['season']:
        query = query.filter(cols.season == filters['season'])
    if filters['status']=='additional':
        query = query.filter(cols.finding_id.in_(list(additional)))
    elif filters['status'] in ('linked','resolved'):
        query = query.filter(cols.finding_id.in_([i for i,s in linked.items() if s==filters['status']]))
    elif filters['status']:
        query = query.filter(cols.status == filters['status'])
        if filters['status']=='pending' and linked:
            query = query.filter(or_(cols.finding_id.is_(None), cols.finding_id.notin_(list(linked))))
    total = query.count()
    pages = max(1, (total + 23) // 24)
    page = max(1, min(pages, request.args.get('page', 1, type=int)))
    def grouped(column):
        return func.nullif(func.lower(func.trim(column)), '').asc().nulls_last()

    selected = query.order_by(
        cols.season.desc(), grouped(cols.category), grouped(cols.event),
        grouped(cols.driver), func.nullif(cols.number, '').cast(db.Integer).asc().nulls_last(),
        grouped(cols.number), grouped(cols.team), grouped(cols.manufacturer),
        grouped(cols.model), grouped(cols.description), cols.sha256, cols.finding_id
    ).limit(24).offset((page-1)*24).all()
    images = _page_images([r.sha256 for r in selected])
    years = db.session.query(cols.season).filter(cols.season.isnot(None)).distinct().order_by(
        cols.season.desc()).all()
    contexts = [_finding_context(r, images[r.sha256]) if r.sha256 in images and r.finding_id not in linked
                else None for r in selected]
    drivers, undated = _documented_drivers([ctx for ctx in contexts if ctx and ctx['year']])
    return render_template('photos/racing_findings.html', contexts=contexts, drivers=drivers,
                           undated=undated, entries=_assignment_entries(), reassign=any(contexts),
                           tab='findings', pilot_names=_pilot_suggestions(), alerts=conflicts(), fields=FIELDS, states=states,
                           records=selected, images=images, filters=filters, total=total, linked=linked, additional=additional,
                           page=page, pages=pages, years=[y[0] for y in years], token=token)



@bp.get('/date-conflicts/')
def date_conflicts():
    from collections import Counter
    alerts = list(conflicts(refresh=request.args.get('refresh') == '1').values())
    folders = Counter(row['folder'] for row in alerts)
    selected = request.args.get('folder', '')
    only_dot = request.args.get('dot') == '1'
    rows = [r for r in alerts if (not selected or r['folder'] == selected) and (not only_dot or r['dot'])]
    rows.sort(key=lambda r: (not r['dot'], r['folder'], r['date'] or '', r['filename']))
    pages = max(1, (len(rows)+23)//24)
    page = min(pages, max(1, request.args.get('page', 1, type=int)))
    return render_template('photos/racing_dates.html', folders=folders.most_common(),
                           selected=selected, only_dot=only_dot, total=len(alerts),
                           flagged=sum(r['dot'] for r in alerts), count=len(rows),
                           page=page, pages=pages, rows=rows[(page-1)*24:page*24])


@bp.get('/date-conflicts/<int:ident>/original')
def date_original(ident):
    alert = conflicts().get(ident)
    if not alert:
        abort(404)
    return _open_copies(File.query.filter_by(id=ident, path=alert['path'], sha256=alert['digest'],
                                             media_type='image', status='indexed'))


@bp.get('/original/<digest>')
def original(digest):
    """Abre una copia indexada del catálogo sin aceptar rutas del cliente."""
    if len(digest) != 64 or any(c not in '0123456789abcdef' for c in digest):
        abort(404)
    if not (RiderPhoto.query.filter_by(sha256=digest).first()
            or RaceFinding.query.filter_by(sha256=digest).first()):
        abort(404)
    copies = File.query.filter_by(sha256=digest, status='indexed', media_type='image')
    return _open_copies(copies)


def _open_copies(copies):
    from flask import current_app, send_file
    from PIL import Image
    from app.services.duplicate_review import validated_media_path
    from app.services.multimedia_explorer import render_original

    native = {
        '.jpg': 'image/jpeg', '.jpeg': 'image/jpeg', '.jfif': 'image/jpeg',
        '.png': 'image/png', '.gif': 'image/gif', '.webp': 'image/webp',
        '.bmp': 'image/bmp', '.avif': 'image/avif',
    }
    for record in copies.order_by(File.id):
        try:
            path = validated_media_path(current_app.config, record)
            mime = native.get(path.suffix.lower())
            if mime:
                response = send_file(path, mimetype=mime, conditional=True)
            else:
                response = send_file(render_original(path), mimetype='image/png',
                                     download_name=path.stem + '.png')
        except (OSError, ValueError, ImportError, Image.DecompressionBombError):
            continue
        response.headers['X-Content-Type-Options'] = 'nosniff'
        response.cache_control.private = True
        response.cache_control.no_cache = True
        return response
    return ('No se pudo abrir la foto a resolución completa. Comprueba que la unidad '
            'esté conectada, que el archivo siga indexado y que se pueda decodificar.', 404)

@bp.route('/analysis/', methods=['GET', 'POST'])
def analysis():
    from flask import current_app
    from app.services import racing_scheduler as scheduler

    token = session.setdefault('racing_token', secrets.token_hex(24))
    path = scheduler.location(current_app)
    if request.method == 'POST':
        if request.form.get('token') != token:
            abort(403)
        try:
            if request.form.get('action') == 'filters':
                scheduler.save_rules(path, request.form)
                flash('Filtros guardados. Se comprobarán antes de la siguiente foto automática.', 'success')
                return redirect(url_for('.analysis'))
            if request.form.get('action')=='prepare_mixed':
                scheduler.prepare_mixed(current_app,_unidentified())
                flash('Reanálisis de F1 preparado, pendiente de inicio manual.', 'success')
                return redirect(url_for('.analysis'))
            scheduler.change(path, request.form.get('action'),
                             request.form.get('quantity', type=int),
                             request.form.get('minutes', type=int))
        except ValueError as exc:
            flash(str(exc), 'danger')
        else:
            wake = current_app.extensions.get('racing_scheduler')
            if wake:
                wake.set()
            flash('Configuración actualizada.', 'success')
        return redirect(url_for('.analysis'))
    return render_template('photos/racing_analysis.html', alerts=conflicts(), info=scheduler.snapshot(path), rules=scheduler.folder_rules(path), token=token)


@bp.route('/coverage/', methods=['GET', 'POST'])
def coverage():
    import csv
    import io
    from contextlib import closing
    from flask import current_app, Response
    from app.services import racing_coverage as audit, racing_scheduler as scheduler

    token = session.setdefault('racing_token', secrets.token_hex(24))
    path = scheduler.location(current_app)
    with closing(scheduler.connect(path)) as conn:
        if request.method == 'POST':
            if request.form.get('token') != token:
                abort(403)
            try:
                ident = audit.enqueue(current_app, conn, request.form.get('folder'), request.form.get('action'))
            except ValueError as exc:
                flash(str(exc), 'warning')
                return redirect(url_for('.coverage'))
            wake = current_app.extensions.get('racing_scheduler')
            if wake:
                wake.set()
            return redirect(url_for('.folder_progress', id=ident))
        conn.execute('BEGIN')
        totals, rows, _ = audit.report(current_app, conn)
        runs = conn.execute("SELECT * FROM racing_runs WHERE state='interrupted' ORDER BY id DESC").fetchall()
        latest = conn.execute('SELECT MAX(id) FROM racing_runs').fetchone()[0]
        history = conn.execute("""SELECT job_id, folder, count(*) AS failures,
            SUM(EXISTS(SELECT 1 FROM dot_progress p WHERE p.sha256=f.sha256
                       AND p.result!='reanalysis')) AS covered
            FROM racing_folder_files f WHERE f.state='error'
            GROUP BY job_id,folder ORDER BY job_id DESC,folder""").fetchall()
        enabled = scheduler.schedule(conn)['enabled']
    columns = dict(files='Archivos', invalid='Sin índice válido', total='Únicas', done='Procesadas',
                   confirmed='Con piloto confirmado', error='Errores', repeat='Reanálisis',
                   new='Sin intento registrado', coverage='Intentadas (%)')
    if request.args.get('export') == 'csv':
        output = io.StringIO()
        writer = csv.writer(output, delimiter=';')
        writer.writerow(['Carpeta', 'Estado', *columns.values(), 'Errores pendientes'])
        for row in rows:
            reason = ' | '.join(f'{n} × {msg}' for msg,n in row['errors'].items())
            writer.writerow([row['folder'], row['reason'] or 'Automática',
                             *[row['counts'][key] for key in columns], reason])
        return Response(output.getvalue().encode('utf-8-sig'), mimetype='text/csv',
                        headers={'Content-Disposition':'attachment; filename=cobertura-racing.csv'})
    return render_template('photos/racing_coverage.html', totals=totals, rows=rows, columns=columns,
                           token=token, runs=runs, latest=latest, enabled=enabled, history=history)


@bp.route('/analysis/folders', methods=['GET','POST'])
def automatic_folders():
    from contextlib import closing
    from flask import current_app, make_response
    from app.services import racing_scheduler as scheduler

    with closing(scheduler.connect(scheduler.location(current_app))) as conn:
        try:
            if request.method == 'POST' and (not session.get('racing_token') or
                    request.form.get('token') != session['racing_token']):
                abort(403)
            inventory = []
            discarded = {}
            rows = scheduler.selection(current_app, conn, scheduler.schedule(conn),
                                       scheduler.time.time(), preview=True, discarded=discarded, inventory=inventory)
        except FileNotFoundError:
            return 'La carpeta de Carreras no está disponible.', 503
        review, flags = racing_reanalysis.describe(current_app,conn,discarded,inventory)
        if request.method == 'POST':
            from flask import jsonify
            mode = request.form.get('mode')
            selected = set(request.form.getlist('folder'))
            try:
                plans, stamp = racing_reanalysis.prepare(conn,inventory,review,flags,selected,mode)
                if not plans:
                    raise ValueError('No quedan fotos que cumplan el criterio fuera de la cola.')
                if 'stamp' not in request.form:
                    return jsonify(stamp=stamp, photos=sum(map(len,plans.values())), folders=len(plans))
                if request.form['stamp'] != stamp:
                    raise ValueError('La selección ha cambiado. Calcula la previsión de nuevo.')
                ids = racing_reanalysis.enqueue(conn,plans,mode)
            except ValueError as exc:
                return jsonify(error=str(exc)), 400
            wake = current_app.extensions.get('racing_scheduler')
            if wake:
                wake.set()
            return jsonify(ids=ids, link=url_for('.folder_progress',id=ids[0]),
                           enabled=bool(scheduler.schedule(conn)['enabled']))
        response = make_response(render_template('photos/_automatic_folders.html',
                                 review=review, modes=racing_reanalysis.MODES,
                                 rows=rows, discarded=discarded, omitted=folder_plan.omissions(conn)))
    response.cache_control.no_store = True
    return response


@bp.get('/analysis/status')
def analysis_status():
    from flask import current_app, jsonify
    from app.services import racing_scheduler as scheduler

    path = scheduler.location(current_app)
    info = scheduler.snapshot(path)
    active = current_app.extensions.get('racing_batch_paths')
    if active and info['runs'] and info['runs'][0]['id'] == active[0]:
        _, manual, folders = active
        rules = scheduler.folder_rules(path)
        omitted = {f.casefold() for f in info['omitted']}
        info['manual'] = manual
        info['remaining'] = [f for f in folders if f.casefold() not in omitted
                             and (manual or not scheduler.blocked(f, rules))]
    response = jsonify(info)
    response.cache_control.no_store = True
    return response

def _counts(photos, season):
    counts = dict(photos.with_entities(RiderPhoto.status, func.count()).group_by(RiderPhoto.status).all())
    pending = RaceFinding.query.filter_by(status='pending')
    linked = linked_findings()
    if linked:
        pending = pending.filter(RaceFinding.id.notin_(list(linked)))
    if season:
        pending = pending.filter_by(season=season)
    counts['findings'] = pending.count()
    return counts


@bp.get('/counts')
def catalog_counts():
    from flask import jsonify

    season = request.args.get('season', type=int)
    rider = request.args.get('rider', type=int)
    photos = RiderPhoto.query.join(RaceEntry, RiderPhoto.entry_id == RaceEntry.id)
    if request.args.get('event_id', type=int):
        photos = photos.filter(RaceEntry.event_id == request.args.get('event_id', type=int))
    if rider:
        photos = photos.filter(RaceEntry.rider_id == rider)
    if season:
        photos = photos.join(RaceEvent, RaceEntry.event_id == RaceEvent.id).filter(RaceEvent.season == season)
    response = jsonify(_counts(photos, season))
    response.cache_control.no_store = True
    return response

def _page_images(digests):
    if not digests:
        return {}
    first_ids = db.session.query(func.min(File.id)).filter(
        File.sha256.in_(digests), File.status == 'indexed', File.media_type == 'image'
    ).group_by(File.sha256)
    return {f.sha256: f for f in File.query.filter(File.id.in_(first_ids))}


@bp.get('/documents/')
def documents():
    from app.models.racing import RaceEdition
    from app.services.racing_vision import normalize
    from app.services.racing_editions import SESSIONS
    docs = {doc.source: doc for doc in db.session.query(
        RaceDocument.id, RaceDocument.source, RaceDocument.kind, RaceDocument.fetched_at)}
    races = Classification.query.order_by(Classification.start.desc(), Classification.category).all()
    versions = {}
    linked = {race.source for race in races}
    for edition in RaceEdition.query:
        versions.setdefault(edition.race_id, []).append(edition)
        linked.add(edition.source)
    order = [*SESSIONS.values(), 'Resultados', 'Libres', 'Práctica', 'Entrenamiento 1', 'Entrenamiento 2', 'E-Pole', 'Clasificación 1', 'Clasificación 2', 'Carrera', 'Carrera 1', 'Carrera 2', 'Sprint', 'Sprint 1', 'Sprint 2', 'Carrera principal']
    for group in versions.values():
        group.sort(key=lambda ed: order.index(ed.label) if ed.label in order else len(order))
    gallery = _document_gallery()
    from app.services.racing_support import categories, expected, inventory_years, sources
    saved={race.source:race for race in races}
    pending=[]
    total_support=0
    for year in sorted(inventory_years(),reverse=True):
        for cat in categories(year):
            total_support+=1
            url,extra=sources(year,cat)
            race=saved.get(url)
            labels={ed.label for ed in versions.get(race.id,[])} if race else set()
            if not expected(year,cat)<=labels or not {url,*extra.values()}<=docs.keys():
                pending.append(f'{year} · {cat}')
    return render_template('photos/racing_documents.html', races=races, docs=docs,
        support_pending=pending,support_total=total_support,
        versions=versions, gallery=gallery, total=sum(map(len,versions.values())),
        years=sorted({r.start.year for r in races},reverse=True),
        categories=sorted({r.category for r in races}),
        extra=[doc for doc in docs.values() if doc.source not in linked])


@bp.get('/documents/pdf/<int:ident>')
def edition_pdf(ident):
    from flask import Response
    from app.models.racing import RaceEdition
    edition = RaceEdition.query.get_or_404(ident)
    return Response(edition.content, mimetype='application/pdf', headers={
        'Content-Disposition': f'inline; filename="racing-{edition.race_id}-{ident}.pdf"',
        'X-Content-Type-Options': 'nosniff', 'Content-Security-Policy': "default-src 'none'"})


@bp.get('/documents/<int:ident>')
def document(ident):
    from flask import Response
    doc = RaceDocument.query.get_or_404(ident)
    mime = {'pdf': 'application/pdf', 'json': 'application/json', 'html': 'application/octet-stream'}
    mode = 'inline' if doc.kind == 'pdf' else 'attachment'
    return Response(doc.content, mimetype=mime[doc.kind], headers={
        'Content-Disposition': f'{mode}; filename="clasificacion-{ident}.{doc.kind}"',
        'X-Content-Type-Options': 'nosniff',
        'Content-Security-Policy': "default-src 'none'" if doc.kind == 'pdf' else "default-src 'none'; sandbox",
    })


def _unidentified(run_id=None, batches=None):
    import os
    from contextlib import closing
    from flask import current_app
    from sqlalchemy import inspect
    from app.services import racing_scheduler as jobs
    from app.services.racing_vision import scope
    from app.services.photo_quality import Quality

    if current_app.testing and not current_app.config.get('RACING_PROGRESS_PATH'):
        return []
    path = jobs.location(current_app)
    if not path.is_file():
        return []
    root = os.path.normcase(os.path.abspath(current_app.config.get('RACING_ROOT', r'G:\Fotos\Carreras'))) + os.sep
    with closing(jobs.connect(path)) as conn:
        if batches is not None:
            batches.extend(conn.execute("""SELECT DISTINCT run_id FROM racing_run_results
                WHERE result='unidentified' ORDER BY run_id DESC""").fetchall())
        records = conn.execute("""SELECT path,sha256,result,processed_at FROM dot_progress AS p
            WHERE result IN ('unidentified','reanalysis')
              AND (? IS NULL OR EXISTS (SELECT 1 FROM racing_run_results r WHERE r.run_id=?
                  AND r.result='unidentified' AND r.path=p.path AND r.sha256=p.sha256))
            ORDER BY processed_at DESC,rowid DESC""", (run_id,run_id)).fetchall()
    if not records:
        return []
    # Conservar la ruta de la toma, incluso si hay duplicados en otras temporadas.
    files = {}
    grades = {}
    has_quality = inspect(db.engine).has_table(Quality.__tablename__)
    for start in range(0, len(records), 400):
        chunk = records[start:start+400]
        paths = [r['path'] for r in chunk]
        query = db.session.query(File.id, File.path, File.filename, File.folder_path, File.sha256).filter(
            File.path.in_(paths), func.lower(File.status) == 'indexed', func.lower(File.media_type) == 'image',
            ~RiderPhoto.query.filter(RiderPhoto.sha256 == File.sha256).exists(),
            ~RaceFinding.query.filter(RaceFinding.sha256 == File.sha256).exists())
        files.update({f.path: f for f in query})
        if has_quality:
            grades.update(db.session.query(Quality.sha256, func.coalesce(Quality.manual, Quality.score))
                          .filter(Quality.sha256.in_([r['sha256'] for r in chunk])).all())
    items = {}
    for rec in records:
        photo = files.get(rec['path'])
        digest = rec['sha256']
        if (not photo or photo.sha256 != digest or digest in items or
                not os.path.normcase(photo.path).startswith(root)):
            continue
        label = scope(photo.folder_path)
        if not label:
            year = re.search(r'temporada[ _-]+(\d{4})', photo.folder_path, re.I)
            label = (int(year[1]) if year else None, '')
        items[digest] = dict(photo=photo, year=label[0], category=label[1],
                                 queued=rec['result'] == 'reanalysis', grade=grades.get(digest))
    return list(items.values())


@bp.get('/unidentified/<digest>/original')
def unidentified_original(digest):
    row = next((r for r in _unidentified() if r['photo'].sha256 == digest), None)
    if not row:
        abort(404)
    return _open_copies(File.query.filter_by(id=row['photo'].id, sha256=digest, status='indexed',
                                             media_type='image'))


def _documented_drivers(rows):
    """Participantes de las sesiones compatibles con cada foto visible."""
    from sqlalchemy import and_, or_
    from app.models.multimedia import MultimediaMetadata as Meta
    from app.models.racing import RaceEdition
    if not rows:
        return [], []
    from sqlalchemy import inspect
    dates = dict(db.session.query(File.id, Meta.captured_at).join(
        Meta, and_(Meta.path == File.path, Meta.origin == 'embedded')).filter(
        File.id.in_([r['photo'].id for r in rows]), Meta.status == 'processed',
        Meta.captured_at.isnot(None), or_(Meta.sha256 == File.sha256,
            and_(Meta.sha256.is_(None), Meta.size_bytes == File.size_bytes,
                 Meta.mtime_ns == File.mtime_ns))).all()) if inspect(db.engine).has_table(Meta.__tablename__) else {}
    years = {r['year'] for r in rows}
    races = Classification.query.filter(db.extract('year', Classification.start).in_(years)).all()
    versions = {}
    for edition in RaceEdition.query.filter(RaceEdition.race_id.in_([r.id for r in races])):
        versions.setdefault(edition.race_id, []).append(edition)
    docs = dict(db.session.query(RaceDocument.source, RaceDocument.id).all())
    world = {'MotoGP','Moto2','Moto3','MotoE','125 cc','250 cc','500 cc'}
    choices = {}
    for race in races:
        eligible = []
        for row in rows:
            cat, photo = row['category'], row['photo']
            if race.start.year != row['year'] or not (not cat or cat == race.category or
                    (cat == 'Mundial de motociclismo' and race.category in world) or
                    (cat == 'Fórmula 1' and race.category in ('GP2','GP3','Fórmula 2','Fórmula 3')
                     and race.circuit=='Circuit de Barcelona-Catalunya')):
                continue
            stamp = dates.get(photo.id)
            if stamp and not race.start <= stamp.date() <= race.end:
                continue
            eligible.append(photo.sha256)
        if not eligible:
            continue
        for doc in [race, *versions.get(race.id, [])]:
            for number, name, team, make, *_ in doc.participants:
                key = (race.id, number, name, team, make)
                item = choices.setdefault(key, dict(year=race.start.year, category=race.category,
                    event=race.event, circuit=race.circuit, number=number, name=name,
                    team=team or '', manufacturer=make or '', eligible=eligible,
                    date=race.start.strftime('%d/%m/%Y'), sources={}))
                origin = doc.source.split('#')[0]
                if origin in docs:
                    item['sources'][getattr(doc, 'label', 'Resultados')] = docs[origin]
    return (sorted(choices.values(), key=lambda x: (x['category'], x['event'], x['number'], x['name'])),
            [r['photo'].sha256 for r in rows if r['photo'].id not in dates])


def _pending_context(photo, event):
    from app.services.racing_vision import scope
    year, category = scope(photo.folder_path) or (event.season, event.category)
    return dict(photo=photo, year=year, category=category)


def _reassign_photos(keys, valid, tab):
    if len({digest for _, digest in keys}) != len(keys):
        raise ValueError('Selecciona una sola propuesta por fotografía.')
    images = _page_images([digest for _, digest in keys])
    selected = []
    for old_id, digest in keys:
        event = RaceEvent.query.join(RaceEntry).filter(RaceEntry.id == old_id,
                                                     RaceEntry.id.in_(valid)).first()
        if not event or digest not in images:
            raise ValueError('La selección ya no está disponible.')
        changed = RiderPhoto.query.filter_by(entry_id=old_id, sha256=digest, status=tab).update(
            {'status': 'rejected'}, synchronize_session=False)
        if not changed:
            raise ValueError('Una propuesta ya ha cambiado. No se modificó la selección.')
        selected.append(_pending_context(images[digest], event))
    _assign_unknown(selected, reassign=tab)


def _assignment_entries():
    return db.session.query(RaceEntry, Rider, RaceEvent).select_from(RaceEntry).join(
        Rider, Rider.id == RaceEntry.rider_id).join(RaceEvent, RaceEvent.id == RaceEntry.event_id
    ).order_by(Rider.name, RaceEvent.season.desc())


def _assign_unknown(selected, reassign=False):
    entry_id = request.form.get('entry')
    if entry_id == 'new':
        entry = _manual_entry()
    else:
        entry = RaceEntry.query.filter_by(id=request.form.get('entry', type=int)).first()
    if not entry:
        raise ValueError('Selecciona una inscripción o crea una nueva.')
    event = db.session.get(RaceEvent, entry.event_id)
    for row in selected:
        category = row['category']
        if category == 'Mundial de motociclismo':
            compatible = event.category in ('MotoGP', 'Moto2', 'Moto3', 'MotoE', '125 cc', '250 cc', '500 cc', category)
        else:
            compatible = event.category.casefold() == category.casefold()
        if (row['year'] and event.season != row['year']) or (category and not compatible):
            raise ValueError('La inscripción debe coincidir con la temporada y la categoría de todas las fotos.')
        digest = row['photo'].sha256
        if reassign:
            existing = RiderPhoto.query.filter_by(sha256=digest, entry_id=entry.id)
            if existing.filter_by(status='pending').update({'status':'confirmed'}, synchronize_session=False):
                continue
            if existing.first():
                raise ValueError('Elige otra inscripción. La elegida ya está vinculada a la foto.')
        db.session.add(RiderPhoto(sha256=digest, entry_id=entry.id, status='confirmed',
                                  evidence='Reasignación manual desde Hallazgos de competición.' if reassign == 'findings'
                                  else 'Reasignación manual desde Fotografías.' if reassign == 'confirmed'
                                  else 'Reasignación manual desde Rechazadas.' if reassign == 'rejected'
                                  else 'Reasignación manual desde Pilotos pendientes.' if reassign
                                  else 'Identificación manual desde Sin identificar.'))
    db.session.commit()


@bp.route('/unidentified/', methods=['GET', 'POST'])
def unidentified():
    from contextlib import closing
    from flask import current_app
    from app.services import racing_scheduler as jobs

    token = session.setdefault('racing_token', secrets.token_hex(24))
    season = request.args.get('season', type=int)
    category = request.args.get('category', '')
    grade = request.args.get('grade', '')
    page = max(1, request.args.get('page', 1, type=int))
    if request.method == 'POST' and request.form.get('token') != token:
        abort(403)
    import os
    folder = request.args.get('folder', '')
    recursive = request.args.get('depth') != 'exact'
    run_id = request.args.get('run', type=int)
    batches = []
    items = _unidentified(run_id, batches)
    folders = set()
    root = Path(current_app.config.get('RACING_ROOT', r'G:\Fotos\Carreras'))
    for name in {r['photo'].folder_path for r in items}:
        parent = Path(name)
        while parent.is_relative_to(root):
            folders.add(str(parent))
            if parent == root:
                break
            parent = parent.parent
    rows = [r for r in items if (not season or r['year'] == season)
            and (not category or (r['category'] or '_unknown') == category)
            and (not folder or r['photo'].folder_path == folder or
                 (recursive and r['photo'].folder_path.startswith(folder + os.sep)))
            and (not grade or (grade == 'none' and r['grade'] is None)
                 or (grade == 'best' and r['grade'] is not None and r['grade'] >= 75)
                 or (grade == 'review' and r['grade'] is not None and r['grade'] < 75))]
    pages = max(1, (len(rows)+23)//24)
    page = min(page, pages)
    if request.method == 'POST':
        keys = set(request.form.getlist('selected'))
        if not 1 <= len(keys) <= 24:
            abort(400)
        selected = [r for r in rows if r['photo'].sha256 in keys and not r['queued']]
        action = request.form.get('action')
        if action not in ('assign', 'retry', 'no_rider'):
            abort(400)
        path = jobs.location(current_app)
        try:
            if len(selected) != len(keys):
                raise ValueError('La selección ha cambiado. Revisa las fotos antes de continuar.')
            with closing(jobs.connect(path)) as conn, conn:
                conn.execute('BEGIN IMMEDIATE')
                for row in selected:
                    photo = row['photo']
                    if not conn.execute("""SELECT 1 FROM dot_progress WHERE path=? AND sha256=?
                            AND result='unidentified'""", (photo.path, photo.sha256)).fetchone():
                        raise ValueError('El Dot ha actualizado la selección. Vuelve a revisarla.')
                if action == 'assign':
                    _assign_unknown(selected)
                    message = 'Fotos asignadas y confirmadas'
                else:
                    status = 'reanalysis' if action == 'retry' else 'no_rider'
                    conn.executemany("""UPDATE dot_progress SET result=? WHERE path=? AND sha256=?
                                      AND result='unidentified'""",
                                     [(status, r['photo'].path, r['photo'].sha256) for r in selected])
                    message = ('Fotos en cola para el próximo lote del Dot' if action == 'retry'
                               else 'Fotos marcadas sin piloto')
            flash(f'{message}: {len(selected)}.', 'success')
        except (IntegrityError, ValueError) as exc:
            db.session.rollback()
            flash(str(exc) if isinstance(exc, ValueError) else
                  'El dorsal o la identificación ya existe. No se asignó ninguna foto.', 'danger')
        return redirect(request.full_path)
    entries = _assignment_entries()
    if season:
        entries = entries.filter(RaceEvent.season == season)
    def link(p):
        return url_for('.unidentified', season=season, category=category, grade=grade, page=p,
                       folder=folder, depth='tree' if recursive else 'exact', run=run_id)
    visible = rows[(page-1)*24:page*24]
    drivers, undated = _documented_drivers(visible)
    return render_template('photos/racing_unidentified.html', rows=visible, drivers=drivers, undated=undated,
                           entries=entries,
                           years=sorted({r['year'] for r in items if r['year']}, reverse=True),
                           categories=sorted({r['category'] for r in items if r['category']}), token=token,
                           folders=sorted(folders), folder=folder, recursive=recursive,
                           batches=batches, run_id=run_id, uncategorized=sum(not r['category'] for r in items),
                           season=season, category=category, grade=grade, link=link,
                           count=len(rows), queued=sum(r['queued'] for r in rows),
                           alerts=conflicts(), page=page, pages=pages)


@bp.get('/scope/')
def racing_scope():
    """Consultar el inventario al abrir la guía, sin acceder a los originales."""
    import os
    from collections import Counter
    from flask import current_app
    from app.services.racing_vision import scope

    root = Path(current_app.config.get('RACING_ROOT', r'G:\Fotos\Carreras')).absolute()
    prefix = os.path.normcase(str(root)) + os.sep
    # El rango permite usar el índice de rutas en el inventario normalizado.
    stop = prefix[:-1] + chr(ord(os.sep) + 1)
    groups = {
        'Mundial de motociclismo': dict(folders=Counter(), description=(
            'MotoGP, Moto2, Moto3, MotoE y las categorías históricas de 125, 250 y 500 cc. '
            'También se incluyen las carpetas generales de Grandes Premios de motos y entrenamientos IRTA.')),
        'Fórmula 1': dict(folders=Counter(), description=(
            'Grandes Premios y entrenamientos de F1. El Dot reconoce variantes como F1, F-1, '
            'Fórmula 1 y Test F1.')),
        'Fórmula 2': dict(folders=Counter(), description='F2 y Fórmula 2. Carrera principal de Barcelona cuando la web del campeonato dispone de resultados.'),
        'Fórmula 3': dict(folders=Counter(), description='F3 y Fórmula 3. Carrera principal FIA de Barcelona desde 2019 si hay resultados publicados. Se excluyen carpetas mixtas.'),
        'ELMS': dict(folders=Counter(), description='European Le Mans Series. Las 4 Horas de Barcelona se consultan en Racing Sports Cars. El dorsal identifica la tripulación, no al piloto al volante.'),
        'WorldSBK': dict(folders=Counter(), description=(
            'Mundial de Superbikes. El Dot busca SBK o Superbike en la ruta. '
            'La consulta de clasificaciones de WorldSBK cubre la ronda de Catalunya.')),
    }
    files = db.session.query(File.folder_path, File.sha256).filter(
        File.path >= prefix, File.path < stop, File.media_type == 'image',
        exact_indexed_condition())
    labels, digests, years = {}, set(), set()
    for folder, digest in files.yield_per(1000):
        if folder not in labels:
            labels[folder] = scope(folder)
        if not labels[folder]:
            continue
        year, category = labels[folder]
        group = groups.get(category, groups['Mundial de motociclismo'])
        group['folders'][year, folder] += 1
        years.add(year)
        digests.add(digest)
    return render_template('photos/racing_scope.html', root=root, groups=groups,
                           years=sorted(years, reverse=True), unique=len(digests),
                           total=sum(len(g['folders']) for g in groups.values()))
