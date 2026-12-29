"""Resultados de Barcelona. Las tripulaciones de resistencia no son pilotos individuales."""
import json
import re
from datetime import date, timedelta

from app.services.racing_results import BARCELONA, download, result, table

EXTRA = ('Fórmula 2', 'Fórmula 3', 'ELMS')


def formula_rows(raw):
    page = raw.decode('utf8').replace('\\"', '"')
    start = re.search(r'"text":"Feature Race".{0,240}?"results":(?=\[)', page)
    if not start:
        return []
    entries, _ = json.JSONDecoder().raw_decode(page[start.end():])
    return [[int(item['racingNumber']), ' '.join((item['driverFirstName'], item['driverLastName'])),
             item['teamName'], '', item.get('displayPosition'), item.get('displayTime')]
            for item in entries if item.get('version') == 'Final']


def endurance_rows(raw):
    rows = []
    for _, cells in table(raw):
        if len(cells) < 7:
            continue
        ranked = cells[1].isdigit()
        if not ranked and cells[0].isdigit() and '/' in cells[1]:
            cells = [''] + cells
        if not cells[1].isdigit() or '/' not in cells[2]:
            continue
        pos = re.match(r'\d+', cells[0])
        rows.append([int(cells[1]), cells[2], cells[4], cells[3],
                     pos[0] if pos else '', cells[6] if ':' in cells[6] else ''])
    return rows


def barcelona(day, category):
    if day.weekday() < 4:
        return []
    end = day + timedelta(days=6-day.weekday())
    start = end - timedelta(days=2)
    if category == 'ELMS':
        source = f'https://www.racingsportscars.com/results/Barcelona-{end}.html'
        raw = download(source)
        if b'European Le Mans Series' not in raw or b'4 Hours of Barcelona' not in raw:
            return []
        rows = endurance_rows(raw)
        event = '4 Horas de Barcelona'
    else:
        if category not in EXTRA[:2] or day.year < (2017 if category == EXTRA[0] else 2019):
            return []
        source = f'https://www.fiaformula{category[-1]}.com/en/racing/{day.year}/barcelona'
        raw = download(source)
        page = raw.decode('utf8').replace('\\"', '"')
        dates = re.search(r'"startDate":"(\d{4}-\d\d-\d\d)","endDate":"(\d{4}-\d\d-\d\d)"', page)
        if not dates:
            return []
        start, end = map(date.fromisoformat, dates.groups())
        if not start <= day <= end or (end-start).days > 4:
            return []
        rows = formula_rows(raw)
        event = 'Barcelona · Carrera principal'
    if not rows:
        return []
    return [result(start, end, category, event, BARCELONA, source, [r[:4] for r in rows], raw)]
