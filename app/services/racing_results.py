"""Clasificaciones públicas. Solo se solicitan calendarios y resultados deportivos."""
import html
import io
import json
import logging
import re
from datetime import date, timedelta
from urllib.request import urlopen

from sqlalchemy.dialects.sqlite import insert

from app import db
from app.models.racing import Classification, RaceDocument, RaceEntry, RaceEvent, Rider

F1 = 'https://www.formula1.com'
MOTO = 'https://api.motogp.pulselive.com/motogp/v1/results/'
MONTHS = 'Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec'.split()
WORLD = 'Mundial de motociclismo'
BARCELONA = 'Circuit de Barcelona-Catalunya'


def download(url):
    with urlopen(url, timeout=9) as response:
        data = response.read(8_000_001)
    if len(data) > 8_000_000:
        raise ValueError('Clasificación demasiado grande')
    return data


def archive(source, raw):
    if raw.startswith(b'%PDF-'):
        kind = 'pdf'
    elif raw.lstrip().startswith(b'{') and json.loads(raw).get('classification'):
        kind = 'json'
    elif b'<table' in raw.lower() and b'<tr' in raw.lower():
        kind = 'html'
    else:
        raise ValueError('Documento de clasificación no reconocido')
    db.session.execute(insert(RaceDocument.__table__).values(
        source=source, kind=kind, content=raw).on_conflict_do_nothing(index_elements=['source']))


def table(raw):
    page = raw.decode('utf8')
    for row in re.findall(r'<tr\b.*?</tr>', page, re.S):
        cells = [' '.join(html.unescape(re.sub('<[^>]*>', ' ', cell)).split())
                 for cell in re.findall(r'<td\b.*?</td>', row, re.S)]
        if cells:
            yield row, cells


def result(start, end, category, event, circuit, source, rows, raw):
    if len(rows) < 6 or len({r[0] for r in rows}) != len(rows):
        raise ValueError('Clasificación incompleta o con dorsales repetidos')
    if any(not (0 <= n <= 999 and name.strip() and team.strip()) for n, name, team, _ in rows):
        raise ValueError('Datos de participante incompletos')
    return dict(start=start, end=end, category=category, event=event, circuit=circuit,
                source=source, participants=rows, document=raw)


def formula_rows(raw):
    rows = []
    for _, fields in table(raw):
        if len(fields) >= 4 and fields[1].isdigit():
            name = re.sub(r' [A-Z]{3}$', '', fields[2])
            team = fields[3]
            make = re.sub(r' (?:Honda|Mercedes|Ferrari|Renault|Cosworth|BMW)\b.*', '', team)
            rows.append([int(fields[1]), name, team, make])
    return rows


def formula(day):
    year = day.year
    for row, cells in table(download(f'{F1}/en/results/{year}/races')):
        link = re.search(fr'href="(/en/results/{year}/races/\d+/[\w-]+/race-result)"', row)
        if not link or len(cells) < 2:
            continue
        parts = cells[1].split()
        month = next((MONTHS.index(x)+1 for x in parts if x in MONTHS), None)
        if not month:
            continue
        end = date(year, month, int(next(x for x in parts if x.isdigit() and len(x) <= 2)))
        start = end - timedelta(days=2)
        if not start <= day <= end:
            continue
        url = F1 + link[1]
        raw = download(url)
        rows = formula_rows(raw)
        event, circuit = 'GP ' + cells[0], cells[0]
        if cells[0] in ('Spain', 'Barcelona-Catalunya', 'Barcelona') and 1991 <= year <= 2025:
            event, circuit = 'GP de España', BARCELONA
        return [result(start, end, 'Fórmula 1', event, circuit, url, rows, raw)]
    return []


