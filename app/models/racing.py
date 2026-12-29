"""Catálogo de competición independiente del inventario regenerable."""
from sqlalchemy import CheckConstraint, UniqueConstraint, select

from app import db
from app.models.multimedia import MultimediaFile


class Rider(db.Model):
    __tablename__ = 'racing_rider'

    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.Text, nullable=False, index=True)
    __table_args__ = (CheckConstraint("length(trim(name)) > 0"),)


class RaceEvent(db.Model):
    __tablename__ = 'racing_event'

    id = db.Column(db.Integer, primary_key=True)
    season = db.Column(db.Integer, nullable=False)
    name = db.Column(db.Text, nullable=False)
    circuit = db.Column(db.Text, nullable=False)
    category = db.Column(db.Text, nullable=False)
    __table_args__ = (
        UniqueConstraint('season', 'name', 'circuit', 'category'),
        CheckConstraint("season BETWEEN 1900 AND 9999 AND length(trim(name)) > 0 "
                        "AND length(trim(circuit)) > 0 AND length(trim(category)) > 0"),
    )


class RaceEntry(db.Model):
    __tablename__ = 'racing_entry'

    id = db.Column(db.Integer, primary_key=True)
    event_id = db.Column(db.ForeignKey('racing_event.id'), nullable=False)
    rider_id = db.Column(db.ForeignKey('racing_rider.id'), nullable=False, index=True)
    number = db.Column(db.Integer, nullable=False)
    team = db.Column(db.Text)
    manufacturer = db.Column(db.Text)
    __table_args__ = (
        UniqueConstraint('event_id', 'number'),
        UniqueConstraint('event_id', 'rider_id'),
        CheckConstraint("typeof(number) = 'integer' AND number BETWEEN 0 AND 999"),
    )


class RiderPhoto(db.Model):
    __tablename__ = 'racing_rider_photo'

    sha256 = db.Column(db.String(64), primary_key=True)
    entry_id = db.Column(db.ForeignKey('racing_entry.id'), primary_key=True, index=True)
    confidence = db.Column(db.Float)
    evidence = db.Column(db.Text)
    status = db.Column(db.Text, nullable=False, server_default='pending')
    __table_args__ = (
        CheckConstraint("length(sha256) = 64 AND sha256 NOT GLOB '*[^0-9a-f]*'"),
        CheckConstraint("confidence BETWEEN 0 AND 1"),
        CheckConstraint("status IN ('pending', 'confirmed', 'rejected')"),
    )


def confirmed_photos(rider_id):
    """Consulta ejecutable con db.session.execute, una fila por ruta y participación."""
    return (
        select(MultimediaFile, RaceEntry, RaceEvent)
        .select_from(RaceEntry)
        .join(RaceEvent, RaceEntry.event_id == RaceEvent.id)
        .join(RiderPhoto, RiderPhoto.entry_id == RaceEntry.id)
        .join(MultimediaFile, MultimediaFile.sha256 == RiderPhoto.sha256)
        .where(RaceEntry.rider_id == rider_id, RiderPhoto.status == 'confirmed',
               MultimediaFile.status == 'indexed')
    )


class Classification(db.Model):
    __tablename__ = 'racing_classification'

    id = db.Column(db.Integer, primary_key=True)
    source = db.Column(db.Text, nullable=False, unique=True)
    start = db.Column(db.Date, nullable=False)
    end = db.Column(db.Date, nullable=False)
    category = db.Column(db.Text, nullable=False)
    event = db.Column(db.Text, nullable=False)
    circuit = db.Column(db.Text, nullable=False)
    participants = db.Column(db.JSON, nullable=False)
    mixed = db.Column(db.Boolean, nullable=False, default=False)
    fetched_at = db.Column(db.DateTime, nullable=False, server_default=db.func.current_timestamp())


class RaceDocument(db.Model):
    __tablename__ = 'racing_document'

    id = db.Column(db.Integer, primary_key=True)
    source = db.Column(db.Text, nullable=False, unique=True)
    kind = db.Column(db.String(4), nullable=False)
    content = db.Column(db.LargeBinary, nullable=False)
    fetched_at = db.Column(db.DateTime, nullable=False, server_default=db.func.current_timestamp())


class RaceEdition(db.Model):
    """Copia generada, separada del documento oficial y del registro para OCR."""
    __tablename__ = 'racing_edition'

    id = db.Column(db.Integer, primary_key=True)
    race_id = db.Column(db.ForeignKey('racing_classification.id'), nullable=False, index=True)
    source = db.Column(db.Text, nullable=False, unique=True)
    label = db.Column(db.Text, nullable=False)
    participants = db.Column(db.JSON, nullable=False)
    content = db.deferred(db.Column(db.LargeBinary, nullable=False))
