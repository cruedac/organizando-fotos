"""Consulta asistida de dorsales. Nunca se transmiten fotos ni rutas."""
import re
from collections import defaultdict

from sqlalchemy import and_, or_

from app import db
from app.models.multimedia import MultimediaFile as File, MultimediaMetadata as Meta
from app.models.racing import RaceDocument
from app.services import racing_results as results
from app.services.racing_vision import normalize, scope


def sessions(url, day, warnings):
    if not re.fullmatch(r'https://www\.formula1\.com/en/results/\d+/races/\d+/[\w-]+/race-result', url):
        return []
    output = []
    from app.services.racing_editions import SESSIONS
    for suffix in SESSIONS:
        source = url.rsplit('/', 1)[0] + '/' + suffix
        raw = db.session.query(RaceDocument.content).filter_by(source=source).scalar()
        db.session.remove()
        try:
            content = raw or results.download(source)
            rows = results.formula_rows(content)
            results.result(day, day, 'Fórmula 1', '', '', source, rows, content)
            if not raw:
                results.archive(source, content)
                from app.services.racing_editions import publish_session
                publish_session(source, content)
                db.session.commit()
            output.extend((source, row) for row in rows)
        except (OSError, ValueError, TimeoutError):
            warnings.append('No se pudo consultar ' + suffix + '.')
    return output


def investigate(finding, number):
    rows = db.session.query(File.folder_path, Meta.captured_at).outerjoin(Meta, and_(
        Meta.path == File.path, Meta.origin == 'embedded',
        or_(Meta.sha256 == File.sha256, and_(Meta.sha256.is_(None),
            Meta.size_bytes == File.size_bytes, Meta.mtime_ns == File.mtime_ns))
    )).filter(File.sha256 == finding.sha256, File.status == 'indexed', File.media_type == 'image').all()
    dates = {stamp.date() for _, stamp in rows if stamp}
    if len(dates) != 1:
        return dict(message='Falta una fecha de captura fiable o las copias tienen fechas distintas.')
    day = dates.pop()
    if finding.season and day.year != finding.season:
        return dict(message='La fecha de captura contradice la temporada. Revisa la fecha antes de asignar piloto.')
    if any(re.search(r'\b(?:tests?|irta)\b', path, re.I) for path, _ in rows):
        return dict(message='Posibles pruebas privadas. La clasificación de carrera no acredita quién condujo.')
    labels = {label[1] for path, _ in rows if (label := scope(path))}
    category = finding.category or (labels.pop() if len(labels) == 1 else None)
    if category not in ('GP2', 'GP3', 'Fórmula 1', 'Fórmula 2', 'Fórmula 3', 'ELMS', 'WorldSBK', results.WORLD, 'MotoGP', 'Moto2', 'Moto3', 'MotoE',
                        '125 cc', '250 cc', '500 cc'):
        return dict(message='Falta una categoría compatible para consultar las clasificaciones.')
    make = normalize(finding.manufacturer or '')
    warnings = []
    candidates = defaultdict(list)
    records = results.lookup(day, category, {})
    if not records:
        return dict(message=f'Sin clasificación disponible para {category} el {day:%d/%m/%Y}. Comprueba la fecha y la conexión.')
    for label, event, circuit, source, participant in records:
        candidates[tuple(participant) + (label, event, circuit)].append(source)
    if category == 'ELMS':
        crews = [f'{team} · {car} · {crew}' for (n, crew, team, car, *_) in candidates if n == number]
        return dict(message=f'ELMS · #{number} · Tripulación inscrita. El dorsal identifica al coche, no al piloto al volante.',
                    warnings=crews or ['Dorsal ausente de los resultados.'])
    if category == 'Fórmula 1':
        for label, event, circuit, source in sorted({row[:4] for row in records}):
            for link, participant in sessions(source, day, warnings):
                candidates[tuple(participant) + (label, event, circuit)].append(link)
    choices, alternatives = [], []
    for (n, name, team, brand, label, event, circuit), sources in candidates.items():
        match = make and make in (normalize(brand), normalize(team))
        if n == number:
            choices.append(dict(name=name, team=team, number=n, category=label, event=event,
                                circuit=circuit, sources=sources, conflict=bool(make and not match)))
        elif match:
            alternatives.append(f'#{n} {name} ({team})')
    if not choices:
        warnings.append('El dorsal no figura en las clasificaciones consultadas.')
    elif len(choices) > 1:
        warnings.append('Hay varias coincidencias. Comprueba la sesión y la categoría.')
    if not choices or any(c['conflict'] for c in choices):
        if alternatives:
            warnings.append('Otros dorsales de la marca detectada · ' + ', '.join(sorted(set(alternatives))))
    return dict(message=f'{day:%d/%m/%Y} · {category} · Dorsal {number}. Verifica la sesión y el coche o moto.',
                choices=choices, warnings=warnings)
