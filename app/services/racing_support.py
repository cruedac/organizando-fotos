"""Barcelona support races. Local originals are reused before any network request."""
from collections import Counter, defaultdict
from datetime import date, timedelta
import html
import logging
import re
from urllib.request import Request

from sqlalchemy.dialects.sqlite import insert
from app import db
from app.models.multimedia import MultimediaFile
from app.models.racing import Classification, RaceDocument, RaceEdition
from app.services.racing_results import BARCELONA, download, table
from app.services.racing_editions import render, _lock

log = logging.getLogger(__name__)
MAIN = 'Carrera principal'
QUAL = 'Clasificación'
SPRINT = 'Sprint'


def categories(year):
    if year >= 2005 and year != 2021:
        yield 'GP2' if year < 2017 else 'Fórmula 2'
    if year >= 2010:
        yield 'GP3' if year < 2019 else 'Fórmula 3'


def inventory_years():
    paths = db.session.query(MultimediaFile.folder_path).filter(
        MultimediaFile.status=='indexed', MultimediaFile.media_type=='image').distinct()
    years = set()
    for path, in paths:
        if not path or not re.search(r'(?:^|[^a-z]|test)f(?:[oó]rmula)?[ _-]*1(?!\d)',path,re.I):
            continue
        year = re.search(r'(?<!\d)((?:19|20)\d{2})(?!\d)',path)
        if year and int(year[1]) <= date.today().year:
            years.add(int(year[1]))
    return years


def historical_url(year, category):
    venue = 'Catalunya' if year<2017 else 'Barcelona'
    series = category+'_Series' if category.startswith('GP') else 'Formula_'+category[-1]
    return f'https://en.wikipedia.org/wiki/{year}_{venue}_{series}_round'


def clean(cell):
    value = ' '.join(html.unescape(re.sub('<[^>]+>', ' ', cell)).split())
    return re.split(r'\s*(?:\{\{|\[|\.mw-parser-output|</span>)',value)[0].strip()


def history(raw, year, category):
    text = raw.decode('utf8')
    title = historical_url(year,category).split('/')[-1].replace('_',' ')
    if '<title>'+title not in text:
        raise ValueError('Prueba histórica distinta')
    stamp = re.search(r'\b(\d{1,2}) (April|May|June|July|August|September) '+str(year)+r'\b',clean_date(text))
    if not stamp:
        raise ValueError('Falta fecha')
    start = date(year,'April May June July August September'.split().index(stamp[2])+4,int(stamp[1]))
    if start.weekday()!=5:
        raise ValueError('Fecha histórica inesperada')
    races, sessions = [], {}
    numbers = defaultdict(Counter)
    for tb in re.findall(r'<table\b.*?</table>',text,re.S):
        lines = []
        for tr in re.findall(r'<tr\b.*?</tr>',tb,re.S):
            cells = [clean(c) for c in re.findall(r'<t[dh]\b[^>]*>(.*?)</t[dh]>',tr,re.S)]
            if len(cells)>=6 and cells[1].isdigit():
                lines.append(cells)
        if len(lines)<15:
            continue
        qualifying = ':' in lines[0][4]
        rows = []
        for cells in lines:
            pos, num, name, team = cells[:4]
            n = int(num)
            # Barcelona 2020 grid, Motorsport-Magazin, session 31153.
            if (year,category,name,n)==(2020,'Fórmula 3','Leonardo Pulcini',25):
                n=27
            numbers[name][n]+=1
            rows.append([n,name,team,'',pos,cells[4 if qualifying else 5]])
        if qualifying:
            sessions[QUAL]=rows
        else:
            races.append(rows)
    if len(races)!=(3 if year==2021 else 2):
        raise ValueError('Carreras incompletas')
    sessions[MAIN]=races.pop(-1 if year>=2021 else 0)
    for i,rows in enumerate(races,1):
        sessions[SPRINT if len(races)==1 else f'Sprint {i}']=rows
    for rows in sessions.values():
        for row in rows:
            votes=numbers[row[1]]
            if len(votes)>1:
                number,count=votes.most_common(1)[0]
                if count*2<=sum(votes.values()):
                    raise ValueError('Dorsal contradictorio')
                row[0]=number
    if year==2011 and category=='GP3' and QUAL not in sessions:
        # Times in milliseconds from Autosport, linked in the corresponding PDF.
        grid=[(26,98498),(18,98499),(20,98739),(17,98778),(3,98825),(31,98826),
              (7,98914),(19,98991),(25,99052),(2,99074),(21,99091),(10,99106),
              (9,99132),(8,99132),(23,99165),(4,99183),(5,99225),(1,99229),
              (24,99231),(28,99251),(12,99273),(6,99277),(11,99334),(22,99382),
              (14,99516),(15,99601),(16,99610),(27,99713),(29,100301),(30,109478)]
        roster={r[0]:r[:4] for r in sessions[MAIN]}
        sessions[QUAL]=[roster[n]+[str(i),f'1:{(ms-60000)/1000:.3f}']
                        for i,(n,ms) in enumerate(grid,1)]
    return start-timedelta(days=1),start+timedelta(days=1),sessions


def clean_date(text):
    return ' '.join(html.unescape(re.sub('<[^>]+>',' ',text)).split())


def validate(sessions):
    for rows in sessions.values():
        if len(rows)<15 or len({r[0] for r in rows})!=len(rows):
            raise ValueError('Dorsales incompletos o repetidos')
        if any(not (0<=r[0]<=999 and r[1] and r[2]) for r in rows):
            raise ValueError('Piloto incompleto')


