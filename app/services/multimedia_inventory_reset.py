"""Safely clear persisted multimedia inventory data without dropping schema."""
from sqlalchemy import text

from app import db
from app.models.multimedia import MultimediaDiscoveryJob, MultimediaMetadataJob
from app.services.multimedia_folder_discovery import (
    recover_expired_discovery_jobs,
    stop_discovery_job,
)

INVENTORY_TABLES = (
    'multimedia_metadata_checkpoint',
    'multimedia_metadata',
    'multimedia_metadata_job',
    'multimedia_duplicate_review',
    'multimedia_visual_job',
    'multimedia_index_job',
    'multimedia_discovery_job',
    'multimedia_operation_lock',
    'multimedia_discovered_file',
    'multimedia_folder',
    'multimedia_root',
    'multimedia_file',
)


def clear_multimedia_inventory() -> dict:
    """Stop discoverers, refuse unsafe legacy workers, then delete atomically."""
    from app.services.multimedia_metadata_jobs import ACTIVE, recover_metadata_jobs

    recover_metadata_jobs()
    if MultimediaMetadataJob.query.filter(MultimediaMetadataJob.status.in_(ACTIVE)).first():
        raise RuntimeError('No se puede limpiar: hay un worker de metadatos activo.')
    recover_expired_discovery_jobs()
    active_discoveries = MultimediaDiscoveryJob.query.filter(
        MultimediaDiscoveryJob.status.in_(('pending', 'running', 'stopping'))
    ).all()
    for job in active_discoveries:
        stop_discovery_job(job.id)

    with db.engine.connect() as connection:
        connection.exec_driver_sql('BEGIN IMMEDIATE')
        try:
            active = {}
            for table_name in (
                'multimedia_index_job',
                'multimedia_visual_job',
                'multimedia_discovery_job',
                'multimedia_metadata_job',
            ):
                active[table_name] = connection.execute(text(
                    'SELECT id FROM {} WHERE status IN '
                    "('pending', 'running', 'stopping')".format(table_name)
                )).fetchall()
            locks = connection.execute(text(
                'SELECT root_path FROM multimedia_operation_lock'
            )).fetchall()
            if any(active.values()) or locks:
                raise RuntimeError(
                    'No se puede limpiar: hay una operación multimedia activa '
                    'que todavía no ha confirmado su parada.'
                )
            for table_name in INVENTORY_TABLES:
                connection.exec_driver_sql(
                    'DELETE FROM "{}"'.format(table_name)
                )
            connection.commit()
        except Exception:
            connection.rollback()
            raise

    return {'cleared_tables': list(INVENTORY_TABLES)}
