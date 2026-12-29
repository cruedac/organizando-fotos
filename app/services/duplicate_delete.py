"""Borrado explícito de candidatas con una copia protegida por grupo."""
import ctypes
import hashlib
import json
import secrets
from pathlib import Path

from itsdangerous import URLSafeTimedSerializer, BadData

from app import db
from app.models.multimedia import MultimediaFile, MultimediaDuplicateReview, MultimediaOperationLock
from app.services.duplicate_review import _filtered_groups, _current_copy, validated_media_path
from app.services.duplicate_recycle import reviewed_images, _pair, _protect_copy
from app.services.multimedia_folder_discovery import mark_inventory_missing
from app.services.multimedia_indexer import calculate_sha256
from app.services.multimedia_operation_lock import paths_overlap

_signer = URLSafeTimedSerializer(secrets.token_bytes(32))


def selection(config, reference, filters):
    current = _current_copy() if reference else True
    _, groups, _ = _filtered_groups(config, reference, current=current, **filters)
    hashes = groups.with_entities(MultimediaFile.sha256).correlate(None)

    def copies(decision):
        return reviewed_images(config, decision, media=True).filter(
            current, MultimediaFile.sha256.in_(hashes)
        ).order_by(MultimediaFile.path).all()

    keepers = {}
    for item in copies('keep'):
        keepers.setdefault(item.sha256, []).append((item.id, item.path))
    rows = []
    for item in copies('candidate'):
        keep = keepers.get(item.sha256, [])
        if len(keep) != 1:
            raise ValueError('Revisa la copia que se conservará en el grupo de ' + item.path)
        rows.append(dict(id=item.id, path=item.path, folder=str(Path(item.path).parent),
                         size=item.size_bytes, digest=item.sha256, keep=keep[0]))
    if not rows:
        raise ValueError('No hay candidatas en estos grupos. Revisa los filtros aplicados.')
    return rows


def authorize(rows, data):
    fingerprint = hashlib.sha256(json.dumps(rows).encode()).hexdigest()
    step = data.get('step')
    if step == 'preview':
        return _signer.dumps(['warn', fingerprint])
    try:
        actual = _signer.loads(str(data.get('token')), max_age=600)
    except BadData:
        actual = None
    if step not in ('warn', 'delete') or actual != [step, fingerprint]:
        raise ValueError('La selección ha cambiado o el aviso ha caducado. Vuelve a empezar.')
    if step == 'warn':
        return _signer.dumps(['delete', fingerprint])
    if data.get('word') != 'eliminar':
        raise ValueError('Escribe eliminar para confirmar.')


def delete_one(config, row):
    import win32file
    import win32con

    def checked_paths():
        item, keep = _pair(config, row['id'], row['digest'], row['path'], media=True)
        if (keep.id, keep.path) != row['keep']:
            raise ValueError('Ha cambiado la copia que se conserva.')
        return validated_media_path(config, item), validated_media_path(config, keep)

    source, survivor = checked_paths()
    db.session.rollback()
    with _protect_copy(survivor):
        if source.samefile(survivor) or calculate_sha256(survivor) != row['digest']:
            raise ValueError('No se pudo verificar una copia independiente idéntica.')
        # Read and delete through the same handle. Deny concurrent writes and renames.
        handle = win32file.CreateFile(str(source), win32con.GENERIC_READ | 0x10000,
                                      win32con.FILE_SHARE_READ, None, win32con.OPEN_EXISTING,
                                      0x00200000, None)  # FILE_FLAG_OPEN_REPARSE_POINT
        try:
            digest = hashlib.sha256()
            while True:
                _, chunk = win32file.ReadFile(handle, 1024 * 1024)
                if not chunk:
                    break
                digest.update(chunk)
            if digest.hexdigest() != row['digest']:
                raise ValueError('El contenido de la candidata ha cambiado.')
            db.session.connection().exec_driver_sql('BEGIN IMMEDIATE')
            checked_paths()
            if any(paths_overlap(lock.root_path, row['path']) for lock in MultimediaOperationLock.query):
                raise ValueError('Hay un trabajo activo en esta ubicación.')
            mark_inventory_missing([row['path']])
            MultimediaDuplicateReview.query.filter_by(file_id=row['id']).delete()
            db.session.flush()
            # FileDispositionInfo
            flag = ctypes.c_ubyte(1)
            if not ctypes.windll.kernel32.SetFileInformationByHandle(
                    ctypes.c_void_p(int(handle)), 4, ctypes.byref(flag), ctypes.sizeof(flag)):
                raise ctypes.WinError()
        finally:
            handle.Close()
        db.session.commit()