def fetch(url):
    return download(Request(url,headers={'User-Agent':'OrganizandoFotos/1.0 (local racing photo archive; Python urllib)'}))


def official(raw,year,n):
    from app.services.racing_extra import formula_rows
    page=raw.decode('utf8').replace('\\"','"')
    if not re.search(fr'<title>{year} Barcelona FIA Formula {n} Race',page,re.I):
        raise ValueError('Prueba FIA distinta')
    dates=re.search(r'"startDate":"(\d{4}-\d\d-\d\d)","endDate":"(\d{4}-\d\d-\d\d)"',page)
    if not dates:
        raise ValueError('Sin fechas')
    start,end=map(date.fromisoformat,dates.groups())
    if start.year!=year or not 1<=(end-start).days<=4:
        raise ValueError('Fechas inesperadas')
    return start,end,{MAIN:formula_rows(raw)}


def fia_session(raw,label,main):
    names={r[0]:r[1] for r in main}
    rows=[]
    for _,cells in table(raw):
        if len(cells)<9 or not cells[1].isdigit():
            continue
        n=int(cells[1])
        pos=cells[0] if cells[0]!='999' else (cells[7] if cells[7].isalpha() else '–')
        team,time=(cells[3],cells[6]) if label==QUAL else (cells[4],cells[5])
        rows.append([n,names[n],team,'',pos,time])
    validate({label:rows})
    return rows


def sources(year,cat):
    n=cat[-1]
    if year<2026:
        return historical_url(year,cat),{}
    base='https://www.fia.com/events/'+('formula-2' if n=='2' else 'fia-formula-3')
    prefix=f'{base}-championship/season-{year}/barcelona-catalunya/'
    return (f'https://www.fiaformula{n}.com/en/racing/{year}/barcelona',
            {QUAL:prefix+'qualifying-classification',SPRINT:prefix+'sprint-race-classification'})


def expected(year,cat):
    labels={MAIN,SPRINT,QUAL}
    if year==2021:
        labels={MAIN,QUAL,'Sprint 1','Sprint 2'}
    return labels


def sync_one(year,cat,loader=fetch):
    source,extras=sources(year,cat)
    race=Classification.query.filter_by(source=source).first()
    versions=set()
    if race:
        versions={label for label, in db.session.query(RaceEdition.label).filter(
            RaceEdition.race_id==race.id,db.func.length(RaceEdition.content)>0)}
    originals={url for url, in db.session.query(RaceDocument.source).filter(
        RaceDocument.source.in_([source,*extras.values()]),db.func.length(RaceDocument.content)>0)}
    if expected(year,cat)<=versions and originals=={source,*extras.values()}:
        db.session.remove()
        return 0
    db.session.remove()
    def load(url):
        if url in originals:
            raw=RaceDocument.query.filter_by(source=url).one().content
            db.session.remove()
            return raw
        return loader(url)
    raw=load(source)
    if year<2026:
        start,end,sessions=history(raw,year,cat)
    else:
        start,end,sessions=official(raw,year,cat[-1])
    validate(sessions)
    documents={source:raw}
    for label,url in extras.items():
        try:
            page=load(url)
            sessions[label]=fia_session(page,label,sessions[MAIN])
            documents[url]=page
        except (OSError,ValueError,KeyError):
            log.warning('Sesión pendiente %s %s %s',year,cat,label)
    # Store one original per URL. Historical sessions share the same source.
    for url,page in documents.items():
        if b'<table' not in page or b'<tr' not in page:
            raise ValueError('HTML sin tablas')
        db.session.execute(insert(RaceDocument.__table__).values(
            source=url,kind='html',content=page).on_conflict_do_nothing(index_elements=['source']))
    db.session.execute(insert(Classification.__table__).values(source=source,start=start,end=end,
        event='Barcelona',circuit=BARCELONA,category=cat,mixed=False,
        participants=[r[:4] for r in sessions[MAIN]]).on_conflict_do_nothing(index_elements=['source']))
    race=Classification.query.filter_by(source=source).one()
    if race.category!=cat or race.start.year!=year:
        raise ValueError('Conflicto de prueba')
    count=0
    for label,rows in sessions.items():
        key=source if label==MAIN else extras.get(label,source+'#'+label.replace(' ','_'))
        if year==2011 and cat=='GP3' and label==QUAL:
            key='https://www.autosport.com/fia-f3/news/evans-tops-ultra-close-pole-fight-4446840/4446840/'
        if label in versions or RaceEdition.query.filter_by(source=key).first():
            continue
        with _lock:
            pdf=render(race,label,key.split('#')[0],rows)
        db.session.add(RaceEdition(race_id=race.id,source=key,label=label,
                                   participants=rows,content=pdf))
        count+=1
    db.session.commit()
    return count


def sync(loader=fetch):
    years=sorted(inventory_years(),reverse=True)
    db.session.remove()
    results={}
    for year in years:
        for cat in categories(year):
            try:
                results[year,cat]=sync_one(year,cat,loader)
            except Exception:
                results[year,cat]=None
                log.exception('No se pudo completar Barcelona %s %s',year,cat)
            finally:
                db.session.remove()
    return results


def start(app):
    import threading
    def watch():
        while True:
            try:
                with app.app_context():
                    sync()
            except Exception:
                app.logger.exception('Error al comprobar la documentación de Barcelona')
            threading.Event().wait(1800)
    threading.Thread(target=watch,daemon=True,name='racing-support-documents').start()
