"""Lectura local de dorsales. Nunca se envían imágenes a un servicio remoto."""
from datetime import datetime
import hashlib
import io
import re
import unicodedata

from PIL import Image, ImageOps
from sqlalchemy.dialects.sqlite import insert

from app import db
from app.services.racing_clues import SPONSORS, sponsor_clue
from app.models.multimedia import MultimediaFile, MultimediaMetadata
from app.models.racing import RaceEntry, RaceEvent, Rider, RiderPhoto
from app.models.racing_finding import record_finding
from app.services.duplicate_review import validated_media_path
from app.services.racing_results import lookup, participation, WORLD
from config import RAW_EXTENSIONS


def normalize(text):
    text = unicodedata.normalize('NFKD', text).encode('ascii', 'ignore').decode()
    return re.sub('[^a-z0-9]', '', text.lower())


def scope(folder):
    parts = re.split(r'[\\/]', folder.lower())
    if any(re.fullmatch(r'(?:\d+[- ]+)?(?:gp2|gp3|f4|r7|ssp|spp|spp300|ssp300|'
                        r'supersport|porsche|clio|maserati|leon|results|facebook|instagram|web|insta)', p)
           for p in parts):
        return None
    year = re.search(r'temporada[ _-]+(\d{4})', folder, re.I)
    if not year:
        return None
    year = int(year[1])
    if any(re.search(r'(?<![a-z])moto[ _-]*e(?![a-z])', part) for part in parts):
        return year, 'MotoE'
    for part in reversed(parts):
        if re.search(r'(?<![a-z0-9])(?:elms|european[ _-]+le[ _-]+mans[ _-]+series)(?![a-z0-9])', part):
            return year, 'ELMS'
        formula = re.search(r'(?<![a-z0-9])f(?:[oó]rmula)?[ _-]*([23])(?![a-z0-9])', part)
        if formula:
            if ',' in part or re.search(r'\b(?:gt|leon|f1)\b', part):
                return None
            return year, 'Fórmula ' + formula[1]
    if parts[-1] == '01-montmelo' and year == 2012 and '06-junio' in parts:
        return year, 'Mundial de motociclismo'
    path = normalize(folder)
    if re.search('superbike|sbk', path):
        return year, 'WorldSBK'
    if re.search(r'(?:^|[^a-z]|test)f[ _-]?1(?!\d)|f[oó]rmula[ _-]?1(?!\d)', folder, re.I):
        return year, 'Fórmula 1'
    if re.search('motogp|granpremiomotos|granpremiodecatalunyamotociclismo|irta|montmeloporvalencia|moto[23]', path):
        for part in reversed(parts):
            label = normalize(part)
            if label in ('125', '250', '500', '125cc', '250cc', '500cc'):
                return year, label[:3] + ' cc'
            if 'moto2' in label or 'moto3' in label:
                return year, 'Moto2' if 'moto2' in label else 'Moto3'
        return year, 'Mundial de motociclismo'
    return None


def load_image(path, digest, limit):
    # Decodificar exactamente los mismos bytes cuyo SHA se ha comprobado.
    content = path.read_bytes()
    if hashlib.sha256(content).hexdigest() != digest:
        raise ValueError('El SHA-256 ha cambiado. Actualiza el inventario.')
    stream = io.BytesIO(content)
    if path.suffix.lower() in RAW_EXTENSIONS:
        import rawpy
        with rawpy.imread(stream) as raw:
            if raw.sizes.width * raw.sizes.height > limit:
                raise ValueError('RAW demasiado grande')
            try:
                thumb = raw.extract_thumb()
                if thumb.format == rawpy.ThumbFormat.JPEG:
                    stream = io.BytesIO(thumb.data)
                else:
                    return Image.fromarray(thumb.data)
            except (rawpy.LibRawNoThumbnailError, rawpy.LibRawUnsupportedThumbnailError):
                return Image.fromarray(raw.postprocess(half_size=True, use_camera_wb=True))
    with Image.open(stream) as image:
        if image.width * image.height > limit:
            raise ValueError('Imagen demasiado grande')
        exif = image.getexif()
        timestamp = exif.get_ifd(34665).get(36867) or exif.get(306)
        image.info['race_date'] = timestamp
        image.thumbnail((3600, 3600))
        return ImageOps.exif_transpose(image).convert('RGB')


