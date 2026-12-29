"""Lectura adicional localizada. No modifica fotos ni confirma identificaciones."""
import threading
import hashlib
import io
import re
from collections import defaultdict

from PIL import Image, ImageOps

from config import RAW_EXTENSIONS

review_lock = threading.Lock()


def original(path, digest, limit):
    raw_bytes = path.read_bytes()
    if hashlib.sha256(raw_bytes).hexdigest() != digest:
        raise ValueError('La imagen cambió desde su indexación.')
    if path.suffix.lower() in RAW_EXTENSIONS:
        import rawpy
        with rawpy.imread(io.BytesIO(raw_bytes)) as raw:
            if raw.sizes.width * raw.sizes.height > limit:
                raise ValueError('Imagen demasiado grande')
            return Image.fromarray(raw.postprocess(use_camera_wb=True, demosaic_algorithm=rawpy.DemosaicAlgorithm.LINEAR))
    with Image.open(io.BytesIO(raw_bytes)) as image:
        if image.width * image.height > limit:
            raise ValueError('Imagen demasiado grande')
        return ImageOps.exif_transpose(image).convert('RGB')


def sectors(image):
    """Prioriza zonas nítidas con detalle en dos direcciones frente al fondo barrido."""
    import cv2
    import numpy as np
    w, h = image.size
    thumb = np.asarray(image.resize((480, 320)).convert('L'))
    edges = cv2.cornerMinEigenVal(thumb, 3)
    weights = cv2.GaussianBlur(np.sqrt(np.maximum(edges, 0)), (0, 0), 18)
    # Muestrear también los laterales y evitar que todos los recortes sean del mismo punto.
    regions = []
    for y in range(54, 280, 30):
        for x in range(50, 440, 32):
            score = weights[y,x] / (1 + ((x-240)/230)**2 + ((y-160)/120)**2)
            regions.append((score, x, y))
    chosen = []
    for score, x, y in sorted(regions, reverse=True):
        if any((x-a)**2+(y-b)**2 < 78**2 for a,b in chosen):
            continue
        chosen.append((x,y))
        if len(chosen) == 3:
            break
    for i, (x,y) in enumerate(chosen):
        width = min(w,max(360,round(w*(.42 if i == 0 else .30))))
        height = min(h,max(240,round(h*.38)))
        left = min(w-width,max(0,int(x*w/480)-width//2))
        top = min(h-height,max(0,int(y*h/320)-height//2))
        yield left, top, left+width, top+height


def search(engine, image):
    import cv2
    import numpy as np
    observations = []
    words = {}
    for sector, bounds in enumerate(sectors(image)):
        left, top, right, bottom = bounds
        tile = np.asarray(image.crop(bounds))[:,:,::-1].copy()
        scale = min(3., 992/max(tile.shape[:2]))
        small = cv2.resize(tile,None,fx=scale,fy=scale,interpolation=cv2.INTER_CUBIC)
        grey = cv2.cvtColor(small,cv2.COLOR_BGR2GRAY)
        grey = cv2.createCLAHE(clipLimit=2.2,tileGridSize=(8,8)).apply(grey)
        enhanced = cv2.addWeighted(grey,1.7,cv2.GaussianBlur(grey,(0,0),1.2),-.7,0)
        results,_ = engine(cv2.cvtColor(enhanced,cv2.COLOR_GRAY2BGR),use_cls=False)
        patches = []
        regions = []
        for box, text, score in results or []:
            text=text.strip().lstrip('#')
            if not re.fullmatch(r'[1-9]\d{0,2}',text):
                if score >= .90 and 3<=len(text)<=45 and not text.isnumeric():
                    words[text]=max(words.get(text,0),float(score))
                continue
            if score < .65 or len(regions)>=8:
                continue
            pts=np.float32(box)/scale
            width,height=np.ptp(pts,axis=0)
            if min(width,height)<6:
                continue
            # Proyectar desde los píxeles originales, conservando el margen del número.
            cw=int(np.clip(72*width/height,40,204))
            dst=np.float32([[8,8],[cw+8,8],[cw+8,80],[8,80]])
            mat=cv2.getPerspectiveTransform(pts,dst)
            chip=cv2.warpPerspective(tile,mat,(cw+16,88),borderMode=cv2.BORDER_REPLICATE)
            gray=cv2.cvtColor(chip,cv2.COLOR_BGR2GRAY)
            _,binary=cv2.threshold(gray,0,255,cv2.THRESH_BINARY+cv2.THRESH_OTSU)
            patches.extend([chip,cv2.cvtColor(binary,cv2.COLOR_GRAY2BGR)])
            x,y,w,h=cv2.boundingRect(pts)
            regions.append((text,float(score),[left+x,top+y,w,h]))
        if patches:
            rec,_=engine.text_rec(patches)
            for i,(text,score,rect) in enumerate(regions):
                agrees=[float(s) for t,s in rec[i*2:i*2+2] if t.strip().lstrip('#')==text and s>=.83]
                if not agrees or max([score]+agrees)<.94:
                    continue
                observations.append(dict(number=int(text),rect=rect,sector=sector,
                    votes=len(agrees)+1,score=round(min(score,max(agrees)),4)))
    return dict(observations=observations,words=words)


def rank(readings, extra, allowed=None):
    """Una zona y sus variantes no equivalen a varias observaciones independientes."""
    grouped=defaultdict(list)
    for obs in extra['observations']:
        grouped[obs['number']].append(obs)
    candidates=[]
    for n in set(readings.votes) | {int(v) for v in readings.pairs} | set(grouped):
        hits=grouped[n]
        best=max(hits,key=lambda h:(h['votes'],h['score']),default=None)
        votes=readings.votes[n]
        pair=str(n) in readings.pairs
        repeated=len({h['sector'] for h in hits})>=2
        strong=bool(best and (votes or pair or repeated or (best['votes']==3 and best['score']>=.96)))
        level='Alta' if strong else 'Media' if votes>=2 or best else 'Baja'
        valid=not allowed or n in allowed
        weight=(4 if strong else 0)+min(votes,2)+int(pair)+min(len(hits),2)
        candidates.append(dict(number=n,level=level,valid=valid,weight=weight,
                               rect=best['rect'] if best else None))
    return sorted(candidates,key=lambda x:(not x['valid'],-x['weight'],x['number']))

def refine(readings, extra, results, reference_number=None):
    """Mantener separadas las cifras leídas y las inferidas por similitud."""
    from copy import deepcopy
    enhanced = deepcopy(readings)
    for word, score in extra['words'].items():
        enhanced[word] = max(score, enhanced.get(word, 0))
    allowed = {row[-1][0] for row in results}
    ranked = rank(readings, extra, allowed)
    for candidate in ranked:
        n = candidate['number']
        candidate['reference'] = n == reference_number
        candidate['support'] = []
        if n in readings.votes:
            candidate['support'].append(f"OCR general × {readings.votes[n]}")
        if str(n) in readings.pairs:
            candidate['support'].append('Pareja de cifras enderezada')
        if readings.burst and readings.burst[2] == n:
            candidate['support'].append('Coincide con la ráfaga · '+readings.burst[0])
        if candidate['rect']:
            candidate['support'].append('Recorte de alta resolución')
        if any(o['sector']=='detector' and o['number']==n for o in extra['observations']):
            candidate['support'].append('Detector local de dorsales')
        if candidate['reference']:
            candidate['support'].append('Referencia visual coincidente')
        candidate['labels'] = [f'{category} · {name} · {team}' for category, _, _, _, (num,name,team,_) in results
                               if n == num]
        if candidate['reference'] and candidate['valid']:
            candidate['level'] = 'Alta'
            candidate['weight'] += 5
    ranked.sort(key=lambda c:(not c['valid'],-c['weight'],c['number']))
    # Los pares aislados son especialmente vulnerables a logotipos y barras.
    for n, value in list(enhanced.pairs.items()):
        if value is not None and float(value) < .96 and int(n) != reference_number:
            del enhanced.pairs[n]
    valid = [item for item in ranked if item['valid']]
    if valid and (len(valid)==1 or valid[0]['weight'] > valid[1]['weight']):
        top = valid[0]
        if top['level']=='Alta':
            n = str(top['number'])
            enhanced[n] = max(.90, enhanced.get(n,0))
            enhanced.votes[int(n)] += 1
        elif top['rect'] and not enhanced.votes and results:
            enhanced.pairs[str(top['number'])] = max(o['score'] for o in extra['observations'] if o['number']==top['number'])
    return enhanced, ranked


def preview(image, rect):
    import base64
    x,y,w,h = (int(z) for z in rect)
    margin = max(w,h,12)
    box = (max(0,x-margin),max(0,y-margin),min(image.width,x+w+margin),min(image.height,y+h+margin))
    if box[2]<=box[0] or box[3]<=box[1]:
        return None
    with image.crop(box) as crop:
        crop.thumbnail((540,310))
        stream=io.BytesIO()
        crop.save(stream,'JPEG',quality=93)
    return 'data:image/jpeg;base64,'+base64.b64encode(stream.getvalue()).decode('ascii')


def usable_numbers(readings, results):
    """Dorsales que pasan el filtro de la prueba antes de asignar piloto."""
    direct=set(readings.votes)
    if len(direct)>4:
        return []
    paired=set(map(int,readings.pairs))-direct
    if results:
        allowed={row[-1][0] for row in results}
        direct &= allowed
        paired &= allowed
    else:
        paired=set()
    return sorted(direct or paired)

def suggestions(photo, readings, results, year, category, reference=None):
    """Candidatos sin crear inscripciones ni cambiar el catálogo."""
    from app.services import racing_vision as v
    from app import db
    from app.models.racing import RaceEntry, Rider
    if category == 'ELMS':
        return []
    tokens = {v.normalize(t) for t in readings}
    direct = {int(t.lstrip('#')) for t,s in readings.items()
              if re.fullmatch(r'#?[1-9]\d{0,2}', t) and s >= .90}
    pairs = {int(t) for t in readings.pairs}-direct
    if len(direct)>4:
        direct.clear()
        pairs.clear()
    if results:
        direct &= {r[-1][0] for r in results}
    proposed = []
    for n in sorted(direct or (pairs if results else set())):
        if results:
            candidate = v.online_match(results,n,tokens,readings.colors,n in pairs)
            if candidate:
                row, clue = candidate
                proposed.append((n,row[-1][1],row[0],clue))
        else:
            matches = []
            for entry,name,label in v.entries(photo.folder_path,year,category):
                if entry.number!=n:
                    continue
                clues = {v.normalize(s) for s in (entry.team or '').split() if len(s)>=4}
                clues.update([v.normalize(name.split()[-1]),v.normalize(entry.manufacturer or '')])
                evidence = (clues-v.SKIP-{''}) & tokens
                if evidence:
                    matches.append((n,name,label,sorted(evidence)[0]))
            if len(matches)==1:
                proposed.extend(matches)
    if reference and not proposed:
        entry=db.session.get(RaceEntry,reference[0])
        event=db.session.get(v.RaceEvent,entry.event_id)
        if direct=={entry.number} and not pairs and event.season==year:
            proposed.append((entry.number,db.session.get(Rider,entry.rider_id).name,
                             event.category,'Referencia visual · '+reference[1][3]))
    # En revisión manual se permite sugerir una inscripción inequívoca cuando
    # la misma cifra se lee de forma independiente y no contradice una marca.
    if not proposed and results and len(direct)==1:
        number=next(iter(direct))
        matches=[row for row in results if row[-1][0]==number]
        if len(matches)==1 and readings.votes[number]>=2:
            label, _, _, _, (_,name,team,make)=matches[0]
            brands={v.normalize(brand) for brand in v.MAKES if v.normalize(brand) in tokens}
            if all(brand in v.normalize(team+' '+(make or '')) for brand in brands):
                proposed.append((number,name,label,'Dorsal repetido y único en la prueba'))
    return proposed


def nearby_number(app, reader, photo, image, results, texts):
    """Buscar apoyo en dos fotos contiguas solo si hay un patrocinador de la prueba."""
    from app.services import racing_vision as v
    from app.services.duplicate_review import validated_media_path
    from app.models.multimedia import MultimediaFile
    from app import db
    if not results or texts.votes or texts.pairs or not image.info.get('race_date'):
        return
    words = {v.normalize(t) for t in texts}
    distinctive = {v.normalize(s) for s in v.SPONSORS if len(v.normalize(s))>=5} & words
    if not any(w in v.normalize(r[-1][2]) for r in results for w in distinctive):
        return
    match = re.fullmatch(r'(.*?)(\d+)(\.[^.]+)',photo.filename)
    if not match:
        return
    names = [match[1]+str(int(match[2])+i).zfill(len(match[2]))+match[3] for i in (-1,1)]
    neighbors = MultimediaFile.query.filter_by(folder_path=photo.folder_path,status='indexed',
        media_type='image').filter(MultimediaFile.filename.in_(names),
        MultimediaFile.sha256!=photo.sha256).limit(2).all()
    db.session.remove()
    keypoints = None
    for other in neighbors:
        try:
            path=validated_media_path(app.config,other)
            with v.load_image(path,other.sha256,app.config.get('VISUAL_MAX_IMAGE_PIXELS',40000000)) as frame:
                if not v.same_burst(photo,other,image.info['race_date'],frame.info.get('race_date')):
                    continue
                if keypoints is None:
                    keypoints=v.features(image)
                if v.agreement(keypoints,v.features(frame),burst=True)<45:
                    continue
                sample=reader(frame)
                if sample.votes or sample.pairs:
                    v.burst_readings(reader,other,frame,results,sample)
        except (OSError,ValueError,RuntimeError):
            continue
    v.burst_readings(reader,photo,image,results,texts)


def inspect_photo(app, photo):
    """Análisis local de consulta. No crea propuestas ni altera las revisiones."""
    from app.services import racing_vision as v
    from app.services.duplicate_review import validated_media_path
    from app.models.multimedia import MultimediaMetadata as Meta
    from app.models.racing import RaceEntry, Rider
    from app import db
    path = validated_media_path(app.config, photo)
    limit = app.config.get('VISUAL_MAX_IMAGE_PIXELS',40000000)
    label = v.scope(photo.folder_path)
    digest = photo.sha256
    meta = Meta.query.filter_by(path=photo.path,origin='embedded',status='processed').first()
    captured = meta.captured_at if meta and (meta.sha256==digest or (not meta.sha256 and
        (meta.size_bytes,meta.mtime_ns)==(photo.size_bytes,photo.mtime_ns))) else None
    db.session.remove()
    reader = v.LocalReader()
    year,category = label or (None,'Sin categoría')
    reference = None
    refnum = None
    reference_label = None
    results = []
    with v.load_image(path,digest,limit) as image:
        readings = reader(image)
        if label:
            year, category = label
            results = v.classification(reader,photo.folder_path,year,category,captured,image.info.get('race_date'))
            if category != 'ELMS':
                nearby_number(app, reader, photo, image, results, readings)
                reference = v.reference_match(reader,photo,image,app,year,category,results,readings)
                if reference:
                    entry = db.session.get(RaceEntry,reference[0])
                    refnum = entry.number
                    if set(readings.votes)!={refnum} or set(map(int,readings.pairs))-{refnum}:
                        refnum = None
                        reference = None
                        reference_label = 'La similitud visual no confirma el dorsal leído.'
                    else:
                        reference_label = f'#{refnum} · {db.session.get(Rider,entry.rider_id).name} · {reference[1][3]} ({reference[1][1]})'
    db.session.remove()
    with original(path,digest,limit) as full:
        from app.services.racing_numbers import detect
        extra = search(reader.reader,full)
        detected = detect(reader.reader,full)
        extra['observations'].extend(detected)
        enhanced, ranked = refine(readings,extra,results,refnum)
        usable=usable_numbers(enhanced,results)
        for candidate in ranked:
            candidate['usable']=candidate['number'] in usable
        ranked.sort(key=lambda c:not c['usable'])
        for candidate in ranked[:6]:
            rect = candidate.pop('rect')
            if rect:
                candidate['crop'] = preview(full,rect)
            elif candidate['number'] in getattr(readings,'boxes',{}):
                candidate['crop'] = preview(full, [round(v*dim) for v,dim in zip(
                    readings.boxes[candidate['number']],full.size*2)])
    proposed = suggestions(photo,enhanced,results,year,category,reference) if label else []
    return dict(detector_numbers=sorted({d["number"] for d in detected}), usable=usable,proposed=proposed,candidates=ranked[:6],reference=reference_label,classified=bool(results),
                crew=bool(label and label[1]=='ELMS'), filename=photo.filename)
