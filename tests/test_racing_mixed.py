import unittest
from contextlib import closing
from datetime import date
from types import SimpleNamespace

import test_racing_scheduler as fixtures
from app import db
from app.models.multimedia import MultimediaFile
from app.models.racing import Classification, RiderPhoto, RaceEvent
from app.services import racing_scheduler as jobs
from app.services.racing_results import BARCELONA
from app.services.racing_vision import classification, online_match
from app.routes.racing import _unidentified


class MixedTests(unittest.TestCase):
    def setUp(self):
        case = fixtures.SchedulerTest()
        case.setUp()
        self.addCleanup(case.doCleanups)
        self.case = case
        self.path = case.progress
        self.app = case.app
        jobs.change(self.path,'pause')
        with self.app.app_context():
            for i,(category,name,team) in enumerate([
                    ('Fórmula 1','A Driver','Mercedes'),('Fórmula 2','B Pilot','Campos Racing'),
                    ('Fórmula 3','C Rider','Prema Racing')]):
                db.session.add(Classification(category=category,source=f'https://test/{i}',
                    start=date(2024,6,21),end=date(2024,6,23),event='Barcelona',
                    circuit=BARCELONA,participants=[[11,name,team,'']]))
            db.session.commit()

    def test_driver_conflicts(self):
        with self.app.app_context():
            reader=SimpleNamespace(classifications={})
            def search(name):
                return classification(reader,name,2024,'Fórmula 1',None,'2024:06:22')
            rows=search('F1')
            self.assertEqual(len(rows),3)
            self.assertIsNone(online_match(rows,11,{'racing'}))
            self.assertIsNone(online_match(rows,11,{'prema','campos'}))
            self.assertEqual(online_match(rows,11,{'campos'})[0][0],'Fórmula 2')
            self.assertEqual(len(search('F1 Monza')),1)
            self.assertFalse(search('test F1'))

    def test_manual(self):
        with self.app.app_context(), closing(jobs.connect(self.path)) as conn:
            for file in MultimediaFile.query.all():
                conn.execute("INSERT INTO dot_progress(path,sha256,result) VALUES(?,?,'unidentified')",
                             (file.path,file.sha256))
            conn.commit()
            job=jobs.prepare_mixed(self.app,_unidentified())
            self.assertEqual(job,jobs.prepare_mixed(self.app,_unidentified()))
            self.assertEqual(jobs.snapshot(self.path)['mixed_job']['target'],3)
            jobs.tick(self.app,self.path,lambda:self.fail('unrequested start'))
            self.assertFalse(jobs.snapshot(self.path)['runs'])
            jobs.change(self.path,'save',1,60)
            jobs.change(self.path,'mixed')
            def read(im):
                return {'11':.99,'Campos':.99}
            read.classifications={}
            jobs.tick(self.app,self.path,lambda:read)
            jobs.change(self.path,'pause')
            jobs.tick(self.app,self.path,lambda:self.fail('paused'))
            self.assertEqual(jobs.snapshot(self.path)['mixed_job']['processed'],1)
            jobs.change(self.path,'mixed')
            for _ in range(3):
                jobs.tick(self.app,self.path,lambda:read)
            info=jobs.snapshot(self.path)
            self.assertEqual(info['mixed_job']['state'],'completed')
            self.assertEqual(len(info['runs']),3)
            self.assertFalse(info['enabled'])
            self.assertEqual(RiderPhoto.query.filter_by(status='pending').count(),3)
            self.assertEqual(RaceEvent.query.filter_by(category='Fórmula 2').count(),1)
