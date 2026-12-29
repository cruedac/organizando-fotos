"""Añade el catálogo de pilotos durante el arranque de Flask."""


def upgrade(engine):
    from app.models.racing_finding import RaceFinding
    from app.models.racing import Classification, RaceDocument, RaceEdition, RaceEntry, RaceEvent, Rider, RiderPhoto

    with engine.begin() as connection:
        connection.exec_driver_sql('BEGIN IMMEDIATE')
        for model in (Rider, RaceEvent, RaceEntry, RiderPhoto, RaceFinding, Classification, RaceDocument, RaceEdition):
            model.__table__.create(bind=connection, checkfirst=True)