def historical_classification(session, year, code):
    """En las temporadas antiguas, los dorsales solo constan en el PDF oficial."""
    from pypdf import PdfReader
    url = ((session.get('session_files') or {}).get('classification') or {}).get('url', '')
    if not re.fullmatch(fr'https://resources\.motogp\.com/files/results/{year}/'
                        fr'(?:[\w-]+/{re.escape(code)}|{re.escape(code)}/[\w-]+)/RAC/Classification\.pdf',
                        url, re.I):
        raise ValueError('Sin PDF oficial para esta carrera')
    raw = download(url)
    page = PdfReader(io.BytesIO(raw)).pages[0]
    rows = []
    for line in page.extract_text(extraction_mode='layout').splitlines():
        # Posición, puntos opcionales, dorsal, nombre, nacionalidad, equipo y marca.
        match = re.match(r"^\s*(\d{1,2})\s+(?:\d{1,2}\s+)?(\d{1,3})\s+"
                         r"([^\d]+?)\s{2,}[A-Z]{3}\s+(.+?)\s{2,}([A-Z][A-Z0-9.-]+)\s+\d+'", line)
        if match:
            _, number, name, team, make = match.groups()
            rows.append([int(number), ' '.join(name.split()), team.strip(),
                         make if len(make) <= 3 else make.title()])
    return url, raw, rows


def moto_rows(raw):
    rows = []
    for item in json.loads(raw).get('classification') or []:
        rider = item.get('rider') or {}
        number, name = rider.get('number'), rider.get('full_name')
        team = (item.get('team') or {}).get('name')
        make = (item.get('constructor') or {}).get('name')
        if re.fullmatch('[0-9]{1,3}', str(number)) and name and team and make:
            rows.append([int(number), name, team, make])
    return rows


def motorbikes(day, category):
    def get(path):
        return json.loads(download(MOTO + path))

    season = next(s['id'] for s in get('seasons') if s['year'] == day.year)
    events = get(f'events?seasonUuid={season}&isFinished=true')
    matches = [e for e in events if not e.get('test') and
               e['date_start'][:10] <= day.isoformat() <= e['date_end'][:10]]
    if len(matches) != 1:
        return []
    event = matches[0]
    output = []
    for group in get('categories?seasonUuid=' + season):
        label = group['name'].rstrip('®™').strip()
        label = re.sub(r'^(\d+)cc$', r'\1 cc', label, flags=re.I)
        if label not in ('MotoGP', 'Moto2', 'Moto3', 'MotoE', '125 cc', '250 cc', '500 cc'):
            continue
        if category not in (WORLD, label):
            continue
        sessions = get(f"sessions?eventUuid={event['id']}&categoryUuid={group['id']}")
        races = [s for s in sessions if s['type'] == 'RAC']
        if label == 'MotoE' and races:
            races = sorted(races, key=lambda x: x.get('number') or 1)[:1]
        if len(races) != 1:
            continue
        path = f"session/{races[0]['id']}/classification"
        raw = download(MOTO + path)
        source = MOTO + path
        rows = moto_rows(raw)
        if len(rows) < 6:
            try:
                source, raw, rows = historical_classification(races[0], day.year, event['short_name'])
            except Exception:
                logging.getLogger(__name__).warning('No se pudo leer %s %s', day, label, exc_info=True)
                continue
        if len(rows) < 6:
            continue
        cat = event['short_name'] == 'CAT'
        output.append(result(date.fromisoformat(event['date_start'][:10]),
                             date.fromisoformat(event['date_end'][:10]), label,
                             'GP de Catalunya' if cat else event['name'],
                             BARCELONA if cat else event['circuit']['name'], source, rows, raw))
    return output


def superbikes(day):
    from pypdf import PdfReader
    # El archivo actual de WorldSBK corresponde a las rondas de Catalunya.
    url = f'https://resources.worldsbk.com/files/results/{day.year}/CAT/SBK/001/CLA/Results.pdf'
    raw = download(url)
    page = PdfReader(io.BytesIO(raw)).pages[0]
    text = page.extract_text(extraction_mode='layout')
    dates = re.search(r'(\d{1,2})\s*-\s*(\d{1,2})\s+([A-Za-z]+)\s+(\d{4})', text)
    if not dates or int(dates[4]) != day.year or 'WorldSBK' not in text or 'Barcelona' not in text:
        raise ValueError('Cabecera de WorldSBK desconocida')
    month = MONTHS.index(dates[3][:3]) + 1
    start, end = [date(day.year, month, int(dates[i])) for i in (1, 2)]
    if not start <= day <= end:
        return []
    cells = []

    def collect(text, cm, tm, font, size):
        if text.strip():
            cells.append((tm[4], tm[5], text.strip()))

    page.extract_text(visitor_text=collect)
    rows = []
    # El orden interno de los textos cambia entre ediciones. Leer por columnas.
    for x, y, number in cells:
        if not (60 <= x < 73 and number.isdigit()):
            continue

        def column(left, right):
            return ' '.join(t for a, b, t in sorted(cells) if left <= a < right and abs(b-y) < 3)

        name = column(73, 145)
        team = column(158, 255)
        bike = column(260, 310)
        if not column(145, 158):  # En 2021 el PDF concatena el país detrás del equipo.
            team = re.sub(r'[A-Z]{3}$', '', team)
        if re.match(r'^[A-Z]\. ', name) and team and bike:
            rows.append([int(number), name.title(), team.strip(), bike.split()[0]])
    return [result(start, end, 'WorldSBK', 'Catalunya Round', BARCELONA, url, rows, raw)]


