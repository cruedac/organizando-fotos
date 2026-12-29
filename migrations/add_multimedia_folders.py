"""Add persistent multimedia roots, folders, and discovery jobs."""
from __future__ import annotations

import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))


def upgrade(engine):
    """Create only the new discovery tables and indexes."""
    from app.models.multimedia import (
        MultimediaDiscoveryJob,
        MultimediaFolder,
        MultimediaRoot,
    )

    with engine.begin() as connection:
        for model in (MultimediaRoot, MultimediaFolder, MultimediaDiscoveryJob):
            model.__table__.create(bind=connection, checkfirst=True)
        for model in (MultimediaRoot, MultimediaFolder, MultimediaDiscoveryJob):
            for index in model.__table__.indexes:
                index.create(bind=connection, checkfirst=True)


def downgrade(engine):
    """Drop only the added discovery tables (and their discovery data)."""
    from app.models.multimedia import (
        MultimediaDiscoveryJob,
        MultimediaFolder,
        MultimediaRoot,
    )

    with engine.begin() as connection:
        for model in (MultimediaDiscoveryJob, MultimediaFolder, MultimediaRoot):
            model.__table__.drop(bind=connection, checkfirst=True)
