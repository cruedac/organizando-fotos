import unittest

from flask import Flask

from app import db
from app.models.multimedia import MultimediaFile
from app.routes import main, maintenance, photos, racing, videos
from migrations.add_racing_catalog import upgrade


class RacingPageTest(unittest.TestCase):
    def setUp(self):
        app = Flask('app')
        app.config.update(TESTING=True, SECRET_KEY='test', SQLALCHEMY_DATABASE_URI='sqlite://')
        db.init_app(app)
        for module in (main, maintenance, photos, racing, videos):
            app.register_blueprint(module.bp)
        with app.app_context():
            MultimediaFile.__table__.create(db.engine)
            upgrade(db.engine)
            for i in (1, 2):
                db.session.add(MultimediaFile(path=f'/{i}', filename=f'{i}.jpg', folder_path='/',
                                              extension='jpg', media_type='image', sha256='a'*64))
            db.session.commit()
        self.client = app.test_client()
        self.url = '/photos/competition/'
        self.assertIn('Nueva identificación', self.read())
        with self.client.session_transaction() as session:
            self.token = session['racing_token']

    def read(self, query=''):
        response = self.client.get(self.url + query)
        self.assertEqual(response.status_code, 200)
        return response.get_data(as_text=True)

    def test_review(self):
        self.assertEqual(self.client.post(self.url).status_code, 403)
        data = dict(token=self.token, path='/1', action='propose', year=2023, number=88,
                    category='MotoGP', name='Piloto prueba', event='GP', circuit='Circuito')
        for year in (2023, 2024):
            data['year'] = year
            self.assertEqual(self.client.post(self.url, data=data).status_code, 302)
        self.assertIn('ya existe', self.client.post(self.url, data=data).get_data(as_text=True))
        self.assertIn('Piloto prueba', self.read())
        view = '?tab=pending&season=2023&rider=1'
        html = self.read(view)
        self.assertEqual(html.count('<img '), 1)
        self.assertIn(self.url + 'original/' + 'a'*64, html)
        self.assertIn('tab=confirmed', html)
        self.assertIn('season=2023', html)
        decision = dict(token=self.token, entry=1, digest='a'*64, action='confirmed')
        self.assertEqual(self.client.post(self.url + view, data=decision).status_code, 302)
        decision['action'] = 'rejected'
        self.client.post(self.url + view, data=decision)
        self.assertIn('1.jpg', self.read('?tab=confirmed&season=2023'))
        self.assertNotIn('1.jpg', self.read('?tab=confirmed&season=2024'))
        decision['action'] = 'pending'
        self.client.post(self.url + '?tab=confirmed', data=decision)
        decision['action'] = 'rejected'
        self.client.post(self.url + view, data=decision)
        self.assertIn('1.jpg', self.read('?tab=rejected'))
        self.assertNotIn('1.jpg', self.read(view))


    def test_linked_history(self):
        from app.models.racing import RiderPhoto
        from app.models.racing_finding import record_finding, RaceFinding
        data = dict(token=self.token, path='/1', action='propose', year=2023, number=88,
                    category='MotoGP', name='Piloto prueba', event='GP', circuit='Circuito')
        self.client.post(self.url,data=data)
        def page(state):
            return self.read('findings/?kind=finding&status='+state)
        with self.client.application.app_context():
            record_finding('a'*64, evidence='Informe original', number='88')
            record_finding('a'*64, evidence='Segundo dorsal',
                           description='Textos y posibles dorsales en MotoGP: 88, 46')
            db.session.commit()
            self.assertNotIn('Informe original', page('pending'))
            self.assertIn('Segundo dorsal', page('pending'))
            self.assertIn('Informe original', page('linked'))
            self.assertIn('Segundo dorsal', page('additional'))
            self.assertNotIn('Informe original', page('additional'))
            RiderPhoto.query.one().status='confirmed'
            db.session.commit()
            self.assertIn('Informe original', page('resolved'))
            self.assertIn('Segundo dorsal', page('pending'))
            RiderPhoto.query.one().status='rejected'
            db.session.commit()
            self.assertIn('Informe original', page('pending'))
            self.assertEqual(RaceFinding.query.filter_by(status='pending').count(),2)

    def test_findings(self):
        from app.models.racing_finding import record_finding, RaceFinding

        url = self.url + 'findings/'
        facts = dict(evidence='Dorsal visible', number='007', manufacturer='Ejemplo',
                     championship='Resistencia', source='https://example.org', season=2025)
        with self.client.application.app_context():
            upgrade(db.engine)
            with self.assertRaises(ValueError):
                record_finding('b'*64, **facts)
            ident = record_finding('a'*64, **facts)
            record_finding('a'*64, evidence='Cartel', circuit='Prueba')
            db.session.commit()
        self.assertEqual(self.client.post(url).status_code, 403)
        html = self.client.get(url + '?field=manufacturer&q=Ejemplo&season=2025').get_data(as_text=True)
        self.assertEqual(html.count('<img '), 1)
        self.assertIn('007', html)
        self.assertIn('Resistencia', html)
        self.assertNotIn('Cartel', html)
        data = dict(id=ident, previous='pending', action='confirmed', token=self.token)
        self.assertEqual(self.client.post(url, data=data).status_code, 302)
        self.client.post(url, data=dict(data, action='rejected'))
        with self.client.application.app_context():
            self.assertEqual(record_finding('a'*64, **facts), ident)
            db.session.commit()
            self.assertEqual(RaceFinding.query.count(), 2)
        self.assertIn('Ejemplo', self.client.get(url + '?status=confirmed').get_data(as_text=True))
        self.assertNotIn('Ejemplo', self.client.get(url + '?status=pending').get_data(as_text=True))
        self.client.post(self.url, data=dict(token=self.token, path='/1', action='propose',
                         year=2023, number=88, category='MotoGP', name='Piloto prueba',
                         event='GP', circuit='Circuito'))
        self.assertIn('Piloto prueba', self.client.get(url + '?field=driver&q=Piloto').get_data(as_text=True))


    def test_original(self):
        import hashlib
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from app.models.racing_finding import record_finding

        with TemporaryDirectory() as folder:
            from PIL import Image
            path = Path(folder) / 'prueba.jpg'
            Image.new('RGB', (1800, 1200), 'blue').save(path)
            content = path.read_bytes()
            digest = hashlib.sha256(content).hexdigest()
            url = self.url + 'original/' + digest
            self.client.application.config['MULTIMEDIA_ALLOWED_ROOTS'] = [folder]
            with self.client.application.app_context():
                for f in MultimediaFile.query.all():
                    f.sha256 = digest
                    f.path = str(path if f.id == 2 else path.with_name('ausente.jpg'))
                    f.size_bytes = len(content)
                db.session.commit()
            self.assertEqual(self.client.get(url).status_code, 404)
            with self.client.application.app_context():
                record_finding(digest, evidence='Marca visible', manufacturer='Ejemplo')
                db.session.commit()
            self.assertIn(url, self.read('findings/'))
            with self.client.get(url) as response:
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.data, content)
            self.client.application.config['MULTIMEDIA_ALLOWED_ROOTS'] = [str(path.parent / 'otra')]
            self.assertEqual(self.client.get(url).status_code, 404)
            self.client.application.config['MULTIMEDIA_ALLOWED_ROOTS'] = [folder]
            path.write_bytes(b'changed')
            self.assertEqual(self.client.get(url).status_code, 404)

    def test_separate_live_counts(self):
        from app.models.racing_finding import record_finding
        with self.client.application.app_context():
            record_finding('a'*64, evidence='Marca', manufacturer='Ejemplo', season=2023)
            db.session.commit()
        for year in (2024, 2023):
            self.client.post(self.url, data=dict(token=self.token, path='/1', action='propose',
                             year=year, number=88, category='MotoGP', name='Piloto prueba',
                             event='GP', circuit='Circuito'))
        self.assertEqual(self.client.get(self.url+'counts').json, {'pending': 2, 'findings': 0})
        self.assertEqual(self.client.get(self.url+'counts?season=2024&rider=1').json,
                         {'pending': 1, 'findings': 0})
        html = self.read('?tab=pending')
        self.assertLess(html.index('2023 · MotoGP'), html.index('2024 · MotoGP'))
        other = self.read('findings/?kind=finding&status=pending')
        self.assertNotIn('Ejemplo', other)
        self.assertIn('Ejemplo', self.read('findings/?kind=finding&status=linked'))
        self.assertNotIn('<article ', other)

    def test_pending_reassign(self):
        from app.models.racing import RiderPhoto
        url = self.url + '?tab=pending'
        for number in (1,2):
            self.client.post(self.url,data=dict(token=self.token,path='/1',action='propose',year=2023,
                number=number,category='MotoGP',name=f'Piloto {number}',event='GP',circuit='Circuito'))
        self.assertIn('Reasignar y confirmar', self.read('?tab=pending'))
        data=dict(token=self.token,action='reassign',selected=['1:'+'a'*64],entry='new',
                  year=2023,category='MotoGP',event='GP',circuit='Circuito',name='Nuevo',number=33)
        def states():
            with self.client.application.app_context():
                return {r.entry_id:r.status for r in RiderPhoto.query.all()}
        self.client.post(url,data=dict(data,year=2022))
        self.assertEqual(states(),{1:'pending',2:'pending'})
        self.client.post(url,data=data)
        self.assertEqual(states(),{1:'rejected',2:'pending',3:'confirmed'})
        self.client.post(url,data=dict(data,entry=2))
        self.assertEqual(states(),{1:'rejected',2:'pending',3:'confirmed'})

    def test_findings_reassign(self):
        from app.models.racing_finding import record_finding, RaceFinding
        from app.models.racing import RiderPhoto
        url=self.url+'findings/?kind=finding&status=pending'
        with self.client.application.app_context():
            ident=record_finding('a'*64, evidence='OCR original', team='Rojo',season=2023,category='MotoGP')
            db.session.commit()
        self.assertIn('Reasignar seleccionadas',self.read('findings/'))
        key=f'f{ident}:'+('a'*64)+':pending'
        data=dict(token=self.token,action='reassign',entry='new',year=2023,number=33,
                  category='MotoGP',name='Nuevo',event='GP',circuit='Circuito',selected=key)
        self.client.post(url,data=dict(data,year=2024))
        with self.client.application.app_context():
            self.assertEqual(RaceFinding.query.one().status,'pending')
        self.client.post(url,data=data)
        with self.client.application.app_context():
            original=RaceFinding.query.one()
            self.assertEqual(original.status,'rejected')
            self.assertEqual(original.evidence,'OCR original')
            self.assertEqual(RiderPhoto.query.one().status,'confirmed')

    def test_bulk_pending(self):
        for number in (1, 2, 3):
            data = dict(token=self.token, path='/1', action='propose', year=2023, number=number,
                        category='MotoGP', name=f'Piloto {number}', event='GP', circuit='Circuito')
            self.client.post(self.url, data=data)
        self.assertEqual(self.read('?tab=pending').count('name="selected"'), 3)
        url = self.url + '?tab=pending'
        selected = ['1:' + 'a'*64, '2:' + 'a'*64]
        data = dict(token=self.token, action='bulk', selected=selected)
        self.assertEqual(self.client.post(url, data=dict(data, token='bad')).status_code, 403)
        self.assertEqual(self.client.post(url, data=dict(data, selected=selected+['bad'])).status_code, 400)
        self.assertEqual(self.client.post(url, data=data).status_code, 302)
        self.client.post(url, data=data)
        self.assertEqual(self.read('?tab=confirmed').count('<img '), 2)
        self.assertEqual(self.read('?tab=pending').count('name="selected"'), 1)

    def test_finding_name(self):
        from app.models.racing_finding import record_finding, RaceFinding
        with self.client.application.app_context():
            ident = record_finding('a'*64, evidence='OCR', team='Rojo')
            db.session.commit()
        self.assertIn('Añadir piloto', self.read('findings/'))
        url = self.url + 'findings/'
        data = dict(id=ident, previous='pending', action='driver', driver='Ana Ruiz', token=self.token)
        self.assertEqual(self.client.post(url, data=dict(data, driver=' ')).status_code, 400)
        self.assertEqual(self.client.post(url, data=data).status_code, 302)
        self.assertIn('Ana Ruiz', self.read('findings/?status=pending'))
        self.client.post(url, data=dict(data, before='Ana Ruiz', action='driver_confirm'))
        self.client.post(url, data=dict(data, before='Ana Ruiz', driver='Otro'))
        with self.client.application.app_context():
            row = RaceFinding.query.one()
            self.assertEqual((row.driver, row.status), ('Ana Ruiz', 'confirmed'))

    def test_documents_offline(self):
        from datetime import date
        from unittest.mock import patch
        from app.services.racing_results import lookup, RaceDocument
        raw = b'<table><tr>Resultados</tr></table>'
        day = date(2024, 6, 22)
        result = dict(start=day, end=day, category='Fórmula 1', event='GP', circuit='Barcelona',
                      participants=[[44, 'Lewis Hamilton', 'Mercedes', 'Mercedes']],
                      source='https://www.formula1.com/test', document=raw)
        with self.client.application.app_context():
            with patch('app.services.racing_results.formula', return_value=[result]):
                lookup(day, 'Fórmula 1', {})
            ident = RaceDocument.query.one().id
        with patch('app.services.racing_results.urlopen', side_effect=AssertionError):
            html = self.read('documents/')
            self.assertIn('Lewis Hamilton', html)
            self.assertIn('Documentación oficial', html)
            self.assertIn('Ver PDF', html)
            from app.models.racing import Classification
            with self.client.application.app_context():
                race_id = Classification.query.one().id
            summary = self.read('view/?race='+str(race_id))
            self.assertIn('Lewis Hamilton', summary)
            self.assertIn('Fotos de la prueba', summary)
            self.assertIn('>Carrera<', summary)
            self.assertIn('>Original</a>', summary)
            with self.client.application.app_context():
                from app.services.racing_editions import complete_local, RaceEdition
                complete_local()
                version = RaceEdition.query.one()
                pdf = self.client.get(self.url + 'documents/pdf/' + str(version.id))
                self.assertEqual(pdf.mimetype, 'application/pdf')
                self.assertTrue(pdf.data.startswith(b'%PDF-'))
            response = self.client.get(self.url + 'documents/' + str(ident))
            self.assertEqual(response.data, raw)
            self.assertIn('attachment', response.headers['Content-Disposition'])

    def test_manual_inventory_and_all_categories(self):
        from app.models.racing import RaceEvent, RiderPhoto
        from app.models.racing_finding import record_finding
        with self.client.application.app_context():
            record_finding('a'*64, evidence='Prueba', category='Clio Cup')
            db.session.commit()
        self.assertIn('Ruta a Examinar', self.read())
        self.assertIn('Clio Cup', self.read())
        url = self.url+'manual-options/'
        self.assertEqual(self.client.get(url).json['folders'], ['/'])
        self.assertEqual(len(self.client.get(url,query_string={'folder':'/'}).json['photos']),2)
        data = dict(token=self.token, path='/1', folder='/', action='propose', year=2023,
                    number=88, category='Todas', name='Piloto prueba', event='GP', circuit='Circuito')
        def submit(**changes):
            return self.client.post(self.url,data=dict(data,**changes))
        self.assertIn('No se encontró',submit().get_data(as_text=True))
        self.assertIn('no pertenece',submit(folder='/otra',category='Moto2').get_data(as_text=True))
        self.assertEqual(submit(category='Moto2').status_code,302)
        with self.client.application.app_context():
            db.session.add(MultimediaFile(path='/3',filename='3.jpg',folder_path='/',
                                          extension='.jpg',media_type='image',sha256='b'*64))
            db.session.commit()
        self.assertEqual(submit(path='/3').status_code,302)
        self.assertEqual(submit(category='Moto3').status_code,302)
        self.assertIn('varias categorías', submit(path='/3').get_data(as_text=True))
        with self.client.application.app_context():
            self.assertEqual(RaceEvent.query.count(),2)
            self.assertEqual(RiderPhoto.query.count(),3)
