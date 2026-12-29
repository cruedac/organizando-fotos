import unittest
from app.services import racing_support as support
from app import db
from app.models.racing import Classification, RaceEdition, RaceDocument
import test_racing_scheduler as fixtures


class SupportTest(unittest.TestCase):
    def test_calendar(self):
        self.assertEqual(list(support.categories(2004)),[])
        self.assertEqual(list(support.categories(2005)),['GP2'])
        self.assertEqual(list(support.categories(2017)),['Fórmula 2','GP3'])
        self.assertEqual(list(support.categories(2021)),['Fórmula 3'])
        self.assertEqual(list(support.categories(2026)),['Fórmula 2','Fórmula 3'])

    def test_local_repair(self):
        case=fixtures.SchedulerTest()
        case.setUp()
        self.addCleanup(case.doCleanups)
        def block(laps):
            return '<table>'+''.join(f'<tr><td>{n}</td><td>{n}</td><td>Person {n}</td><td>Team</td><td>{laps}</td><td>1:30</td></tr>' for n in range(1,21))+'</table>'
        raw=('<title>2010 Catalunya GP2 Series round</title>8 May 2010'+
             block('1:20')+block('36')+block('27')).encode()
        with case.app.app_context():
            self.assertEqual(support.sync_one(2010,'GP2',lambda url:raw),3)
            self.assertEqual(support.sync_one(2010,'GP2',self.fail),0)
            RaceEdition.query.filter_by(label='Sprint').delete()
            db.session.commit()
            self.assertEqual(support.sync_one(2010,'GP2',self.fail),1)
            self.assertEqual(Classification.query.count(),1)
            self.assertEqual(RaceDocument.query.count(),1)
            self.assertEqual(RaceEdition.query.count(),3)
            with self.assertRaises(ValueError):
                support.history(raw,2011,'GP2')