def lookup(day, category, cache):
    key = day, category
    if key in cache:
        return cache[key]
    cache[key] = []
    query = Classification.query.filter(Classification.start <= day, Classification.end >= day)
    labels = ['MotoGP', 'Moto2', 'Moto3', 'MotoE', '125 cc', '250 cc', '500 cc']
    if category == WORLD:
        query = query.filter(Classification.category.in_(labels), Classification.mixed.is_(True))
    else:
        query = query.filter_by(category=category)
    records = query.all()
    if not records:
        db.session.remove()  # No mantener la base abierta durante la descarga.
        try:
            if category == 'Fórmula 1':
                data = formula(day)
            elif category in ('GP2','GP3'):
                return []
            elif category in ('Fórmula 2', 'Fórmula 3', 'ELMS'):
                from app.services.racing_extra import barcelona
                data = barcelona(day, category)
            elif category == 'WorldSBK':
                data = superbikes(day)
            else:
                data = motorbikes(day, category)
        except Exception:
            logging.getLogger(__name__).exception('Sin clasificación para %s, %s', day, category)
            return []
        for values in data:
            values = values.copy()
            raw = values.pop('document', None)
            if raw:
                archive(values['source'], raw)
            stmt = insert(Classification.__table__).values(**values, mixed=category == WORLD)
            if category == WORLD:
                stmt = stmt.on_conflict_do_update(index_elements=['source'], set_={'mixed': True})
            else:
                stmt = stmt.on_conflict_do_nothing()
            db.session.execute(stmt)
        db.session.commit()
        records = query.all()
        from app.services.racing_editions import publish
        for record in records:
            publish(record)
        db.session.commit()
        if category == 'Fórmula 1' and records:
            from app.services.racing_investigation import sessions
            for source in [r.source for r in records]:
                sessions(source, day, [])
            records = query.all()
    cache[key] = [(r.category, r.event, r.circuit, r.source, p)
                  for r in records for p in r.participants]
    return cache[key]


def participation(year, row, normalize):
    category, event, circuit, _, (number, name, team, make) = row
    if category == 'ELMS':
        return None
    race = RaceEvent.query.filter_by(season=year, name=event, circuit=circuit, category=category).first()
    if not race:
        race = RaceEvent(season=year, name=event, circuit=circuit, category=category)
        db.session.add(race)
        db.session.flush()
    entry = RaceEntry.query.filter_by(event_id=race.id, number=number).first()
    short = re.match(r'^([A-Z])\.\s*(.+)', name)
    def same(person):
        if short:
            return (normalize(person.name).startswith(normalize(short[1])) and
                    normalize(person.name.partition(' ')[2]) == normalize(short[2]))
        return normalize(person.name) == normalize(name)
    if entry:
        return entry if same(db.session.get(Rider, entry.rider_id)) else None
    people = [person for person in Rider.query.all() if same(person)]
    if len(people) > 1:
        return None
    if people:
        person = people[0]
        if RaceEntry.query.filter_by(event_id=race.id, rider_id=person.id).first():
            return None
    else:
        person = Rider(name=name)
        db.session.add(person)
        db.session.flush()
    entry = RaceEntry(event_id=race.id, rider_id=person.id, number=number, team=team, manufacturer=make)
    db.session.add(entry)
    db.session.flush()
    return entry