class LocalReader:
    def __init__(self):
        import cv2
        from rapidocr_onnxruntime import RapidOCR
        cv2.setNumThreads(2)
        self.references = {}
        self.library = {}
        self.bursts = {}
        self.classifications = {}
        self.reader = RapidOCR(intra_op_num_threads=2, inter_op_num_threads=1,
                               det_limit_type='max', det_limit_side_len=1440)

    def __call__(self, image):
        from app.services.racing_clues import read_image
        return read_image(self.reader, image)


def features(image):
    import cv2
    import numpy as np
    # El centro reduce el peso de vallas, gradas y publicidad fija.
    w, h = image.size
    crop = image.crop((w//8, h//5, 7*w//8, 4*h//5))
    crop.thumbnail((1200, 900))
    grey = np.asarray(crop.convert('L'))
    points, descriptors = cv2.SIFT_create(nfeatures=900).detectAndCompute(grey, None)
    if descriptors is None or len(points) < 30:
        return None
    return np.float32([p.pt for p in points]), descriptors


def agreement(a, b, burst=False):
    """Descarta coincidencias aisladas o del mismo fondo estático."""
    import cv2
    import numpy as np
    if a is None or b is None:
        return 0
    pairs = cv2.BFMatcher().knnMatch(a[1], b[1], k=2)
    good = [m for m, n in pairs if m.distance < .67 * n.distance]
    if len(good) < 24:
        return 0
    left = a[0][[m.queryIdx for m in good]]
    right = b[0][[m.trainIdx for m in good]]
    transform, mask = cv2.estimateAffinePartial2D(left, right, ransacReprojThreshold=4)
    if transform is None:
        return 0
    keep = mask.ravel().astype(bool)
    if keep.sum() < 24 or (keep.mean() < .55 and not (
            burst and keep.sum() >= 45 and keep.mean() >= .33)):
        return 0
    if not .65 < np.hypot(*transform[0, :2]) < 1.55:
        return 0
    if np.median(np.linalg.norm(left[keep]-right[keep], axis=1)) < 6:
        return 0
    if min(np.ptp(left[keep], axis=0)) < 55:
        return 0
    return int(keep.sum())


def same_burst(left, right, stamp, other_stamp):
    if left.folder_path != right.folder_path or not stamp or not other_stamp:
        return False
    try:
        times = [datetime.strptime(t, '%Y:%m:%d %H:%M:%S') for t in (stamp, other_stamp)]
    except (ValueError, TypeError):
        return False
    if abs((times[0]-times[1]).total_seconds()) > 3:
        return False
    ids = [re.fullmatch(r'(.*?)(\d+)\.[^.]+', f.filename.lower()) for f in (left, right)]
    return bool(all(ids) and ids[0][1] == ids[1][1] and 0 < abs(int(ids[0][2])-int(ids[1][2])) <= 5)


def burst_readings(reader, photo, image, results, texts):
    # Compartir solo la lectura directa, nunca una propuesta de identidad ni otra lectura heredada.
    if not results or not hasattr(reader, 'bursts') or not hasattr(texts, 'pairs'):
        return
    from types import SimpleNamespace
    stamp = image.info.get('race_date')
    if not stamp:
        return
    words = {normalize(t) for t in texts}
    distinctive = {normalize(s) for s in SPONSORS if len(normalize(s)) >= 5} & words
    if not distinctive:
        return
    # El patrocinador debe pertenecer al equipo de la clasificación de esta prueba.
    options = [(str(row[-1][0]), word) for row in results for word in distinctive
               if word in normalize(row[-1][2])]
    if not options:
        return
    direct = set(texts.pairs) | {str(n) for n in texts.votes}
    identity = SimpleNamespace(folder_path=photo.folder_path, filename=photo.filename)
    if direct:
        supported = {(n, word) for n, word in options if n in direct}
        if len(supported) == 1:
            if len(reader.bursts) >= 32:
                reader.bursts.pop(next(iter(reader.bursts)))
            reader.bursts[photo.sha256] = (identity, stamp, supported.pop(), texts.colors, features(image))
        return
    matches = {}
    query = None
    for other, when, pair, colors, points in reader.bursts.values():
        if (pair not in options or not colors & texts.colors or
                not same_burst(identity, other, stamp, when)):
            continue
        if query is None:
            query = features(image)
        score = agreement(points, query, burst=True)
        if score >= 45:
            matches[pair[0]] = (other.filename, score)
    if len(matches) == 1:
        # La ráfaga aporta contexto para revisión, nunca cifras de la foto actual.
        number, (filename, score) = matches.popitem()
        texts.burst = (filename, score, int(number))


def team_key(team):
    """Unificar únicamente el sufijo genérico Team en las fichas confirmadas."""
    return normalize(re.sub(r'(?i)\s+team\s*$', '', team or ''))


def reference_match(reader, photo, image, app, year, category, results, texts):
    """Solo se admiten fotos confirmadas de un único piloto."""
    if not hasattr(reader, 'references') or len(getattr(texts, 'votes', {})) != 1:
        return None
    from app.services.racing_clues import palette
    allowed = {e.id for e, _, _ in entries(photo.folder_path, year, category)}
    # La clasificación fija la prueba. No copiar una inscripción de otra carrera.
    events = {(cat, event, circuit) for cat, event, circuit, _, _ in results}
    if events:
        allowed = {entry_id for entry_id, cat, event, circuit in db.session.query(
            RaceEntry.id, RaceEvent.category, RaceEvent.name, RaceEvent.circuit
        ).join(RaceEvent, RaceEntry.event_id == RaceEvent.id).filter(
            RaceEvent.season == year) if (cat, event, circuit) in events}
    # Confirmed library by season, class, number, rider and team. Recomputed
    # membership excludes withdrawn approvals even within the same batch.
    profiles = {}
    if results and hasattr(reader, 'library'):
        number = next(iter(texts.votes))
        keys = {(cat, n, normalize(name), team_key(team)) for cat, _, _, _, (n,name,team,_) in results
                if n == number and team}
        for entry, cat, name in db.session.query(RaceEntry, RaceEvent.category, Rider.name).select_from(
                RaceEntry).join(RaceEvent, RaceEntry.event_id == RaceEvent.id).join(
                Rider, RaceEntry.rider_id == Rider.id).filter(
                RaceEvent.season == year, RaceEntry.number == number):
            key = cat, number, normalize(name), team_key(entry.team)
            if key in keys:
                profiles[entry.id] = (year, *key)
        allowed = set(profiles)
    if not allowed:
        return None
    candidates = db.session.query(MultimediaFile, RiderPhoto.entry_id).join(
        RiderPhoto, MultimediaFile.sha256 == RiderPhoto.sha256
    ).filter(RiderPhoto.entry_id.in_(allowed),
             db.func.lower(MultimediaFile.status) == 'indexed', MultimediaFile.sha256 != photo.sha256,
             RiderPhoto.status == 'confirmed',
             ~RiderPhoto.sha256.in_(db.session.query(RiderPhoto.sha256).filter(
                 RiderPhoto.status != 'rejected').group_by(RiderPhoto.sha256).having(
                     db.func.count() > 1))
    ).order_by((MultimediaFile.folder_path == photo.folder_path).desc(),
               db.func.abs(MultimediaFile.id - photo.id)).all()
    if not candidates:
        return None
    query = features(image)
    if query is None:
        return None
    colors = getattr(texts, 'colors', set())
    scores = {}
    checked = set()
    for ref, entry_id in candidates:
        if ref.sha256 in checked:
            continue
        if len(checked) >= 24:
            break
        checked.add(ref.sha256)
        if entry_id in profiles:
            # Cache only fingerprints, never approvals. Original paths remain in inventory.
            if profiles[entry_id] not in reader.library and len(reader.library) >= 24:
                reader.library.pop(next(iter(reader.library)))
            cache = reader.library.setdefault(profiles[entry_id], {})
            limit = 6
        else:
            cache, limit = reader.references, 96
        if ref.sha256 not in cache:
            try:
                path = validated_media_path(app.config, ref)
                with load_image(path, ref.sha256, app.config.get('VISUAL_MAX_IMAGE_PIXELS', 40000000)) as im:
                    template = features(im), palette(im), im.info.get('race_date')
            except (ValueError, OSError, Image.DecompressionBombError):
                continue
            if len(cache) >= limit:
                cache.pop(next(iter(cache)))
            cache[ref.sha256] = template
        template, ref_colors, stamp = cache[ref.sha256]
        burst = same_burst(photo, ref, image.info.get('race_date'), stamp)
        shared = colors & ref_colors
        if colors and ref_colors and not shared:
            continue
        other_folder = photo.folder_path != ref.folder_path
        score = agreement(query, template, burst)
        threshold = 60 if other_folder else 28 if burst and shared else 40
        if score >= threshold and score > scores.get(entry_id, (0,))[0]:
            context = 'ráfaga' if burst else 'otra carpeta de la prueba' if other_folder else 'misma carpeta'
            scores[entry_id] = (score, ref.filename, ref.sha256, context)
    ranked = sorted(scores.items(), key=lambda row: row[1][0], reverse=True)
    if not ranked or (len(ranked) > 1 and ranked[0][1][0] < 2 * ranked[1][1][0]):
        return None
    return ranked[0]


def entries(folder, year, category):
    # El evento debe estar documentado en esta misma carpeta, no solo en el año.
    anchors = db.session.query(RaceEntry.event_id).join(
        RiderPhoto, RaceEntry.id == RiderPhoto.entry_id).join(
        MultimediaFile, MultimediaFile.sha256 == RiderPhoto.sha256).filter(
        MultimediaFile.folder_path == folder, MultimediaFile.status == 'indexed',
        RiderPhoto.status != 'rejected').distinct()
    categories = [category]
    if category == 'Mundial de motociclismo':
        categories = ['MotoGP', 'Moto2', 'Moto3', 'MotoE', '500 cc', '250 cc', '125 cc']
    return db.session.query(RaceEntry, Rider.name, RaceEvent.category).join(
        RaceEvent, RaceEntry.event_id == RaceEvent.id).join(Rider, Rider.id == RaceEntry.rider_id
    ).filter(RaceEvent.id.in_(anchors), RaceEvent.season == year if year else True,
             RaceEvent.category.in_(categories) if category != 'Sin categoría' else True,
             ~RaceEvent.name.ilike('%test%')).all()


MAKES = ('Aprilia', 'Ducati', 'Honda', 'Yamaha', 'Kawasaki', 'Suzuki', 'KTM', 'BMW',
         'Ferrari', 'Mercedes', 'McLaren', 'Aston Martin', 'Williams', 'Alpine',
         'Sauber', 'Haas', 'Renault')
SKIP = {'team', 'racing', 'factory', 'motogp', 'worldsbk', 'sport', 'motorsport', 'energy'}



def f1_folder(folder):
    return bool(re.search(r'(?:^|[^a-z]|test)f(?:[oó]rmula)?[ _-]*1(?!\d)',folder,re.I))


def formula_results(reader, day, folder):
    """Match only the same round. Never pool driver numbers across seasons."""
    from app.services.racing_support import categories
    from app.models.racing import Classification
    from app.services.racing_results import BARCELONA
    primary = lookup(day, 'Fórmula 1', reader.classifications)
    if (re.search(r'monza|spa(?:francorchamps)?\b|imola|portimao|silverstone|ricard|castellet|madrid|valencia|monaco',
                  folder,re.I) or any(normalize(row[2]) not in
                  {'barcelona','barcelonacatalunya',normalize(BARCELONA),'catalunya','montmelo'}
                  for row in primary)):
        return primary
    key = day, 'barcelona-support'
    if key not in reader.classifications:
        races = Classification.query.filter(Classification.start<=day, Classification.end>=day,
            Classification.circuit==BARCELONA, Classification.category.in_(tuple(categories(day.year)))).all()
        reader.classifications[key] = [(r.category,r.event,r.circuit,r.source,p)
                                       for r in races for p in r.participants]
    return [*primary, *reader.classifications[key]]


def classification(reader, folder, year, category, captured, timestamp):
    if not hasattr(reader, 'classifications') or re.search('test|irta', folder, re.I):
        return []
    try:
        day = datetime.strptime(timestamp[:10], '%Y:%m:%d').date() if timestamp else captured.date()
    except (AttributeError, TypeError, ValueError):
        return []
    if day.year != year or (captured and day != captured.date()):
        return []
    parts = re.split(r'[\\/]', folder.lower())
    if category == WORLD and normalize(parts[-1]) == 'motogp' and ('gran premio' in folder.lower() or any(
            'motogp' in normalize(p) for p in parts[:-1])):
        category = 'MotoGP'
    if category in ('Fórmula 2', 'Fórmula 3', 'ELMS') and re.search(
            r'monza|spafrancorchamps|imola|portimao|silverstone|ricard|castellet|madrid', normalize(folder)):
        return []
    if category=='Fórmula 1':
        return formula_results(reader, day, folder)
    return lookup(day, category, reader.classifications)


def online_match(rows, number, tokens, colors=None, paired=False):
    choices = []
    for row in rows:
        n, name, team, make = row[-1]
        if n != number:
            continue
        hints = {normalize(word) for word in team.split() if len(word) >= 4}
        hints.update([normalize(name.split()[-1]), normalize(make), normalize(team)])
        if paired:
            # Las barras verticales y las letras se pueden confundir con cifras.
            hints -= {'honda', 'yamaha', 'kawasaki', 'ktm', 'ducati', 'aprilia',
                      'racing', 'factory', 'red', 'bull', 'motogp', 'team'}
        if len({item[0] for item in rows if item[-1][0]==number})>1:
            hints -= {'racing','team','motorsport','grand','prix','formula','dallara','f1'}
        clues = sorted((hints - SKIP - {''}) & tokens)
        sponsor = sponsor_clue(normalize(team), tokens, colors or set())
        if (not paired and row[0] == 'WorldSBK' and make == 'Kawasaki'
                and 'verde y negro' in (colors or set())):
            sponsor = 'decoración verde y negra compatible con Kawasaki'
        if clues or sponsor:
            choices.append((row, sponsor or clues[0]))
    if len(choices) != 1:
        return None
    return choices[0]


def online_candidate(rows, number, tokens, year, colors=None, paired=False):
    choice = online_match(rows, number, tokens, colors, paired)
    if not choice:
        return None
    row, clue = choice
    entry = participation(year, row, normalize)
    if entry:
        return entry, clue, row[3]


def save_result(photo, texts, year, category, reference=None, results=None):
    tokens = {normalize(t) for t in texts}
    numbers = {int(t.lstrip('#')) for t, score in texts.items()
               if re.fullmatch(r'#?[1-9]\d{0,2}', t) and score >= .90}
    colors = getattr(texts, 'colors', set())
    pairs = {int(n) for n, value in getattr(texts, 'pairs', {}).items() if value is not None} - numbers
    # Evitar tratar carteles de precios, horarios o paneles con muchos números como dorsales.
    if len(numbers) > 4:
        numbers.clear()
        pairs.clear()
    if results:
        numbers &= {row[-1][0] for row in results}
    makes = [brand for brand in MAKES if normalize(brand) in tokens]
    sponsors = [s for s in SPONSORS if normalize(s) in tokens]
    matched = set()
    added = visual = 0
    roster = entries(photo.folder_path, year, category) if numbers and not results and category != 'ELMS' else []
    # Los recortes aislados solo pueden proponer pilotos con apoyo de la prueba.
    local_pairs = pairs if results and not numbers else set()
    if numbers and results:
        local_pairs = pairs.intersection(getattr(texts, 'vehicle_words', {}))
    for number in sorted(numbers | local_pairs):
        if category == 'ELMS':
            continue
        candidates = []
        source = 'Inscripción del catálogo en esta carpeta.'
        if results:
            approx = getattr(texts, 'approx', {})
            evidence_tokens = tokens | set(approx)
            if hasattr(texts, 'vehicle_words') and len(numbers | pairs) > 1:
                evidence_tokens = texts.vehicle_words.get(number, set())
            candidate = online_candidate(results, number, evidence_tokens, year, colors, number in pairs)
            if candidate:
                entry, clue, url = candidate
                if clue in approx:
                    clue = f'{approx[clue]} ≈ {clue}'
                if number in getattr(texts, 'support', {}):
                    clue += f' · zona {texts.support[number]}'
                candidates.append((entry, clue))
                source = 'Clasificación de la prueba: ' + url
                if number in pairs:
                    source = 'Cifras segmentadas y enderezadas. ' + source
                if colors:
                    source += ' · Colores centrales: ' + ', '.join(sorted(colors))
        for entry, name, label in roster:
            if entry.number != number:
                continue
            hints = {normalize(x) for x in (entry.team or '').split() if len(x) >= 4}
            hints.update([normalize(name.split()[-1]), normalize(entry.manufacturer or '')])
            evidence = (hints - SKIP - {''}) & tokens
            if evidence:
                candidates.append((entry, sorted(evidence)[0]))
        if len(candidates) != 1:
            continue
        entry, clue = candidates[0]
        matched.add(number)
        result = db.session.execute(insert(RiderPhoto.__table__).values(
            sha256=photo.sha256, entry_id=entry.id, status='pending',
            evidence=f'OCR local · Posible dorsal {number} y texto «{clue}». '
                     f'{source} Verificar en la foto.'
        ).on_conflict_do_nothing(index_elements=['sha256', 'entry_id']))
        added += result.rowcount
    # Una referencia solo corrobora un único dorsal leído en esta imagen.
    if reference and not matched and category != 'ELMS':
        entry_id, (score, filename, digest, context) = reference
        entry = db.session.get(RaceEntry, entry_id)
        if (entry and numbers == {entry.number} and not pairs
                and RiderPhoto.query.filter_by(entry_id=entry_id, sha256=digest, status='confirmed').first()
                and db.session.get(RaceEvent, entry.event_id).season == year):
            if results:
                person = db.session.get(Rider, entry.rider_id)
                compatible = [r for r in results if r[-1][0] == entry.number and
                              normalize(r[-1][1]) == normalize(person.name) and
                              team_key(r[-1][2]) == team_key(entry.team)]
                current = participation(year, compatible[0], normalize) if len(compatible)==1 else None
                entry_id = current.id if current else None
        else:
            entry_id = None
        if entry_id:
            matched.add(entry.number)
            visual = db.session.execute(insert(RiderPhoto.__table__).values(
                sha256=photo.sha256, entry_id=entry_id, status='pending',
                evidence=f'OCR local · Dorsal {entry.number} corroborado por similitud visual con {filename} (foto confirmada, {context}, {score} puntos). '
                         'Comprobar el dorsal antes de aceptar.'
            ).on_conflict_do_nothing(index_elements=['sha256', 'entry_id'])).rowcount
    added += visual
    partial = numbers - matched
    if partial or ((makes or sponsors) and not matched):
        facts = {}
        if category=='Fórmula 1' and any(r[0]!='Fórmula 1' for r in results or []):
            category='Monoplazas · categoría por revisar'
        if category not in ('Mundial de motociclismo', 'Sin categoría', 'Monoplazas · categoría por revisar'):
            facts['category'] = category
        if len(partial) == 1:
            facts['number'] = str(next(iter(partial)))
        if len(makes) == 1 and not matched:
            facts['manufacturer'] = makes[0]
        clues = ', '.join([str(n) for n in sorted(partial)] + makes + sponsors)
        if category == 'ELMS' and len(partial) == 1 and results:
            crews = [r for r in results if r[-1][0] in partial]
            if len(crews) == 1:
                label, event, circuit, source, (_, crew, team, car) = crews[0]
                facts.update(team=team, vehicle=car, event=event, circuit=circuit)
                clues += f' · Tripulación inscrita: {crew}. Piloto al volante sin verificar. {source}'
        if colors:
            clues += ' · Colores centrales: ' + ', '.join(sorted(colors))
        record_finding(photo.sha256, evidence='OCR local · Lectura por verificar: ' + clues,
                       source='Imagen del inventario y carpeta de procedencia',
                       description=f'Textos y posibles dorsales en {category}: {clues}',
                       season=year, **facts)
        return 'pending' if matched else 'finding', added, 1, visual
    return ('pending' if matched else 'unidentified'), added, 0, visual


def analyze(app, file_id, digest, reader):
    photo = db.session.get(MultimediaFile, file_id)
    if not photo or photo.sha256 != digest or photo.status != 'indexed':
        raise ValueError('El inventario ha cambiado.')
    path = validated_media_path(app.config, photo)
    folder = photo.folder_path
    captured = db.session.query(MultimediaMetadata.captured_at).filter_by(
        path=photo.path, sha256=digest, origin='embedded').scalar() if hasattr(reader, 'classifications') else None
    label = scope(folder)
    season = re.search(r'(?<!\d)(?:19|20)\d{2}(?!\d)', folder)
    year, category = label or (int(season[0]) if season else None, 'Sin categoría')
    junior = re.fullmatch(r'(?:[0-9]+[-_ ])?gp[ _-]?([23])', re.split(r'[\\/]',folder)[-1], re.I)
    if junior and year:
        category = 'GP'+junior[1]
        label = year,category
    elif f1_folder(folder) and year and category in ('Sin categoría','Fórmula 1'):
        label,category = (year,'Fórmula 1'),'Fórmula 1'
    elif re.search(r'(?<![a-z0-9])gp[ _-]?2(?![a-z0-9])', folder, re.I):
        label, category = None, 'GP2'
    db.session.remove()
    with load_image(path, digest, app.config.get('VISUAL_MAX_IMAGE_PIXELS', 40000000)) as image:
        timestamp = image.info.get('race_date')
        texts = reader(image)
        results = classification(reader, folder, year, category, captured, timestamp) if label else []
        if (isinstance(reader, LocalReader) and results and
                all(r[0] in ('MotoGP','125 cc','250 cc','500 cc','Moto2','Moto3','MotoE','WorldSBK') for r in results)):
            from app.services.racing_motorcycles import enhance
            db.session.remove()
            enhance(reader.reader, image, texts, results, normalize)
        reference = reference_match(reader, photo, image, app, year, category, results, texts) if label and category != 'ELMS' else None
        db.session.remove()
    photo = db.session.get(MultimediaFile, file_id)
    if not photo or photo.sha256 != digest or photo.status != 'indexed' or photo.path != str(path):
        raise ValueError('El inventario ha cambiado durante la lectura.')
    result = save_result(photo, texts, year, category, reference, results)
    db.session.commit()
    return result
