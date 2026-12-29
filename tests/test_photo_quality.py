import hashlib
import tempfile
import unittest
from pathlib import Path

from flask import Flask
from PIL import Image, ImageFilter

from app import db
from app.routes import main, maintenance, photos, racing, videos
from app.models.multimedia import MultimediaFile, MultimediaMetadata
from app.models.racing import RaceEntry, RiderPhoto, Rider, RaceEvent
from app.services.photo_quality import Quality, Plan, tick, measure, rating, analyze


class QualityTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.app = app = Flask('app')
        app.config.update(TESTING=True, SECRET_KEY='test', MULTIMEDIA_ALLOWED_ROOTS=[str(root)],
                          RACING_ROOT=str(root/'Carreras'),
                          SQLALCHEMY_DATABASE_URI='sqlite:///'+str(root/'test.sqlite'))
        db.init_app(app)
        for module in (main, maintenance, photos, racing, videos):
            app.register_blueprint(module.bp)
        with app.app_context():
            for cls in (MultimediaFile, MultimediaMetadata, Quality, Plan, RaceEvent, Rider, RaceEntry, RiderPhoto):
                cls.__table__.create(db.engine)
            (root/'Carreras').mkdir()
            self.paths = []
            self.hashes = []
            for i, folder in enumerate([root/'Carreras',root/'Carreras',root]):
                p = folder/f'{i}.jpg'
                exif = Image.Exif()
                exif[306] = f'2023:09:02 11:15:0{i}'
                exif[272] = 'Test'
                Image.new('RGB',(90,60),(30+i*30,40,50)).save(p,exif=exif)
                h = hashlib.sha256(p.read_bytes()).hexdigest()
                self.paths.append(p)
                self.hashes.append(h)
                db.session.add(MultimediaFile(path=str(p),filename=p.name,folder_path=str(folder),
                                              extension='.jpg',media_type='image',sha256=h))
            db.session.commit()
            self.addCleanup(db.engine.dispose)
        self.url = '/photos/quality/'
        self.client = app.test_client()
        self.assertEqual(self.client.get(self.url).status_code,200)
        with self.client.session_transaction() as session:
            self.data = dict(token=session['quality_token'],quantity=2,minutes=60,mode='auto')

    def post(self, action, **data):
        response = self.client.post(self.url,data=dict(self.data,action=action,**data))
        self.assertEqual(response.status_code,302)

    def test_schedule_and_review(self):
        self.assertEqual(self.client.post(self.url).status_code,403)
        self.post('enable')
        tick(self.app)
        tick(self.app)
        h = self.hashes[0]
        self.assertIn('Comparar 2',self.client.get(self.url).get_data(as_text=True))
        self.assertIn('Posible ráfaga',self.client.get(self.url+'?compare='+h).get_data(as_text=True))
        self.post('pause')
        self.post('rate',digest=h,manual='0')
        self.post('run')
        tick(self.app)
        with self.app.app_context():
            self.assertEqual(Quality.query.filter_by(mode='sport').count(),2)
            self.assertEqual(Quality.query.filter_by(mode='general').count(),1)
            self.assertFalse(Plan.query.one().enabled)
            analyze(self.app,1,h)
            self.assertEqual(db.session.get(Quality,h).manual,0)
        self.post('mode',digest=h)
        self.assertIn('1 resultados',self.client.get(self.url+'?band=0&sort=best&year=2023&camera=Test&folder=Carreras&mode=general').get_data(as_text=True))
        self.post('rate',digest=h,manual='')
        self.assertEqual([hashlib.sha256(p.read_bytes()).hexdigest() for p in self.paths],self.hashes)

    def test_changed_original(self):
        self.paths[0].write_bytes(b'changed')
        self.post('run')
        tick(self.app)
        with self.app.app_context():
            self.assertEqual(Plan.query.one().errors,1)
            self.assertIsNone(db.session.get(Quality,self.hashes[0]).score)
        self.post('retry',digest=self.hashes[0])
        with self.app.app_context():
            self.assertIsNone(db.session.get(Quality,self.hashes[0]))

    def test_blur(self):
        image = Image.new('L',(400,400))
        for x in range(0,400,20):
            image.paste(200,(x,0,x+10,400))
        blurred=image.filter(ImageFilter.GaussianBlur(6))
        for mode in ('general','sport'):
            self.assertGreater(rating(measure(image,image.size)[0],mode),
                               rating(measure(blurred,blurred.size)[0],mode))
