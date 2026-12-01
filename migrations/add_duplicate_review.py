"""Idempotent migration for persisted exact-duplicate review decisions."""
from __future__ import annotations

import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))


def upgrade(engine):
    from app.models.multimedia import MultimediaDuplicateReview

    MultimediaDuplicateReview.__table__.create(bind=engine, checkfirst=True)
    for index in MultimediaDuplicateReview.__table__.indexes:
        index.create(bind=engine, checkfirst=True)
