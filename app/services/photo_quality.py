"""Análisis local. Solo se leen originales cuyo contenido coincide con el inventario."""
import hashlib
import io
import threading
import time
from datetime import datetime
from pathlib import Path

from PIL import Image, ImageOps
from sqlalchemy.dialects.sqlite import insert

from app import db
from app.models.multimedia import MultimediaFile as File
from app.services.duplicate_review import validated_media_path, exact_indexed_condition
from app.services.racing_scheduler import exclusive
from config import RAW_EXTENSIONS


class Quality(db.Model):
    __tablename__ = 'photo_quality'
    sha256 = db.Column(db.String(64), primary_key=True)
    score = db.Column(db.Integer, index=True)
    manual = db.Column(db.Integer)
    mode = db.Column(db.String(12))
    metrics = db.Column(db.JSON)
    camera = db.Column(db.Text)
    captured = db.Column(db.DateTime, index=True)
    signature = db.Column(db.String(16))
    error = db.Column(db.Text)
    created = db.Column(db.DateTime, default=datetime.utcnow, index=True)


class Plan(db.Model):
    __tablename__ = 'photo_quality_plan'
    id = db.Column(db.Integer, primary_key=True)
    enabled = db.Column(db.Boolean, default=False, nullable=False)
    quantity = db.Column(db.Integer, default=100, nullable=False)
    minutes = db.Column(db.Integer, default=60, nullable=False)
    mode = db.Column(db.String(12), default='auto', nullable=False)
    due = db.Column(db.Integer, default=0)
    running = db.Column(db.Boolean, default=False)
    once = db.Column(db.Boolean, default=False)
    done = db.Column(db.Integer, default=0)
    errors = db.Column(db.Integer, default=0)
    target = db.Column(db.Integer, default=0)
    message = db.Column(db.Text)


def decode(path, digest, limit):
    data = path.read_bytes()
    if hashlib.sha256(data).hexdigest() != digest:
        raise ValueError('El SHA-256 ha cambiado. Actualiza el inventario.')
    stream = io.BytesIO(data)
    raw_size = None
    if path.suffix.lower() in RAW_EXTENSIONS:
        import rawpy
        with rawpy.imread(stream) as raw:
            raw_size = (raw.sizes.width, raw.sizes.height)
            if raw_size[0] * raw_size[1] > limit:
                raise ValueError('RAW demasiado grande')
            try:
                thumb = raw.extract_thumb()
                if thumb.format == rawpy.ThumbFormat.JPEG:
                    stream = io.BytesIO(thumb.data)
                    with Image.open(stream) as preview:
                        if max(preview.size) < 1200:
                            stream = None
                else:
                    stream = None
            except (rawpy.LibRawNoThumbnailError, rawpy.LibRawUnsupportedThumbnailError):
                stream = None
            if stream is None:
                im = Image.fromarray(raw.postprocess(half_size=True, use_camera_wb=True))
                return im, raw_size, None, None, 'RAW revelado a media resolución'
    with Image.open(stream) as im:
        if im.width * im.height > limit:
            raise ValueError('Imagen demasiado grande')
        exif = im.getexif()
        timestamp = exif.get_ifd(34665).get(36867) or exif.get(306)
        try:
            captured = datetime.strptime(timestamp, '%Y:%m:%d %H:%M:%S')
        except (ValueError, TypeError):
            captured = None
        camera = str(exif.get(272) or '').strip(' \x00') or None
        size = raw_size or im.size
        im.thumbnail((2400, 2400))
        return (ImageOps.exif_transpose(im).convert('RGB'), size, camera, captured,
                'JPEG integrado en RAW' if raw_size else 'Original')


