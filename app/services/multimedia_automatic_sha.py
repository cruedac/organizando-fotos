"""Dispatch durable SHA-256 requests after a discovery is promoted."""

from pathlib import Path
from threading import Lock, Thread
from time import sleep

from sqlalchemy.exc import OperationalError
from app import db
from app.models.multimedia import MultimediaDiscoveryJob, MultimediaFolder, MultimediaIndexJob, MultimediaRoot
from app.services.multimedia_index_jobs import (
    IndexJobConflict, create_index_job, index_waiting_for_lock, recover_expired_index_jobs,
)
from app.services.multimedia_index_worker import start_index_process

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
            if index_waiting_for_lock(root.root_path):
                return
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
        if job is not None and job.status == 'pending':
            start_index_process(app, job.id)
    except (IndexJobConflict, OperationalError):
        db.session.rollback()
    except Exception as exc:
        db.session.rollback()
        linked_job = automatic_sha_job(discovery_id)
        if linked_job is not None:
            # Only the launcher may terminate a claimed attempt. Leave it recoverable.
            app.logger.exception('No se pudo despachar el SHA del descubrimiento %s', discovery_id)
            return
        discovery = db.session.get(MultimediaDiscoveryJob, discovery_id)
        if discovery is not None:
            discovery.automatic_sha_error = str(exc)[:1000]
        db.session.commit()
        app.logger.exception('No se pudo iniciar el SHA-256 del descubrimiento %s', discovery_id)


def recover_automatic_sha(app):
    with _dispatch_lock:
        recover_expired_index_jobs()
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
            ),
        ).with_entities(MultimediaDiscoveryJob.id).order_by(MultimediaDiscoveryJob.id).all()
        for (discovery_id,) in pending:
            _start_automatic_sha(app, discovery_id)


def start_sha_supervisor(app):
    """Reconcile durable intents even when the previous Flask parent has exited."""
    if app.testing:
        return

    def observe():
        from app.services.multimedia_metadata_jobs import recover_metadata_jobs
        from app.services.visual_indexer import recover_expired_visual_jobs

        while True:
            sleep(15)
            with app.app_context():
                try:
                    recover_metadata_jobs()
                    recover_expired_visual_jobs()
                    recover_automatic_sha(app)
                except OperationalError:
                    db.session.rollback()
                    app.logger.warning('Se reintentará la supervisión multimedia tras una incidencia SQLite.')

    Thread(target=observe, name='sha-supervisor', daemon=True).start()
