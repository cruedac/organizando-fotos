import hashlib
import unittest
from PIL import Image, ImageDraw

from app import db
from app.models.multimedia import MultimediaFile
from app.models.racing import RiderPhoto
from app.services import racing_training as model
import test_racing_scheduler as fixtures


class TrainingTests(unittest.TestCase):
    def setUp(self):
        case = fixtures.SchedulerTest()
        case.setUp()
        self.addCleanup(case.doCleanups)
        self.case = case
        self.client = case.client
        self.url = case.url.replace('analysis/', 'training/')
        self.digest = case.hashes[0]
        self.mark = self.url + self.digest + '/1/'

    def test_marks(self):
        self.assertEqual(self.client.get(self.mark).status_code,200)
        self.assertEqual(self.client.post(self.mark).status_code,403)
        self.assertEqual(self.client.get(self.url+self.case.hashes[1]+'/1/').status_code,404)
        with self.client.session_transaction() as session:
            token = session['racing_token']
        def send(action, box):
            return self.client.post(self.mark,data=dict(token=token,number='16',action=action,box=box),
                                    follow_redirects=True)
        with self.case.app.app_context():
            send('save','[0,0,2,1]')
            self.assertFalse(model.labels())
            self.assertIn(b'Marca guardada',send('save','[0.1,0.2,0.6,0.7]').data)
            self.assertEqual(len(model.labels()),1)
            send('remove','')
            self.assertFalse(model.labels())

    def test_version_and_holdout(self):
        with self.case.app.app_context():
            for i in range(6):
                path = self.case.folder / f'sample-{i}.jpg'
                photo=Image.new('RGB',(140,90),(i*25,10,10))
                ImageDraw.Draw(photo).text((40,30),'16',fill='white')
                photo.save(path)
                digest=hashlib.sha256(path.read_bytes()).hexdigest()
                db.session.add(MultimediaFile(path=str(path),folder_path=str(path.parent),filename=path.name,
                    media_type='image',extension='.jpg',sha256=digest))
                db.session.add(RiderPhoto(sha256=digest,entry_id=1,status='confirmed'))
                db.session.commit()
                model.save_label(digest,1,16,[.26,.31,.40,.48])
            run=model.train({digest})
            self.assertEqual(len(run['labels']),5)
            self.assertEqual(run['skipped'],1)
            self.assertNotIn(digest,{x['digest'] for x in run['labels']})
            self.assertEqual(model.active_weights().shape,(181,))
            with self.assertRaises(ValueError):
                model.version('../escape')
            with self.assertRaises(ValueError):
                model.train({digest,run['labels'][0]['digest']})
            self.assertEqual(model.read(model.root()/'active.json'),run['name'])

    def test_learned_windows_require_consensus(self):
        import numpy as np
        from app.services.racing_numbers import read_trained
        from unittest.mock import Mock
        engine=Mock()
        box=[[5,6,40,32]]
        gray=np.zeros((80,100),np.uint8)
        engine.text_rec.return_value=([('15',.99)]*6,None)
        self.assertEqual(read_trained(engine,gray,box)[0]['number'],15)
        engine.text_rec.return_value=([('15',.99)]*5+[('45',.98)],None)
        self.assertFalse(read_trained(engine,gray,box))
