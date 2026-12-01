"""Shared database lock coordinating inventory and visual jobs per root."""
from app import db
from app.models.multimedia import MultimediaOperationLock


def acquire_operation_lock(root_path: str, job_type: str, job_id: int, scan_token: str):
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
