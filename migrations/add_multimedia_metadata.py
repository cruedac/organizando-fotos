"""Create the metadata results and future job tables without backfilling."""


def upgrade(engine):
    from app.models.multimedia import MultimediaMetadata, MultimediaMetadataJob

    with engine.begin() as connection:
        for model in (MultimediaMetadata, MultimediaMetadataJob):
            model.__table__.create(connection, checkfirst=True)