def measure(image, size):
    import cv2
    import numpy as np
    image.thumbnail((1200, 1200))
    gray = np.asarray(image.convert('L'))
    h, w = gray.shape
    if min(h, w) < 32:
        raise ValueError('Resolución insuficiente para medir el detalle')
    tiny = cv2.resize(gray, (9, 8), interpolation=cv2.INTER_AREA)
    signature = np.packbits(tiny[:, 1:] > tiny[:, :-1]).tobytes().hex()
    smooth = cv2.GaussianBlur(gray, (3, 3), .65)
    lap = cv2.Laplacian(smooth, cv2.CV_32F)
    def tiles(a):
        return a[:h//8*8, :w//8*8].reshape(8, h//8, 8, w//8).std(axis=(1, 3))
    detail = tiles(lap)
    center = detail[1:7, 1:7]
    outside = np.concatenate((detail[[0, -1]].ravel(), detail[1:7, [0, -1]].ravel()))
    flat = tiles(gray)
    residual = tiles(gray.astype('float32') - smooth)
    noise = np.median(residual[flat <= np.percentile(flat, 20)])
    gx = cv2.Sobel(smooth, cv2.CV_32F, 1, 0)
    gy = cv2.Sobel(smooth, cv2.CV_32F, 0, 1)
    def direction(x, y):
        a, b = np.mean(x*x), np.mean(y*y)
        return float(np.hypot(a-b, 2*np.mean(x*y))/(a+b+1))
    low, high = np.percentile(gray, [2, 98])
    stats = dict(detail=np.percentile(detail, 80), center=np.percentile(center, 85),
                 edge=np.percentile(outside, 80), noise=noise, contrast=high-low,
                 dark=100*np.mean(gray <= 5), bright=100*np.mean(gray >= 250),
                 direction=direction(gx, gy), width=size[0], height=size[1])
    return {k: round(float(v), 3) for k, v in stats.items()}, signature


def rating(m, mode):
    def unit(n):
        return max(0, min(1, n))
    sharp = m['center'] if mode == 'sport' else m['detail']
    # Curva gradual para no saturar las tomas con textura abundante.
    import math
    signal = max(0, sharp - .8*m['noise'] - 1)
    focus = 1 - math.exp(-signal / 8.5)
    if mode == 'sport' and m['edge'] > 1.5 * sharp:
        focus *= .85
    exposure = unit(1 - (m['dark'] + m['bright']*1.5)/35)
    contrast = unit(m['contrast']/180)
    noise = unit(1 - max(0, m['noise']-1)/6)
    pixels = unit((m['width']*m['height']/8_000_000)**.5)
    return round((55*focus + 17*exposure + 12*contrast + 9*noise + 7*pixels) * (.65 + .35*exposure))


def analyze(app, ident, digest, mode='auto'):
    from app.models.multimedia import MultimediaMetadata
    row = File.query.filter(File.id == ident, File.sha256 == digest, File.media_type == 'image',
                            exact_indexed_condition()).one()
    path = validated_media_path(app.config, row)
    root = Path(app.config.get('RACING_ROOT', r'G:\Fotos\Carreras'))
    if mode == 'auto':
        mode = 'sport' if path.is_relative_to(root) else 'general'
    meta = db.session.query(MultimediaMetadata.camera_model, MultimediaMetadata.captured_at).filter_by(
        path=row.path, sha256=digest, origin='embedded').first()
    db.session.remove()
    image, size, camera, captured, source = decode(path, digest, app.config.get('VISUAL_MAX_IMAGE_PIXELS', 40000000))
    with image:
        metrics, signature = measure(image, size)
    metrics['source'] = source
    if not File.query.filter_by(id=ident, path=str(path), sha256=digest, status='indexed').first():
        raise ValueError('Inventario modificado durante el análisis')
    camera = camera or (meta and meta[0])
    if camera and camera.startswith('EOS '):
        camera = 'Canon ' + camera
    result = dict(sha256=digest, mode=mode, score=rating(metrics, mode), metrics=metrics,
                  camera=camera, captured=captured or (meta and meta[1]),
                  signature=signature, error=None)
    stmt = insert(Quality.__table__).values(**result)
    db.session.execute(stmt.on_conflict_do_update(index_elements=['sha256'], set_=result))
    db.session.commit()
    return result

def plan():
    item = db.session.get(Plan, 1)
    if not item:
        db.session.execute(insert(Plan.__table__).values(id=1).on_conflict_do_nothing())
        db.session.commit()
        item = db.session.get(Plan, 1)
    return item


def tick(app):
    with app.app_context():
        lock = Path(db.engine.url.database).with_suffix('.quality.sqlite')
        with exclusive(lock) as acquired:
            if not acquired:
                return
            state = plan()
            if state.running:
                state.running = state.enabled = state.once = False
                state.message = 'Lote interrumpido. Pulsa Reanudar para continuar.'
                db.session.commit()
                return
            if not state.once and (not state.enabled or state.due > time.time()):
                return
            mode = state.mode
            batch = db.session.query(File.id, File.sha256).outerjoin(
                Quality, Quality.sha256 == File.sha256).filter(
                exact_indexed_condition(), File.media_type == 'image', Quality.sha256.is_(None)
            ).order_by(File.id).yield_per(256)
            unique = {}
            for ident, digest in batch:
                unique.setdefault(digest, ident)
                if len(unique) >= state.quantity:
                    break
            state.running = True
            state.target = len(unique)
            state.done = state.errors = 0
            state.message = 'Analizando'
            state.due = int(time.time()) + state.minutes*60
            db.session.commit()
            for digest, ident in unique.items():
                db.session.remove()
                current = plan()
                if not current.enabled and not current.once:
                    break
                error = 0
                try:
                    analyze(app, ident, digest, mode)
                except Exception as exc:
                    db.session.rollback()
                    from app.sqlite_runtime import sqlite_contention
                    if sqlite_contention(exc):
                        raise
                    error = 1
                    app.logger.warning('Calidad de foto %s: %s', ident, exc)
                    db.session.execute(insert(Quality.__table__).values(
                        sha256=digest, error=str(exc)[:240] or type(exc).__name__).on_conflict_do_nothing())
                Plan.query.filter_by(id=1).update({'done': Plan.done+1, 'errors': Plan.errors+error})
                db.session.commit()
            db.session.remove()
            state = plan()
            state.running = state.once = False
            state.message = ('Sin fotos pendientes' if not unique else
                             'Lote terminado' if state.done == state.target else 'En pausa')
            db.session.commit()


def start(app):
    if app.testing or app.extensions.get('photo_quality'):
        return
    wake = threading.Event()
    app.extensions['photo_quality'] = wake

    def supervise():
        while True:
            try:
                tick(app)
            except Exception:
                app.logger.exception('Error en el análisis de calidad')
            wake.wait(15)
            wake.clear()

    threading.Thread(target=supervise, daemon=True, name='photo-quality').start()
