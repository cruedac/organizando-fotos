"""Estado de revisión derivado. Nunca sustituye la decisión original."""
import re
from collections import defaultdict

from app import db
from app.models.racing import RaceEntry, RaceEvent, Rider, RiderPhoto
from app.models.racing_finding import RaceFinding
from app.services.racing_vision import normalize


def numbers(number, description):
    values = set()
    if number:
        values.update(int(n) for n in re.findall(r'(?<!\d)\d{1,3}(?!\d)', number))
    text = description or ''
    if text.startswith('Textos y posibles dorsales en '):
        for part in text.partition(':')[2].split('·')[0].split(','):
            if re.fullmatch(r'#?\d{1,3}', part.strip()):
                values.add(int(part.strip().lstrip('#')))
    values.update(int(n) for n in re.findall(r'#(\d{1,3})\b', text))
    return values


def linked_findings(digest=None, additional=None):
    """Solo se aparta un hallazgo si se cubren todos sus indicios de piloto."""
    query = db.session.query(
        RaceFinding.id, RaceFinding.number, RaceFinding.description, RaceFinding.driver,
        RaceEntry.number, Rider.name, RiderPhoto.status, RaceFinding.category, RaceEvent.category
    ).select_from(RaceFinding).join(RiderPhoto, RiderPhoto.sha256 == RaceFinding.sha256).join(
        RaceEntry, RaceEntry.id == RiderPhoto.entry_id).join(Rider, Rider.id == RaceEntry.rider_id
    ).join(RaceEvent, RaceEvent.id == RaceEntry.event_id).filter(
        RaceFinding.status == 'pending', RiderPhoto.status.in_(['confirmed','pending']),
        (RaceFinding.season.is_(None)) | (RaceFinding.season == RaceEvent.season))
    if digest:
        query = query.filter(RaceFinding.sha256 == digest)
    by_id = defaultdict(list)
    for ident, number, description, driver, n, name, status, category, event_category in query:
        if category and category not in ('Sin categoría', 'Mundial de motociclismo') and normalize(category) != normalize(event_category):
            continue
        if driver and driver.strip() and normalize(driver) != normalize(name):
            continue
        by_id[ident].append((number, description, n, status))
    linked = {}
    for ident, matches in by_id.items():
        required = numbers(*matches[0][:2])
        confirmed = {n for _,_,n,status in matches if status == 'confirmed'}
        available = {n for _,_,n,_ in matches}
        if required - available:
            if additional is not None:
                additional[ident] = sorted(required - available)
            continue
        linked[ident] = 'resolved' if confirmed and required <= confirmed else 'linked'
    return linked
