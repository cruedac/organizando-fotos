"""Local number annotations and versioned HOG detector. Coordinates use the oriented image."""
import json
import math
import os
import re
import secrets
from datetime import datetime
from pathlib import Path

import cv2
import numpy as np
from flask import current_app, has_app_context

from app import db
from app.models.multimedia import MultimediaFile
from app.models.racing import RaceEntry, RiderPhoto
from app.services.duplicate_review import validated_media_path


def root():
    from app.services.racing_scheduler import location
    return location(current_app).parent / 'racing_training'


def read(path, default=None):
    if not path.exists():
        return default
    return json.loads(path.read_text(encoding='utf8'))


def write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix('.'+secrets.token_hex(8)+'.tmp')
    with tmp.open('x',encoding='utf8') as file:
        json.dump(data,file,ensure_ascii=False,allow_nan=False)
        file.flush()
        os.fsync(file.fileno())
    os.replace(tmp,path)


def label_path(digest, entry):
    if not re.fullmatch('[a-f0-9]{64}',digest) or not isinstance(entry,int):
        raise ValueError('Identificación inválida')
    return root()/'labels'/f'{digest}-{entry}.json'


def confirmed(digest, entry):
    return db.session.query(RaceEntry.number).join(
        RiderPhoto,RiderPhoto.entry_id==RaceEntry.id).filter(
        RiderPhoto.status=='confirmed', RiderPhoto.sha256==digest, RaceEntry.id==entry).scalar()


def bounds(box):
    if not isinstance(box,list) or len(box)!=4 or not all(
            isinstance(t,(float,int)) and math.isfinite(t) and 0<=t<=1 for t in box):
        raise ValueError('Recuadro inválido')
    x,y,a,b=box
    if a-x<.002 or b-y<.002 or (a-x)*(b-y)>.6:
        raise ValueError('Ajusta el recuadro al dorsal completo.')
    return box


def save_label(digest, entry, number, box, source='manual'):
    path=label_path(digest,entry)
    if number is None or confirmed(digest,entry)!=number:
        raise ValueError('La identificación ha cambiado. Revisa la ficha.')
    write(path,dict(digest=digest,entry=entry,number=number,
                    box=bounds(box) if box is not None else None,source=source))


def labels():
    return [item for path in sorted((root()/'labels').glob('*.json'))
            if (item:=read(path)).get('box')]


def version(name):
    if not re.fullmatch(r'[0-9]{8}-[0-9]{6}-[a-f0-9]{6}',name):
        raise ValueError('Versión inválida')
    model=read(root()/'versions'/(name+'.json'))
    if not model or len(model['weights'])!=181 or not np.isfinite(model['weights']).all():
        raise ValueError('Modelo no disponible')
    return model


def active_weights():
    if not has_app_context():
        return None
    try:
        name=read(root()/'active.json')
        if name:
            return np.asarray(version(name)['weights'],np.float32)
    except (OSError,ValueError,TypeError,KeyError,RuntimeError):
        current_app.logger.warning('Detector personal no disponible. Se usará el de serie.')
    return None


def samples(image, box):
    from app.services.racing_numbers import features
    gray=np.asarray(image.convert('L'))
    h,w=gray.shape
    x,y,a,b=np.array(bounds(box))*[w,h,w,h]
    if min(a-x,b-y)<8:
        raise ValueError('Dorsal demasiado pequeño')
    cx,cy=(x+a)/2,(y+b)/2
    side=max(a-x,(b-y)*1.25)*1.25
    def patch(px,py,angle):
        mat=cv2.getRotationMatrix2D((float(px),float(py)),angle,40/side)
        mat[:,2]+=[20-px,16-py]
        view=cv2.warpAffine(gray,mat,(40,32),borderMode=cv2.BORDER_REPLICATE)
        return features(view).ravel()
    for angle in (-12,-6,0,6,12):
        yield patch(cx,cy,angle),1
    for dx,dy in ((-1,0),(1,0),(0,-1),(0,1),(-1,-1),(1,1),(-1,1),(1,-1)):
        px,py=cx+dx*side,cy+dy*side
        if 0<px<w and 0<py<h:
            yield patch(px,py,0),-1


def fit(data):
    from app.services import racing_numbers
    initial=np.loadtxt(Path(racing_numbers.__file__).with_suffix('.txt'))
    x,y=zip(*data)
    x=np.column_stack([np.asarray(x),np.ones(len(y))])
    # Regularize toward the general detector to retain coverage with few labels.
    reg=12*np.eye(x.shape[1])
    return np.linalg.solve(x.T@x+reg,x.T@np.asarray(y)+reg@initial)


def train(exclude=()):
    from app.services.racing_vision import load_image
    from app.services.racing_scheduler import exclusive
    folder=root()
    folder.mkdir(parents=True,exist_ok=True)
    with exclusive(folder/'training.sqlite') as locked:
        if not locked:
            raise ValueError('Ya se está entrenando un modelo.')
        used, data, skipped=[],[],0
        for item in labels():
            digest=item['digest']
            if digest in exclude or confirmed(digest,item['entry'])!=item['number']:
                skipped+=1
                continue
            copies=MultimediaFile.query.filter_by(sha256=digest,status='indexed',media_type='image').all()
            for photo in copies:
                try:
                    path=validated_media_path(current_app.config,photo)
                    with load_image(path,digest,current_app.config.get('VISUAL_MAX_IMAGE_PIXELS',40000000)) as image:
                        patches=list(samples(image,item['box']))
                    data.extend(patches)
                    used.append(item)
                    break
                except (OSError,ValueError):
                    continue
            else:
                skipped+=1
            db.session.remove()
        if len({r['digest'] for r in used})<5:
            raise ValueError('Se necesitan al menos cinco fotos distintas con dorsal marcado y confirmado.')
        weights=fit(data)
        name=datetime.now().strftime('%Y%m%d-%H%M%S-')+secrets.token_hex(3)
        model=dict(name=name,weights=weights.tolist(),labels=used,skipped=skipped,samples=len(data))
        write(folder/'versions'/(name+'.json'),model)
        write(folder/'active.json',name)
        return model
