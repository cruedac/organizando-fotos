"""Observaciones por contenido, con o sin piloto identificado."""
import hashlib
import json

from sqlalchemy import CheckConstraint
from sqlalchemy.dialects.sqlite import insert

from app import db
from app.models.multimedia import MultimediaFile
from app.services.duplicate_review import exact_indexed_condition

FIELDS = {
    'discipline': 'Disciplina', 'championship': 'Campeonato', 'category': 'Categoría',
    'season': 'Temporada', 'event': 'Prueba', 'circuit': 'Circuito',
    'vehicle': 'Tipo de vehículo', 'manufacturer': 'Marca', 'model': 'Modelo',
    'team': 'Equipo', 'number': 'Dorsal', 'driver': 'Piloto o copiloto',
    'description': 'Otros detalles',
}


class RaceFinding(db.Model):
    __tablename__ = 'racing_finding'

    id = db.Column(db.Integer, primary_key=True)
    sha256 = db.Column(db.String(64), nullable=False, index=True)
    fingerprint = db.Column(db.String(64), nullable=False, unique=True)
    discipline = db.Column(db.Text, index=True)
    championship = db.Column(db.Text)
    category = db.Column(db.Text, index=True)
    season = db.Column(db.Integer, index=True)
    event = db.Column(db.Text)
    circuit = db.Column(db.Text)
    vehicle = db.Column(db.Text)
    manufacturer = db.Column(db.Text, index=True)
    model = db.Column(db.Text)
    team = db.Column(db.Text)
    number = db.Column(db.Text)
    driver = db.Column(db.Text)
    description = db.Column(db.Text)
    evidence = db.Column(db.Text, nullable=False)
    source = db.Column(db.Text)
    confidence = db.Column(db.Float)
    status = db.Column(db.Text, nullable=False, server_default='pending', index=True)
    created_at = db.Column(db.DateTime, nullable=False, server_default=db.func.current_timestamp())
    __table_args__ = (
        CheckConstraint("length(sha256) = 64 AND sha256 NOT GLOB '*[^0-9a-f]*'"),
        CheckConstraint("confidence BETWEEN 0 AND 1"),
        CheckConstraint("season BETWEEN 1900 AND 9999 AND typeof(season) = 'integer' OR season IS NULL"),
        CheckConstraint("length(trim(evidence)) > 0"),
        CheckConstraint("status IN ('pending', 'confirmed', 'rejected')"),
    )


def record_finding(sha256, *, evidence, source=None, confidence=None, **facts):
    """Recibe el SHA verificado por Dot. El llamante confirma la transacción."""
    if set(facts) - FIELDS.keys():
        raise ValueError('Campo de competición desconocido.')
    clean = {k: ' '.join(str(v).split()) for k, v in facts.items()
             if v is not None and str(v).strip()}
    if not clean or not (evidence or '').strip():
        raise ValueError('Se requiere un hallazgo y sus indicios.')
    if 'season' in clean:
        clean['season'] = int(clean['season'])
    if confidence is not None and not 0 <= confidence <= 1:
        raise ValueError('Confianza fuera de rango.')
    if not MultimediaFile.query.filter(exact_indexed_condition(), MultimediaFile.media_type == 'image',
                                       MultimediaFile.sha256 == sha256).first():
        raise ValueError('Imagen ausente del inventario validado.')
    key = json.dumps(clean, sort_keys=True, ensure_ascii=False).casefold()
    fingerprint = hashlib.sha256((sha256 + key).encode()).hexdigest()
    statement = insert(RaceFinding.__table__).values(
        sha256=sha256, fingerprint=fingerprint, evidence=evidence.strip(),
        source=source, confidence=confidence, **clean
    ).on_conflict_do_nothing(index_elements=['fingerprint'])
    db.session.execute(statement)
    return RaceFinding.query.filter_by(fingerprint=fingerprint).one().id
