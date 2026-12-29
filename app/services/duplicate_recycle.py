"""Reciclaje explícito de duplicados exactos."""
import os
from contextlib import contextmanager

from app import db
from app.models.multimedia import MultimediaFile, MultimediaDuplicateReview, MultimediaOperationLock
from app.services.duplicate_review import (
    _configured_roots, _roots_filter, exact_indexed_condition,
    review_decision_condition, validated_media_path,
)
from app.services.multimedia_folder_discovery import mark_inventory_missing
from app.services.multimedia_indexer import calculate_sha256
from app.services.multimedia_operation_lock import paths_overlap


def reviewed_images(config, decision, *, media=False):
    query = MultimediaFile.query.join(
        MultimediaDuplicateReview, review_decision_condition()
    ).filter(
        exact_indexed_condition(), MultimediaFile.media_type.in_(('image', 'video') if media else ('image',)),
        MultimediaDuplicateReview.decision == decision,
    )
    allowed = _roots_filter(_configured_roots(config))
    return query.filter(allowed) if allowed is not None else query


def _pair(config, file_id, digest, path, *, media=False):
    candidate = reviewed_images(config, 'candidate', media=media).filter(
        MultimediaFile.id == file_id, MultimediaFile.sha256 == digest, MultimediaFile.path == path,
    ).first()
    if not candidate:
        raise ValueError('La candidata ha cambiado. Actualiza la lista.')
    copies = reviewed_images(config, 'keep', media=media).filter(MultimediaFile.sha256 == digest).limit(2).all()
    if len(copies) != 1:
        raise ValueError('El grupo necesita una única foto marcada para conservar.')
    return candidate, copies[0]


def _signature(path):
    info = path.stat()
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


@contextmanager
def _protect_copy(path):
    if os.name != 'nt':
        raise ValueError('Solo disponible en Windows.')
    import win32file
    import win32con
    # Deny writes and deletion of the surviving copy during verification and recycling.
    handle = win32file.CreateFile(str(path), win32con.GENERIC_READ, win32con.FILE_SHARE_READ,
                                  None, win32con.OPEN_EXISTING, 0, None)
    try:
        yield
    finally:
        handle.Close()


def _recycle(path, expected):
    import pythoncom
    import win32file
    from win32com.server.exception import COMException
    from win32com.server.policy import DesignatedWrapPolicy
    from win32com.shell import shell, shellcon

    if win32file.GetDriveType(path.anchor) != 3 or path.resolve(strict=True) != path:
        raise ValueError('Solo se admiten discos locales fijos sin redirecciones.')

    class RecycleOnly(DesignatedWrapPolicy):
        _com_interfaces_ = [shell.IID_IFileOperationProgressSink]
        _public_methods_ = ['PreDeleteItem', 'PostDeleteItem']
        recycled = False

        def __init__(self):
            self._wrap_(self)

        def PreDeleteItem(self, flags, item):
            if (not flags & shellcon.TSF_DELETE_RECYCLE_IF_POSSIBLE
                    or os.path.normcase(item.GetDisplayName(shellcon.SIGDN_FILESYSPATH)) != os.path.normcase(str(path))
                    or _signature(path) != expected):
                raise COMException(scode=-2147467260)  # E_ABORT

        def PostDeleteItem(self, flags, item, result, destination):
            # The shell also returns nonzero success HRESULTs.
            self.recycled = 0 <= result < 0x80000000 and destination is not None

    pythoncom.CoInitializeEx(pythoncom.COINIT_APARTMENTTHREADED)
    try:
        operation = pythoncom.CoCreateInstance(
            shell.CLSID_FileOperation, None, pythoncom.CLSCTX_INPROC_SERVER, shell.IID_IFileOperation,
        )
        recycle_on_delete = 0x00080000
        operation.SetOperationFlags(
            recycle_on_delete | shellcon.FOF_ALLOWUNDO | shellcon.FOF_WANTNUKEWARNING | shellcon.FOF_SILENT
            | shellcon.FOF_NOCONFIRMATION | shellcon.FOF_NOERRORUI | shellcon.FOFX_EARLYFAILURE
        )
        item = shell.SHCreateItemFromParsingName(str(path), None, shell.IID_IShellItem)
        sink = RecycleOnly()
        operation.DeleteItem(item, pythoncom.WrapObject(sink, shell.IID_IFileOperationProgressSink))
        operation.PerformOperations()
        if operation.GetAnyOperationsAborted() or not sink.recycled or path.exists():
            raise OSError('Windows no confirmó el envío a la papelera.')
    finally:
        pythoncom.CoUninitialize()


def recycle_candidate(config, file_id, digest, path):
    candidate, keep = _pair(config, file_id, digest, path)
    source = validated_media_path(config, candidate)
    survivor = validated_media_path(config, keep)
    identity = keep.id, keep.path
    db.session.rollback()
    with _protect_copy(survivor):
        expected = _signature(source)
        if source.samefile(survivor):
            raise ValueError('Ambas rutas apuntan al mismo archivo.')
        for photo in (survivor, source):
            if calculate_sha256(photo) != digest:
                raise ValueError('El contenido ha cambiado. Revisa de nuevo el grupo.')
        # Serialize review changes only after both full reads.
        db.session.connection().exec_driver_sql('BEGIN IMMEDIATE')
        try:
            candidate, keep = _pair(config, file_id, digest, path)
            if (keep.id, keep.path) != identity or _signature(source) != expected:
                raise ValueError('La foto o la decisión de conservación ha cambiado.')
            if any(paths_overlap(lock.root_path, path) for lock in MultimediaOperationLock.query):
                raise ValueError('Hay un trabajo activo en esta ubicación.')
            mark_inventory_missing([path])
            db.session.flush()
            _recycle(source, expected)
            db.session.commit()
        except Exception:
            db.session.rollback()
            raise
