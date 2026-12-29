from datetime import timedelta
import secrets
import time

from flask import abort, current_app, flash, jsonify, redirect, render_template, request, send_file, session
from sqlalchemy import func

from app import db
from app.models.racing import RaceEntry, RiderPhoto, Rider
from app.services.photo_quality import Quality, File, plan, rating
from app.services.duplicate_review import validated_media_path, exact_indexed_condition

BANDS = [(90, 'Excelente'), (75, 'Muy buena'), (60, 'Aceptable'), (40, 'Revisar'), (0, 'Posible descarte')]


def status():
    state = plan()
    return jsonify(done=state.done, target=state.target, errors=state.errors,
                   message=state.message or 'Sin lotes', running=state.running,
                   enabled=state.enabled, due=state.due)


def original(ident, digest):
    from app.services.multimedia_explorer import render_original
    row = File.query.filter_by(id=ident, sha256=digest, status='indexed', media_type='image').first_or_404()
    if not db.session.get(Quality, digest):
        abort(404)
    try:
        path = validated_media_path(current_app.config, row)
        if path.suffix.lower() in ('.jpg', '.jpeg', '.png', '.webp'):
            return send_file(path, conditional=True)
        return send_file(render_original(path), mimetype='image/png')
    except (ValueError, OSError):
        abort(404)


def change():
    action = request.form.get('action')
    if action in ('rate', 'retry', 'mode'):
        item = Quality.query.filter_by(sha256=request.form.get('digest')).first_or_404()
        if action == 'retry' and item.error:
            db.session.delete(item)
        elif action == 'mode' and item.metrics:
            item.mode = 'sport' if item.mode == 'general' else 'general'
            item.score = rating(item.metrics, item.mode)
        elif action == 'rate' and item.metrics:
            value = request.form.get('manual', '')
            if value and not (value.isdecimal() and len(value) <= 3 and int(value) <= 100):
                abort(400)
            item.manual = int(value) if value else None
        else:
            abort(400)
    else:
        state = plan()
        if action == 'pause':
            state.enabled = state.once = False
        elif action in ('run', 'enable', 'save') and not state.running:
            qty = request.form.get('quantity', type=int)
            minutes = request.form.get('minutes', type=int)
            mode = request.form.get('mode')
            if not (qty and 1 <= qty <= 2000 and minutes and 1 <= minutes <= 10080
                    and mode in ('auto', 'general', 'sport')):
                abort(400)
            state.quantity, state.minutes, state.mode = qty, minutes, mode
            if action == 'run':
                state.once = True
            if action == 'enable':
                state.enabled = True
                state.due = 0
            if action == 'save' and state.enabled:
                state.due = int(time.time()) + minutes*60
        else:
            abort(409)
    db.session.commit()
    wake = current_app.extensions.get('photo_quality')
    if wake:
        wake.set()
    flash('Cambios guardados.', 'success')


def gallery():
    token = session.setdefault('quality_token', secrets.token_hex(24))
    if request.method == 'POST':
        if request.form.get('token') != token:
            abort(403)
        change()
        return redirect(request.full_path)
    state = plan()
    args = request.args
    score = func.coalesce(Quality.manual, Quality.score)
    base = db.session.query(Quality, File).join(File, Quality.sha256 == File.sha256).filter(
        # La clave de calidad ya es un SHA verificado. Evitar el índice poco
        # selectivo por tipo o estado y buscar las copias por SHA-256.
        func.lower(File.media_type) == 'image', func.lower(File.status) == 'indexed')
    total = base.with_entities(func.count(func.distinct(Quality.sha256))).scalar()
    errors = base.filter(Quality.error.isnot(None)).with_entities(func.count(func.distinct(Quality.sha256))).scalar()
    query = base
    band = args.get('band', '')
    if band == 'errors':
        query = query.filter(Quality.error.isnot(None))
    else:
        query = query.filter(Quality.score.isnot(None))
        for i, (low, _) in enumerate(BANDS):
            if band == str(low):
                query = query.filter(score >= low, score < (BANDS[i-1][0] if i else 101))
    if args.get('mode'):
        query = query.filter(Quality.mode == args['mode'])
    if args.get('camera'):
        query = query.filter(Quality.camera == args['camera'])
    if args.get('year', type=int):
        year = args.get('year', type=int)
        query = query.filter(db.or_(func.strftime('%Y', Quality.captured) == str(year),
                                    File.folder_path.contains('temporada '+str(year))))
    if args.get('folder'):
        query = query.filter(File.folder_path.contains(args['folder'], autoescape=True))
    if args.get('rider'):
        matches = db.session.query(RiderPhoto.sha256).join(RaceEntry).join(Rider).filter(
            RiderPhoto.status == 'confirmed', Rider.name.contains(args['rider'], autoescape=True))
        query = query.filter(Quality.sha256.in_(matches))
    page = max(1, args.get('page', 1, type=int))
    order = {'best': score.desc(), 'worst': score.asc(), 'date': Quality.captured.desc()}.get(
        args.get('sort'), Quality.created.desc())
    def ranked(pair):
        item = pair[0]
        return item.manual if item.manual is not None else item.score

    def burst(item, photo):
        if not item.captured or not item.signature:
            return [(item, photo)]
        delta = timedelta(seconds=3)
        nearby = base.filter(func.lower(File.folder_path) == photo.folder_path.lower(), Quality.camera == item.camera,
                             Quality.captured.between(item.captured-delta, item.captured+delta),
                             Quality.signature.isnot(None)).group_by(Quality.sha256).all()
        group = [p for p in nearby if (int(p[0].signature, 16) ^ int(item.signature, 16)).bit_count() <= (26 if item.mode == "sport" else 20)]
        return sorted(group, key=ranked, reverse=True)

    compare = args.get('compare')
    if compare:
        focus = base.filter(Quality.sha256 == compare, Quality.score.isnot(None)).first_or_404()
        rows = burst(*focus)
        pages = page = 1
        count = len(rows)
    else:
        query = query.group_by(Quality.sha256)
        count = query.with_entities(Quality.sha256).count()
        pages = max(1, (count+23)//24)
        page = min(page, pages)
        rows = query.order_by(order, Quality.sha256).offset((page-1)*24).limit(24).all()
    cards = []
    for item, photo in rows:
        group = rows if compare else burst(item, photo)
        value = ranked((item, photo))
        label = next((name for low, name in BANDS if value is not None and value >= low), 'Error')
        cards.append((item, photo, value, label, len(group), group[0][0].sha256 == item.sha256))
    cameras = [c for c, in db.session.query(Quality.camera).filter(Quality.camera.isnot(None)).distinct().order_by(Quality.camera)]
    def link(**params):
        from flask import url_for
        return url_for('photos.quality', **{**args.to_dict(), **params})
    return render_template('photos/quality.html', state=state, cards=cards, bands=BANDS, cameras=cameras,
                           page=page, pages=pages, count=count, compare=compare, total=total-errors,
                           errors=errors, token=token, link=link, args=args)
