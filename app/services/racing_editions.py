"""Versiones locales de consulta. Los originales se mantienen en racing_document."""
import io
import json
import re
from math import ceil
from pathlib import Path
from threading import Lock
from urllib.parse import urlparse

from reportlab.pdfgen import canvas
from reportlab.lib.colors import HexColor
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from sqlalchemy.dialects.sqlite import insert

from app import db
from app.models.racing import Classification, RaceDocument, RaceEdition
from app.services.racing_results import formula_rows, table

SESSIONS = {'practice/1': 'Libres 1', 'practice/2': 'Libres 2', 'practice/3': 'Libres 3',
            'qualifying': 'Clasificación', 'starting-grid': 'Parrilla de salida'}
_lock = Lock()


def entries(race, source, raw, kind):
    participants = race.participants
    times = {}
    if kind == 'html' and race.category in ('Fórmula 2','Fórmula 3','ELMS'):
        from app.services.racing_extra import endurance_rows, formula_rows as junior_rows
        return endurance_rows(raw) if race.category == 'ELMS' else junior_rows(raw)
    if kind == 'html':
        if source != race.source:
            participants = formula_rows(raw)
        for _, fields in table(raw):
            if len(fields) >= 5 and fields[1].isdigit():
                values = fields[4:]
                if source.endswith('race-result'):
                    value = values[1] if len(values) > 1 else ''
                elif source.endswith('qualifying') and len(values) >= 4:
                    value = ' / '.join(filter(None, values[:3]))
                else:
                    value = values[0]
                times[int(fields[1])] = [fields[0], value]
    elif kind == 'json':
        for item in json.loads(raw)['classification']:
            gap = (item.get('gap') or {}).get('first')
            value = item.get('time') or (str(gap) if gap else '')
            times[item['rider'].get('number')] = [item.get('position'), value]
    return [[*person, *times.get(person[0], ['', ''])] for person in participants]


def render(race, label, source, rows):
    stream = io.BytesIO()
    doc = canvas.Canvas(stream, pagesize=(595,842), pageCompression=1)
    doc.setTitle(f'{race.category} · {race.event} {race.start.year} · {label}')
    doc.setAuthor('Catálogo Racing')
    fonts = ['Helvetica','Helvetica-Bold']
    for directory, regular, bold in [('C:/Windows/Fonts','arial.ttf','arialbd.ttf'),
            ('/usr/share/fonts/truetype/dejavu','DejaVuSans.ttf','DejaVuSans-Bold.ttf')]:
        if (Path(directory)/regular).exists():
            fonts = ['RacingNormal','RacingBold']
            for name, file in zip(fonts, (regular,bold)):
                if name not in pdfmetrics.getRegisteredFontNames():
                    pdfmetrics.registerFont(TTFont(name, str(Path(directory)/file)))
            break

    def bar(x, y, w, h, color):
        doc.setFillColor(HexColor(color))
        doc.rect(x,y,w,h,stroke=0,fill=1)

    def text(x, y, width, value, size=9, bold=False, color='#152940'):
        value = ' '.join(str(value if value is not None else '').split()) or '–'
        font = fonts[int(bold)]
        size = min(size, width*size/max(1,pdfmetrics.stringWidth(value,font,size)))
        doc.setFont(font,size)
        doc.setFillColor(HexColor(color))
        doc.drawString(x,y,value)

    count = max(1,ceil(len(rows)/27))
    for page in range(count):
        bar(0,727,595,115,'#132740')
        bar(0,727,7,115,'#ff693b')
        text(30,814,530,f'RACING    /    {race.start.year}     •     {race.category.upper()}',10,True,'#ff996c')
        text(30,779,535,race.event+'  ·  '+label,21,True,'#ffffff')
        text(30,749,530,f'{race.circuit}     |     {race.start:%d/%m/%Y} – {race.end:%d/%m/%Y}',10,False,'#d7e6f4')
        columns = [(33,28),(66,35),(108,135),(250,172),(430,132)]
        bar(26,684,543,25,'#dfeaf3')
        for (x,w), title in zip(columns,['Pos.','Dorsal','Tripulación' if race.category == 'ELMS' else 'Piloto','Equipo / marca','Tiempo / diferencia']):
            text(x,692,w,title,9,True)
        for idx,(number,name,team,make,pos,time) in enumerate(rows[page*27:page*27+27]):
            y = 667-idx*22
            if idx%2: bar(26,y-6,543,22,'#f1f5f9')
            label_team = team if not make or make.lower() in team.lower() else team+' · '+make
            for i,((x,w),val) in enumerate(zip(columns,[pos,number,name,label_team,time])):
                text(x,y,w,val,9,i in (1,2),'#ac380e' if i==1 else '#152940')
        bar(26,76,543,1,'#bccedd')
        text(30,59,465,'Copia de consulta · Las fechas corresponden a la prueba. Guion = dato no disponible.',8)
        text(30,40,485,'Fuente · '+urlparse(source).netloc+'    /    Abrir documento original en línea',9,True,'#15548e')
        if source.startswith('https://'):
            doc.linkURL(source,(28,34,400,52),relative=0)
        text(515,40,50,f'{page+1} / {count}',9,True)
        doc.showPage()
    doc.save()
    return stream.getvalue()


def publish(race, source=None, raw=None, kind=None):
    source = source or race.source
    if db.session.query(RaceEdition.id).filter_by(source=source).first():
        return False
    if raw is None:
        original = RaceDocument.query.filter_by(source=source).first()
        if original:
            raw, kind = original.content, original.kind
    label = next((name for suffix,name in SESSIONS.items() if source.endswith('/'+suffix)), 'Resultados')
    rows = entries(race, source, raw, kind)
    if not rows:
        raise ValueError('Clasificación vacía')
    with _lock:
        content = render(race, label, source, rows)
    db.session.execute(insert(RaceEdition.__table__).values(
        race_id=race.id, source=source, label=label, participants=rows,
        content=content).on_conflict_do_nothing(index_elements=['source']))
    return True


def publish_session(url, raw):
    base = re.sub(r'/(practice/[123]|qualifying|starting-grid)$', '/race-result', url)
    race = Classification.query.filter_by(source=base).first()
    if race:
        publish(race, url, raw, 'html')


def complete_local():
    # Recupera también documentos que guardó un servidor de la versión anterior.
    saved = db.session.query(RaceEdition.source)
    for race in Classification.query.filter(~Classification.source.in_(saved)).all():
        publish(race)
        db.session.commit()
    missing = RaceDocument.query.filter(RaceDocument.kind == 'html', ~RaceDocument.source.in_(saved))
    for doc in missing.all():
        publish_session(doc.source, doc.content)
        db.session.commit()
