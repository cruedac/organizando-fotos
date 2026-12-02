"""Dispatch durable SHA-256 requests after a discovery is promoted."""

from pathlib import Path
from threading import Lock

from app import db
from app.models.multimedia import MultimediaDiscoveryJob, MultimediaFolder, MultimediaIndexJob, MultimediaRoot
from app.services.multimedia_indexer import IndexJobConflict, create_index_job, resume_index_job, start_index_thread
from app.services.multimedia_operation_lock import release_operation_lock

_dispatch_lock = Lock()


def automatic_sha_job(discovery_id):
    return MultimediaIndexJob.query.filter_by(
        automatic_discovery_job_id=discovery_id,
    ).one_or_none()


def _start_automatic_sha(app, discovery_id):
    discovery = db.session.get(MultimediaDiscoveryJob, discovery_id)
    if (
        discovery is None or discovery.status != 'completed'
        or discovery.file_manifest_version != 1
        or not discovery.automatic_sha_path or discovery.automatic_sha_error
    ):
        return
    job = None
    try:
        root = db.session.get(MultimediaRoot, discovery.root_id)
        job = automatic_sha_job(discovery_id)
        if job is None:
            if root is None or root.active_generation != discovery.generation:
                raise ValueError('La generación del descubrimiento ya no está activa.')
            folder = MultimediaFolder.query.filter_by(
                root_id=root.id, discovery_generation=discovery.generation,
                path=discovery.automatic_sha_path,
            ).one_or_none()
            if folder is None:
                raise ValueError('La carpeta seleccionada no figura en el manifiesto activo.')
            job = create_index_job(
                Path(folder.path), operation_root=Path(root.root_path),
                force_rehash=discovery.verification_path is not None,
                discovery_root_id=root.id, discovery_generation=discovery.generation,
                discovery_folder_id=folder.id, automatic_discovery_job_id=discovery_id,
            )
        elif job.status == 'interrupted' and job.started_at is None:
            if MultimediaIndexJob.query.filter_by(active_lock='inventory').first():
                return
            job = resume_index_job(job.id, operation_root=Path(root.root_path))
        if job is not None and job.status == 'pending':
            start_index_thread(app, job.id)
    except IndexJobConflict:
        db.session.rollback()
    except Exception as exc:
        db.session.rollback()
        linked_job = automatic_sha_job(discovery_id)
        if job is None and linked_job is not None:
            # A concurrent dispatcher won the unique index.
            return
        if linked_job is not None:
            updated = MultimediaIndexJob.query.filter_by(
                id=linked_job.id, status='pending',
            ).update({
                'status': 'interrupted', 'active_lock': None,
                'lease_expires_at': None, 'phase': 'worker_lost',
            }, synchronize_session=False)
            if updated:
                release_operation_lock(linked_job.scan_token)
        discovery = db.session.get(MultimediaDiscoveryJob, discovery_id)
        if discovery is not None:
            discovery.automatic_sha_error = str(exc)[:1000]
        db.session.commit()
        app.logger.exception('No se pudo iniciar el SHA-256 del descubrimiento %s', discovery_id)


def recover_automatic_sha(app):
    with _dispatch_lock:
        pending = MultimediaDiscoveryJob.query.outerjoin(
            MultimediaIndexJob,
            MultimediaIndexJob.automatic_discovery_job_id == MultimediaDiscoveryJob.id,
        ).filter(
            MultimediaDiscoveryJob.status == 'completed',
            MultimediaDiscoveryJob.automatic_sha_path.isnot(None),
            MultimediaDiscoveryJob.automatic_sha_error.is_(None),
            (
                MultimediaIndexJob.id.is_(None)
                | (MultimediaIndexJob.status == 'pending')
                | (
                    (MultimediaIndexJob.status == 'interrupted')
                    & MultimediaIndexJob.started_at.is_(None)
                )
            ),
        ).with_entities(MultimediaDiscoveryJob.id).order_by(MultimediaDiscoveryJob.id).all()
        for (discovery_id,) in pending:
            _start_automatic_sha(app, discovery_id)
