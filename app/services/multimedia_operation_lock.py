"""Shared database lock coordinating inventory and visual jobs per root."""
import ntpath
import os

from sqlalchemy.exc import IntegrityError

from app import db
from app.models.multimedia import MultimediaOperationLock


def paths_overlap(first: str, second: str) -> bool:
    path_module = ntpath if ntpath.isabs(first) and not os.path.isabs(first) else os.path
    first, second = (path_module.normcase(path_module.normpath(path)) for path in (first, second))
    try:
        return path_module.commonpath((first, second)) in (first, second)
    except ValueError:
        return False


def acquire_operation_lock(root_path: str, job_type: str, job_id: int, scan_token: str):
    locks = MultimediaOperationLock.query
    if job_type not in ('metadata', 'inventory'):
        locks = locks.filter(MultimediaOperationLock.job_type.in_(('metadata', 'inventory')))
    if any(paths_overlap(root_path, lock.root_path) for lock in locks):
        raise IntegrityError('Overlapping multimedia operation', None, None)
    db.session.add(MultimediaOperationLock(
        root_path=root_path,
        job_type=job_type,
        job_id=job_id,
        scan_token=scan_token,
    ))


def release_operation_lock(scan_token: str) -> None:
    db.session.query(MultimediaOperationLock).filter_by(
        scan_token=scan_token
    ).delete(synchronize_session=False)
