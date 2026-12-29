import unittest

from sqlalchemy import create_engine
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models.racing import (
    MultimediaFile, RaceEntry, RaceEvent, Rider, RiderPhoto, confirmed_photos,
)
from migrations.add_racing_catalog import upgrade


class RacingCatalogTest(unittest.TestCase):
    def test_catalog(self):
        engine = create_engine('sqlite://')
        with engine.begin() as conn:
            conn.exec_driver_sql('PRAGMA foreign_keys=ON')
            MultimediaFile.__table__.create(conn)
        upgrade(engine)
        digest = 'a' * 64
        with Session(engine) as session:
            session.add_all([Rider(id=i, name=str(i)) for i in (1, 2)])
            session.add(RaceEvent(id=1, season=2023, name='GP', circuit='Montmeló',
                                  category='MotoGP'))
            session.flush()
            for i in (1, 2):
                session.add(RaceEntry(id=i, event_id=1, rider_id=i, number=i))
                session.add(MultimediaFile(path=f'/{i}', filename=str(i), folder_path='/',
                                           extension='jpg', media_type='image', sha256=digest))
            session.flush()
            session.add_all([RiderPhoto(entry_id=1, sha256=digest, status='confirmed'),
                             RiderPhoto(entry_id=2, sha256=digest)])
            session.commit()
            upgrade(engine)
            self.assertEqual(len(session.execute(confirmed_photos(1)).all()), 2)
            self.assertFalse(session.execute(confirmed_photos(2)).all())
            session.rollback()
            for values in (dict(confidence=2), dict(status='invalid'), dict(entry_id=99),
                           dict(sha256='bad'), dict(sha256=digest)):
                with self.assertRaises(IntegrityError):
                    session.add(RiderPhoto(**({'entry_id': 1, 'sha256': 'b' * 64} | values)))
                    session.commit()
                session.rollback()
