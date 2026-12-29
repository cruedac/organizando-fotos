import hashlib
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from flask import Flask
from PIL import Image

from app import db
from app.models.multimedia import MultimediaFile, MultimediaMetadata
from app.models.racing import RaceEntry, RaceEvent, Rider, RiderPhoto
from app.models.racing_finding import RaceFinding
from app.routes import main, maintenance, photos, racing, videos
from app.services import racing_scheduler as jobs
from app.services.racing_vision import scope
from migrations.add_racing_catalog import upgrade


class SchedulerTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.progress = self.root / 'dot_carreras.sqlite'
        self.app = app = Flask('app')
        app.config.update(TESTING=True, SECRET_KEY='test', SQLALCHEMY_DATABASE_URI='sqlite://',
                          MULTIMEDIA_ALLOWED_ROOTS=[str(self.root)], RACING_ROOT=str(self.root),
                          RACING_PROGRESS_PATH=self.progress)
        db.init_app(app)
        for module in (main, maintenance, photos, racing, videos):
            app.register_blueprint(module.bp)
        with app.app_context():
            MultimediaFile.__table__.create(db.engine)
            MultimediaMetadata.__table__.create(db.engine)
            upgrade(db.engine)
            self.folder = self.root / 'Temporada 2024' / '01-F1'
            self.folder.mkdir(parents=True)
            self.hashes = []
            for i in range(4):
                p = self.folder / (str(i) + '.jpg')
                exif = Image.Exif()
                exif[306] = '2024:06:22 12:45:00'
                Image.new('RGB', (80, 60), (i*60, 120, 115)).save(p, exif=exif)
                digest = hashlib.sha256(p.read_bytes()).hexdigest()
                self.hashes.append(digest)
                db.session.add(MultimediaFile(path=str(p), folder_path=str(p.parent), filename=p.name,
                                              media_type='image', extension='.jpg', sha256=digest))
            db.session.add(RaceEvent(id=1, season=2024, name='GP', category='Fórmula 1', circuit='Test'))
            db.session.add(Rider(id=1, name='Piloto de prueba'))
            db.session.flush()
            db.session.add(RaceEntry(id=1, event_id=1, rider_id=1, manufacturer='Ferrari', number=16))
            db.session.flush()
            db.session.add(RiderPhoto(entry_id=1, sha256=self.hashes[0], status='confirmed'))
            db.session.commit()
        jobs.initialize(self.progress)
        with closing(jobs.connect(self.progress)) as conn, conn:
            conn.execute("INSERT INTO dot_progress(path,sha256,result) VALUES('old',?,'pending')",
                         (self.hashes[0],))
        self.client = app.test_client()
        self.url = '/photos/competition/analysis/'


    def test_recursive_folder_queue(self):
        url = '/photos/competition/folder-analysis/'
        self.client.get(self.url)
        with self.client.session_transaction() as session:
            token = session['racing_token']
        self.assertEqual(self.client.post(url).status_code, 403)
        jobs.change(self.progress, 'save', 2, 60)
        with self.app.app_context():
            for parent in (self.folder.parent, self.root / 'Temporada 2024-extra'):
                p = parent / 'Otros' / 'sub' / 'otra.jpg'
                p.parent.mkdir(parents=True)
                Image.new('RGB', (80,60)).save(p)
                db.session.add(MultimediaFile(path=str(p), folder_path=str(p.parent), filename=p.name,
                    media_type='image', extension='.jpg', sha256=hashlib.sha256(p.read_bytes()).hexdigest()))
            db.session.commit()
        data = dict(token=token, folder=str(self.folder.parent), category='Todas')
        self.assertIn(data['folder'], self.client.get('/photos/competition/manual-options/').json['folders'])
        first = self.client.post(url, data=data).json['job']
        self.assertEqual(first['target'], 5)
        self.assertEqual(first, self.client.post(url, data=data).json['job'])
        jobs.change(self.progress, 'pause')
        jobs.tick(self.app, self.progress)
        self.assertEqual(self.client.get(url).json['job']['processed'], 0)
        jobs.change(self.progress, 'resume')
        for n in (2,4,5):
            jobs.tick(self.app, self.progress, lambda: lambda im: {'16': .99, 'Ferrari': .99})
            job = self.client.get(url).json['job']
            self.assertEqual(job['processed'], n)
            self.assertEqual(job['errors'], 0)
        self.assertEqual(job['state'], 'completed')
        with self.app.app_context():
            self.assertEqual(RiderPhoto.query.filter_by(status='confirmed').count(), 1)


    def test_folder_orders_and_legacy(self):
        from datetime import datetime
        with self.app.app_context(), closing(jobs.connect(self.progress)) as conn:
            photos = MultimediaFile.query.order_by(MultimediaFile.id).all()
            for photo, name, day in zip(photos, ['B-F1', 'A-MotoGP', 'B-F1', 'C'], [2, 1, None, 3]):
                photo.folder_path = str(self.folder.parent / name)
                photo.path = str(Path(photo.folder_path) / photo.filename)
                if day:
                    db.session.add(MultimediaMetadata(path=photo.path, sha256=photo.sha256,
                        captured_at=datetime(2024, 1, day), size_bytes=1, mtime_ns=1, profile_version=1))
            db.session.commit()
            query = jobs.folder_files(str(self.folder.parent))
            for key, ids in {'folder':[2,1,3,4], 'inventory':[1,2,3,4],
                             'oldest':[2,1,4,3], 'newest':[4,1,2,3],
                             'championship':[1,3,2,4]}.items():
                self.assertEqual([r.id for r in jobs.plan.ordered_files(query, key)], ids)
            with self.assertRaises(ValueError):
                jobs.enqueue_folder(conn, str(self.folder.parent), 'invalid')
            jobs.enqueue_folder(conn, str(self.folder.parent))
            with conn:
                conn.execute('UPDATE racing_folder_jobs SET last_id=1,processed=1')
            job = conn.execute('SELECT * FROM racing_folder_jobs').fetchone()
            self.assertEqual(job['ordering'], 'folder')
            self.assertEqual([r[0] for r in jobs.folder_batch(conn, job, 2)], [2,3])
            with conn:
                jobs.advance_folder(conn, job, 2, errors=1)
            job = conn.execute('SELECT * FROM racing_folder_jobs').fetchone()
            self.assertEqual([r[0] for r in jobs.folder_batch(conn, job, 2)], [3,4])
            rows, current = jobs.plan.progress(conn, job)
            self.assertEqual([r['done'] for r in rows], [1,1,0])
            self.assertEqual(rows[1]['riders'], 1)
            self.assertEqual(rows[0]['errors'], 1)
        html = self.client.get('/photos/competition/folder-progress/').get_data(as_text=True)
        self.assertIn('A-MotoGP', html)
        self.assertIn('B-F1', html)
        self.assertIn('anteriores a la actualización', html)

    def test_folder_screen(self):
        base = '/photos/competition/'
        html = self.client.get(base).get_data(as_text=True)
        self.assertIn('folder-order', html)
        self.assertIn('Carpetas de la A a la Z', html)
        with self.client.session_transaction() as session:
            token = session['racing_token']
        data = dict(folder=str(self.folder), token=token, category='Todas', ordering='newest')
        result = self.client.post(base+'folder-analysis/', data=data).json
        self.assertEqual(result['job']['ordering'], 'newest')
        jobs.change(self.progress, 'save', 2, 60)
        for count in (2,4):
            jobs.tick(self.app, self.progress, lambda: lambda im: {})
            html = self.client.get(base+'folder-progress/?id=1').get_data(as_text=True)
            self.assertIn(f'{count} / 4', html)
        self.assertIn('Finalizada', html)


    def test_investigation_conflict_and_cache(self):
        from datetime import date, datetime
        from unittest.mock import patch
        from app.models.racing import Classification, RaceDocument
        from app.services.racing_investigation import investigate
        with self.app.app_context():
            photo = db.session.get(MultimediaFile, 1)
            photo.size_bytes = photo.mtime_ns = 1
            db.session.add(MultimediaMetadata(path=photo.path, profile_version=1, size_bytes=1,
                mtime_ns=1, captured_at=datetime(2024, 6, 22)))
            rows = [[n, f'Piloto {n}', f'Marca{n}', f'Marca{n}'] for n in range(1, 7)]
            db.session.add(Classification(start=date(2024,6,21), end=date(2024,6,23),
                event='GP', category='Fórmula 1', circuit='Test', participants=rows,
                source='https://www.formula1.com/en/results/2024/races/1/spain/race-result'))
            db.session.commit()
            finding = RaceFinding(sha256=photo.sha256, season=2024, manufacturer='Marca2',
                                  category='Fórmula 1', number='1')
            raw = '<table>'+''.join(f'<tr><td>1</td><td>{n}</td><td>{name}</td><td>{team}</td></tr>'
                for n,name,team,_ in rows)+'</table>'
            with patch('app.services.racing_results.download',return_value=raw.encode()) as fetch:
                result = investigate(finding, 1)
                self.assertTrue(result['choices'][0]['conflict'])
                self.assertIn('#2', result['warnings'][0])
                self.assertEqual(fetch.call_count, 5)
                self.assertEqual(RaceDocument.query.count(), 5)
                fetch.side_effect = AssertionError('No debe acceder a Internet')
                self.assertFalse(investigate(finding, 2)['choices'][0]['conflict'])
                self.assertEqual(finding.number, '1')
                finding.season = 2023
                self.assertNotIn('choices', investigate(finding, 2))

    def test_racing_exif_and_suggestions(self):
        from app.routes.racing import _pilot_suggestions
        from app.services.multimedia_metadata import PROFILE_VERSION
        with self.app.app_context():
            photo = db.session.get(MultimediaFile, 1)
            endpoint = f'/photos/competition/findings/exif/{photo.id}/{photo.sha256}'
            self.assertIn('extracción está pendiente', self.client.get(endpoint).get_data(as_text=True))
            photo.size_bytes = photo.mtime_ns = 1
            db.session.add(MultimediaMetadata(path=photo.path, profile_version=PROFILE_VERSION,
                size_bytes=1, mtime_ns=1, status='processed', camera_model='Canon de prueba'))
            db.session.add(RaceFinding(sha256=photo.sha256, fingerprint='demo', evidence='OCR',
                driver='PÍLOTO DE PRUEBA', status='pending'))
            db.session.commit()
            self.assertEqual(_pilot_suggestions(), ['Piloto de prueba'])
            self.assertIn('Canon de prueba',self.client.get(endpoint).get_data(as_text=True))
            self.assertEqual(self.client.get(endpoint+'x').status_code,404)

    def test_extract_one_photo(self):
        from unittest.mock import patch
        from app.models.multimedia import MultimediaOperationLock
        from app.services import multimedia_metadata as meta
        self.app.config.update(MULTIMEDIA_EXIFTOOL=str(self.root / 'exiftool.exe'),
                               MULTIMEDIA_METADATA_BATCH_TIMEOUT=30)
        with self.app.app_context():
            MultimediaOperationLock.__table__.create(db.engine)
            photo = db.session.get(MultimediaFile, 1)
            path = photo.path
            info = Path(path).stat()
            photo.size_bytes, photo.mtime_ns = info.st_size, info.st_mtime_ns
            url = f'/photos/competition/findings/exif/{photo.id}/{photo.sha256}'
            db.session.commit()
            self.assertIn('Extraer y guardar EXIF', self.client.get(url).get_data(as_text=True))
            self.assertEqual(self.client.post(url).status_code, 403)
            with self.client.session_transaction() as session:
                data = dict(token=session['racing_token'])
            tags = {'EXIF:Model': 'Canon temporal', 'EXIF:DateTimeOriginal': '2024:06:22 14:01:02'}
            with patch.object(meta, '_read_version', return_value='13.0'), patch.object(
                    meta, '_extract_paths', return_value={path:(tags,None)}) as extract:
                page = self.client.post(url, data=data, follow_redirects=True)
                self.assertIn('Canon temporal',page.get_data(as_text=True))
                self.assertNotIn('Extraer y guardar EXIF',page.get_data(as_text=True))
                self.client.post(url, data=data)
                extract.assert_called_once()
                row = MultimediaMetadata.query.one()
                self.assertEqual(row.sha256,self.hashes[0])
                self.assertEqual(row.captured_at.year,2024)
                row.status = 'outdated'
                db.session.commit()
                extract.return_value = {path:(None,'file_extraction_error')}
                self.client.post(url, data=data)
                self.assertEqual(MultimediaMetadata.query.one().camera_model,'Canon temporal')
                self.assertEqual(hashlib.sha256(Path(path).read_bytes()).hexdigest(),self.hashes[0])

    def test_omit_resume_and_restore(self):
        base='/photos/competition/'
        with self.app.app_context(), closing(jobs.connect(self.progress)) as conn:
            extra=self.folder.parent/'02-F1'
            extra.mkdir()
            photo=db.session.get(MultimediaFile,4)
            dest=extra/photo.filename
            dest.write_bytes(Path(photo.path).read_bytes())
            photo.path,photo.folder_path=str(dest),str(extra)
            db.session.commit()
            jobs.enqueue_folder(conn,str(self.folder.parent))
        def pause(image):
            jobs.change(self.progress,'pause')
            return {}
        jobs.tick(self.app,self.progress,lambda:pause)
        page=self.client.get(base+'folder-progress/').get_data(as_text=True)
        self.assertIn('Omitir',page)
        with self.client.session_transaction() as session:
            token=session['racing_token']
        url=base+'folder-omission/'
        data=dict(folder=str(self.folder),token=token,omit='1')
        self.assertEqual(self.client.post(url).status_code,403)
        self.assertEqual(self.client.post(url,data=data).status_code,200)
        self.assertIn(str(self.folder),self.client.get(self.url).get_data(as_text=True))
        self.assertFalse(jobs.snapshot(self.progress)['enabled'])
        jobs.change(self.progress,'resume')
        jobs.tick(self.app,self.progress,lambda:lambda image:{})
        job=self.client.get(base+'folder-analysis/').json['job']
        self.assertEqual((job['processed'],job['state']),(2,'omitted'))
        with closing(jobs.connect(self.progress)) as conn,self.app.app_context():
            self.assertFalse(jobs.selection(self.app,conn,jobs.schedule(conn),0))
        self.client.post(url,data=dict(data,omit='0'))
        jobs.tick(self.app,self.progress,lambda:lambda image:{})
        job=self.client.get(base+'folder-analysis/').json['job']
        self.assertEqual((job['processed'],job['state']),(4,'completed'))
        self.assertEqual(jobs.snapshot(self.progress)['omitted'],[])

    def test_omit_during_batch(self):
        with self.app.app_context(), closing(jobs.connect(self.progress)) as conn:
            jobs.enqueue_folder(conn,str(self.folder))
        def omit(image):
            with closing(jobs.connect(self.progress)) as conn:
                jobs.plan.set_omitted(conn,str(self.folder),True)
            return {}
        jobs.tick(self.app,self.progress,lambda:omit)
        self.assertEqual(jobs.snapshot(self.progress)['runs'][0]['processed'],1)
        self.assertIn('Omitida',self.client.get('/photos/competition/folder-progress/').get_data(as_text=True))

    def test_coverage_queue(self):
        url = '/photos/competition/coverage/'
        self.assertIn('Procesar sin intento', self.client.get(url).get_data(as_text=True))
        self.assertIn('25.0', self.client.get(url+'?export=csv').get_data(as_text=True))
        with self.client.session_transaction() as session:
            token = session['racing_token']
        self.assertEqual(self.client.post(url).status_code,403)
        data = dict(folder=str(self.folder), action='new', token=token)
        self.assertIn('folder-progress', self.client.post(url,data=data).location)
        self.client.post(url,data=data)
        with closing(jobs.connect(self.progress)) as conn, conn:
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM racing_folder_files').fetchone()[0],3)
            conn.execute("INSERT INTO dot_progress(path,sha256,result) VALUES('prior',?,'finding')",(self.hashes[1],))
        jobs.tick(self.app,self.progress,lambda:lambda image:{})
        self.assertEqual(jobs.snapshot(self.progress)['runs'][0]['processed'],2)

    def test_coverage_retry(self):
        url = '/photos/competition/coverage/'
        with closing(jobs.connect(self.progress)) as conn, conn:
            conn.execute("INSERT INTO racing_retry VALUES(?,?,?,?)",(self.hashes[2],'old','fallo de prueba',0))
        self.assertIn('fallo de prueba',self.client.get(url).get_data(as_text=True))
        with self.client.session_transaction() as session:
            token = session['racing_token']
        data = dict(folder=str(self.folder),action='error',token=token)
        self.app.config['MULTIMEDIA_ALLOWED_ROOTS']=[str(self.root/'other')]
        self.assertNotIn('folder-progress',self.client.post(url,data=data).location)
        self.app.config['MULTIMEDIA_ALLOWED_ROOTS']=[str(self.root)]
        self.assertIn('folder-progress',self.client.post(url,data=data).location)
        jobs.tick(self.app,self.progress,lambda:lambda image:{})
        self.assertEqual(jobs.snapshot(self.progress)['retry'],0)
        self.assertEqual(jobs.snapshot(self.progress)['runs'][0]['processed'],1)

    def test_automatic_rules(self):
        self.client.get(self.url)
        with self.client.session_transaction() as session:
            token = session['racing_token']
        def filters(include, exclude):
            return self.client.post(self.url, data=dict(token=token, action='filters',
                                                        include=include, exclude=exclude))
        filters('moto', '')
        self.assertIn('Sin coincidencia', self.client.get(self.url+'folders').get_data(as_text=True))
        filters('moto, F1', '')
        during = []
        def read(image):
            during.append(self.client.get(self.url+'status').json)
            filters('F1', '01-f1')
            return {}
        jobs.tick(self.app, self.progress, lambda: read)
        self.assertEqual(len(during), 1)
        self.assertEqual(during[0]['runs'][0]['folder'], str(self.folder))
        self.assertEqual(during[0]['remaining'], [str(self.folder)])
        self.assertIn('Excluida por', self.client.get(self.url+'folders').get_data(as_text=True))
        filters('', '')
        with self.app.app_context(), closing(jobs.connect(self.progress)) as conn:
            self.assertEqual(len(jobs.selection(self.app,conn,jobs.schedule(conn),0)),2)

    def test_catalog_status(self):
        url='/photos/competition/catalog-status/'
        jobs.change(self.progress,'pause')
        client=self.client
        self.assertIn('Parcial',client.get(url).get_data(as_text=True))
        self.assertEqual(len(client.get(url+'?export=csv&year=2023').data.splitlines()),1)
        self.assertEqual(len(client.get(url+'?export=csv&category=Fórmula+1').data.splitlines()),2)
        with client.session_transaction() as session:
            token=session['racing_token']
        self.assertEqual(client.post(url).status_code,403)
        data=dict(folder=str(self.folder),mode='new',token=token)
        plan=client.post(url,data=data).json
        self.assertEqual(plan['photos'],3)
        self.assertEqual(client.post(url,data=dict(data,stamp='stale')).status_code,400)
        self.assertIn('folder-progress',client.post(url,data=dict(data,stamp=plan['stamp'])).json['link'])
        self.assertFalse(jobs.snapshot(self.progress)['enabled'])
        jobs.change(self.progress,'resume')
        jobs.tick(self.app,self.progress,lambda:lambda im: {})
        self.assertEqual(jobs.snapshot(self.progress)['runs'][0]['processed'],3)
        self.assertIn('Completa',client.get(url+'?export=csv').get_data(as_text=True))

    def test_bulk_reanalysis(self):
        from app.models.racing_finding import record_finding
        self.client.get(self.url)
        with self.client.session_transaction() as session:
            token = session['racing_token']
        url = self.url+'folders'
        child = self.folder/'extra'
        child.mkdir()
        with self.app.app_context():
            for i,digest in enumerate((self.hashes[1],'a'*64)):
                p = child/f'{i}.jpg'
                db.session.add(MultimediaFile(path=str(p),folder_path=str(child),filename=p.name,
                    media_type='image',extension='.jpg',sha256=digest))
            record_finding(self.hashes[2], evidence='Marca visible',manufacturer='Ferrari')
            db.session.commit()
        jobs.save_rules(self.progress,dict(exclude='01-f1'))
        jobs.change(self.progress,'pause')
        with closing(jobs.connect(self.progress)) as conn, conn:
            conn.execute("INSERT INTO dot_progress(path,sha256,result) VALUES(?,?,'unidentified')",
                         (str(self.folder/'1.jpg'),self.hashes[1]))
            conn.execute('INSERT INTO racing_retry VALUES(?,?,?,?)',(self.hashes[3],'old','error',0))
        data = dict(token=token,folder=[str(self.folder),str(child)])
        self.assertEqual(self.client.post(url).status_code,403)
        for mode,expected in [('all',5),('finding',1),('error',1),('unidentified',1),('unconfirmed',4)]:
            data['mode']=mode
            preview=self.client.post(url,data=data).json
            self.assertEqual(preview['photos'],expected)
        data['stamp']=preview['stamp']
        response=self.client.post(url,data=data)
        self.assertEqual(len(response.json['ids']),2)
        self.assertEqual(self.client.post(url,data=data).status_code,400)
        self.assertFalse(jobs.snapshot(self.progress)['enabled'])
        with closing(jobs.connect(self.progress)) as conn:
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM racing_folder_files').fetchone()[0],4)
        with self.app.app_context():
            db.session.add(RiderPhoto(entry_id=1,sha256=self.hashes[1],status='confirmed'))
            db.session.commit()
        jobs.change(self.progress,'resume')
        jobs.tick(self.app,self.progress,lambda:lambda im: {})
        with closing(jobs.connect(self.progress)) as conn:
            self.assertEqual(conn.execute('SELECT state FROM racing_folder_files WHERE sha256=?',
                                          (self.hashes[1],)).fetchone()[0],'skipped')

    def test_automatic_folders(self):
        self.client.get(self.url)
        with self.client.session_transaction() as session:
            token = session['racing_token']
        url = '/photos/competition/folder-omission/'
        data = dict(folder=str(self.folder), token=token, omit='1', automatic='1')
        before = jobs.snapshot(self.progress)
        page = self.client.get(self.url+'folders').get_data(as_text=True)
        self.assertIn('data-automatic="1"', page)
        self.assertIn('<td>3</td>', page)
        self.assertEqual(before['available'], jobs.snapshot(self.progress)['available'])
        self.assertEqual(self.client.post(url, data=dict(data, folder=str(self.folder/'missing'))).status_code,400)
        self.assertTrue(self.client.post(url, data=data).json['omitted'])
        self.assertNotIn('data-automatic="1"', self.client.get(self.url+'folders').get_data(as_text=True))
        with self.app.app_context(), closing(jobs.connect(self.progress)) as conn:
            self.assertFalse(jobs.selection(self.app,conn,jobs.schedule(conn),0))
        self.assertFalse(self.client.post(url, data=dict(data, omit='0')).json['omitted'])
        self.assertIn('data-automatic="1"', self.client.get(self.url+'folders').get_data(as_text=True))

    def test_racing_gallery_filters(self):
        with self.app.app_context():
            db.session.get(RaceEntry,1).team='Equipo A'
            db.session.add(Rider(id=2,name='Segundo piloto'))
            db.session.flush()
            db.session.add(RaceEntry(id=2,event_id=1,rider_id=2,number=20,team='Equipo B'))
            db.session.flush()
            db.session.add(RiderPhoto(entry_id=2,sha256=self.hashes[0],status='confirmed'))
            db.session.commit()
        base='/photos/competition/'
        html=self.client.get(base+'view/').get_data(as_text=True)
        self.assertEqual(html.count('<article'),1)
        self.assertIn('#20 Segundo piloto',html)
        params=dict(season=2024,category='Fórmula 1',rider=1,team='Equipo A')
        html=self.client.get(base+'view/',query_string=params).get_data(as_text=True)
        self.assertIn('#16 Piloto de prueba',html)
        self.assertNotIn('#20 Segundo piloto',html)
        self.assertEqual(self.client.get(base+'statistics/',query_string=params).status_code,200)
        params['team']='Equipo B'
        self.assertNotIn('<article',self.client.get(base+'view/',query_string=params).get_data(as_text=True))

    def test_controls(self):
        self.assertIn('Análisis automático', self.client.get(self.url).get_data(as_text=True))
        with self.client.session_transaction() as session:
            token = session['racing_token']
        self.assertEqual(self.client.post(self.url).status_code, 403)
        for n in (0, 5):
            self.client.post(self.url, data=dict(token=token, action='save', quantity=n, minutes=30))
            data = self.client.get(self.url+'status').json
            self.assertEqual(data['quantity'], n or 150)
            self.assertEqual(data['minutes'], 30 if n else 60)
        self.client.post(self.url, data=dict(token=token, action='pause'))
        jobs.tick(self.app, self.progress)
        self.assertFalse(jobs.snapshot(self.progress)['runs'])

    def test_review_and_interval(self):
        jobs.change(self.progress, 'save', 2, 60)
        values = iter([{'16': .98, 'Ferrari': .97}, {'Ducati': .93}])
        jobs.tick(self.app, self.progress, lambda: lambda image: next(values))
        jobs.tick(self.app, self.progress, lambda: self.fail('Intervalo ignorado'))
        snap = jobs.snapshot(self.progress)
        self.assertEqual(len(snap['runs']), 1)
        self.assertEqual(snap['total'], 3)
        self.assertEqual(snap['runs'][0]['proposals'], 1)
        self.assertEqual(snap['runs'][0]['findings'], 1)
        with self.app.app_context():
            self.assertEqual(RiderPhoto.query.filter_by(status='confirmed').count(), 1)
            self.assertEqual(RiderPhoto.query.filter_by(status='pending').one().sha256, self.hashes[1])
            self.assertEqual(RaceFinding.query.one().manufacturer, 'Ducati')
        jobs.change(self.progress, 'now')
        jobs.tick(self.app, self.progress, lambda: lambda image: {})
        self.assertEqual(jobs.snapshot(self.progress)['total'], 4)

    def test_lock_recovery_and_changed_file(self):
        with jobs.exclusive(self.progress) as ok:
            self.assertTrue(ok)
            jobs.tick(self.app, self.progress, lambda: self.fail('Lote simultáneo'))
        with closing(jobs.connect(self.progress)) as conn, conn:
            conn.execute("INSERT INTO racing_runs(state) VALUES('running')")
        jobs.tick(self.app, self.progress)
        self.assertFalse(jobs.snapshot(self.progress)['enabled'])
        jobs.change(self.progress, 'resume')
        (self.folder / '1.jpg').write_bytes(b'changed')
        with self.assertLogs(self.app.logger, level='ERROR'):
            jobs.tick(self.app, self.progress, lambda: lambda image: {})
        snap = jobs.snapshot(self.progress)
        self.assertEqual(snap['retry'], 1)
        self.assertEqual(snap['total'], 3)

    def test_extra_championships(self):
        from app.services.racing_vision import save_result
        self.assertEqual(scope('Temporada 2026/01-F1/02-F2'), (2026, 'Fórmula 2'))
        self.assertEqual(scope('Temporada 2026/Fórmula 3'), (2026, 'Fórmula 3'))
        self.assertEqual(scope('Temporada 2024/04-abril/01-elms'), (2024, 'ELMS'))
        self.assertIsNone(scope("Temporada 2004/gt's, hyundai, leon, f3"))
        self.assertIsNone(scope('Temporada 2024/ELMS/web'))
        with self.app.app_context():
            rows = [('ELMS','Barcelona','Circuit','https://example.org/',(37,'A / B / C','Cool Racing','Oreca'))]
            photo = db.session.get(MultimediaFile, 1)
            result = save_result(photo, {'37':.99,'Cool':.99}, 2024,'ELMS', None, rows)
            self.assertEqual(result[:3], ('finding',0,1))
            self.assertIsNone(RaceFinding.query.one().driver)
            self.assertEqual(RaceFinding.query.one().team, 'Cool Racing')

    def test_scope(self):
        self.assertIsNone(scope('Temporada 2011/04-24 Horas'))
        self.assertIsNone(scope('Temporada 2022/Superbikes/SPP300'))
        self.assertEqual(scope('Temporada 2023/MotoGP/MotoE'), (2023,'MotoE'))
        self.assertEqual(scope('Temporada 2024/01-moto-e'), (2024,'MotoE'))
        self.assertEqual(scope('Temporada 2011/Test F1'), (2011, 'Fórmula 1'))
        self.assertEqual(scope('Temporada 2022/SBK'), (2022, 'WorldSBK'))
        self.assertEqual(scope('Temporada 2004/Moto GP/125cc'), (2004, '125 cc'))

    def test_pause_between_photos(self):
        def read(image):
            jobs.change(self.progress, 'pause')
            return {}
        jobs.tick(self.app, self.progress, lambda: read)
        info = jobs.snapshot(self.progress)
        self.assertEqual(info['runs'][0]['processed'], 1)
        self.assertEqual(info['runs'][0]['state'], 'paused')
        self.assertFalse(info['enabled'])
        jobs.tick(self.app, self.progress, lambda: self.fail('Pausa ignorada'))

    def test_rejection_survives_replay(self):
        with self.app.app_context():
            db.session.add(RiderPhoto(entry_id=1, sha256=self.hashes[1], status='rejected'))
            db.session.commit()
        jobs.change(self.progress, 'save', 1, 60)
        jobs.tick(self.app, self.progress, lambda: lambda image: {'16': .99, 'Ferrari': .95})
        self.assertEqual(jobs.snapshot(self.progress)['runs'][0]['proposals'], 0)
        with self.app.app_context():
            self.assertEqual(RiderPhoto.query.filter_by(status='rejected').count(), 1)

    def test_public_results_in_worker(self):
        from datetime import date
        from unittest.mock import patch
        from app.services.racing_results import lookup, Classification
        from app.services.racing_vision import online_candidate
        day = date(2024, 6, 22)
        source = 'https://www.formula1.com/en/results/2024/races/1238/spain/race-result'
        data = dict(start=day, end=day, category='Fórmula 1', event='GP de España',
                    circuit='Barcelona', source=source,
                    participants=[[44, 'Lewis Hamilton', 'Mercedes', 'Mercedes']])

        def read(image):
            return {'44': .99, 'Mercedes': .95}
        read.classifications = {}
        jobs.change(self.progress, 'save', 2, 60)
        with patch('app.services.racing_results.formula', return_value=[data]) as fetch:
            jobs.tick(self.app, self.progress, lambda: read)
            with self.app.app_context():
                rows = lookup(day, 'Fórmula 1', {})
                self.assertEqual(Classification.query.count(), 1)
                self.assertEqual(Rider.query.filter_by(name='Lewis Hamilton').count(), 1)
                self.assertEqual(RiderPhoto.query.filter_by(status='pending').count(), 2)
                self.assertIn(source, RiderPhoto.query.filter_by(status='pending').first().evidence)
                self.assertIsNone(online_candidate(rows * 2, 44, {'mercedes'}, 2024))
                self.assertIsNone(online_candidate(rows, 44, set(), 2024))
            fetch.assert_called_once_with(day)

    def test_web_failure_keeps_local_analysis(self):
        from unittest.mock import patch

        def read(image):
            return {'16': .99, 'Ferrari': .95}
        read.classifications = {}
        jobs.change(self.progress, 'save', 2, 60)
        with patch('app.services.racing_results.formula', side_effect=TimeoutError) as fetch:
            with self.assertLogs('app.services.racing_results'):
                jobs.tick(self.app, self.progress, lambda: read)
            fetch.assert_called_once()
        self.assertEqual(jobs.snapshot(self.progress)['runs'][0]['proposals'], 2)

    def test_date_conflicts_by_path(self):
        import os
        from datetime import datetime
        url = self.url.replace('analysis/', 'date-conflicts/')
        with self.app.app_context():
            files = MultimediaFile.query.order_by(MultimediaFile.id).all()
            for i, photo in enumerate(files):
                photo.path = os.path.normcase(photo.path)
                db.session.add(MultimediaMetadata(path=photo.path, sha256=photo.sha256,
                    status='processed', origin='embedded', size_bytes=1, mtime_ns=1,
                    profile_version=1, captured_at=datetime(2024 if i else 2023, 5, 1)))
            paths = [photo.path for photo in files]
            db.session.commit()
        with closing(jobs.connect(self.progress)) as conn, conn:
            conn.execute("INSERT INTO dot_progress(path,sha256,result) VALUES(?,?,'date_conflict')",
                         (paths[0], self.hashes[0]))
            conn.execute("INSERT INTO dot_progress(path,sha256,result) VALUES(?,?,'date_conflict')",
                         (paths[1], self.hashes[0]))
        html = self.client.get(url).get_data(as_text=True)
        self.assertIn('01/05/2023', html)
        self.assertIn('Temporada 2024', html)
        self.assertEqual(html.count('<img '), 1)
        self.assertIn('0.jpg', self.client.get(url+'?dot=1').get_data(as_text=True))
        self.assertEqual(self.client.get(url+'2/original').status_code, 404)

    def unknown_setup(self):
        self.unknown = self.url.replace('analysis/', 'unidentified/')
        with closing(jobs.connect(self.progress)) as conn, conn:
            conn.executemany("INSERT INTO dot_progress(path,sha256,result) VALUES(?,?,'unidentified')",
                             [(str(self.folder/f'{i}.jpg'), self.hashes[i]) for i in (1, 2)])
        html = self.client.get(self.unknown).get_data(as_text=True)
        self.assertIn('Sin identificar (2)', html)
        self.assertIn('Seleccionar 1.jpg', html)
        with self.client.session_transaction() as session:
            return dict(token=session['racing_token'], selected=self.hashes[1:3])

    def test_unknown_assign_and_filter(self):
        data = self.unknown_setup()
        data.update(action='assign', entry=1)
        self.assertEqual(self.client.post(self.unknown, data=dict(data, token='bad')).status_code,403)
        self.client.post(self.unknown, data=dict(data, selected=self.hashes[:2]))
        with self.app.app_context():
            self.assertEqual(RiderPhoto.query.count(),1)
        self.client.post(self.unknown, data=data)
        self.assertIn('Sin identificar (0)',self.client.get(self.unknown).get_data(as_text=True))
        with self.app.app_context():
            self.assertEqual(RiderPhoto.query.filter_by(status='confirmed').count(),3)
        self.assertEqual(self.client.get(self.unknown+self.hashes[1]+'/original').status_code,404)

    def test_reassign_confirmed_gallery(self):
        with self.app.app_context():
            db.session.add(RiderPhoto(entry_id=1,sha256=self.hashes[1],status='confirmed'))
            db.session.commit()
        base='/photos/competition/?tab=confirmed'
        url=base+'&rider=1&season=2024'
        for page in (base,url):
            html=self.client.get(page).get_data(as_text=True)
            self.assertEqual(html.count('data-reassign>'),2)
            self.assertIn('Volver a revisar',html)
            self.assertIn('Reasignar seleccionadas',html)
        with self.client.session_transaction() as session:
            token=session['racing_token']
        data=dict(token=token,action='reassign',entry='new',year=2024,name='Segundo',
                  category='Fórmula 1',event='GP',circuit='Test',number=21,selected='1:'+self.hashes[0])
        self.client.post(url,data=dict(data,entry=1))
        self.assertEqual(self.client.get(url).get_data(as_text=True).count('data-reassign>'),2)
        response=self.client.post(url,data=data,follow_redirects=True)
        self.assertEqual(response.get_data(as_text=True).count('data-reassign>'),1)
        with self.app.app_context():
            self.assertEqual(RiderPhoto.query.filter_by(entry_id=1,sha256=self.hashes[0]).one().status,'rejected')
            self.assertEqual(RiderPhoto.query.filter_by(entry_id=1,sha256=self.hashes[1]).one().status,'confirmed')
            replacement=RiderPhoto.query.filter_by(entry_id=2,sha256=self.hashes[0]).one()
            self.assertEqual(replacement.status,'confirmed')
            self.assertIn('Fotografías',replacement.evidence)

    def test_reassign_rejected(self):
        with self.app.app_context():
            for digest in self.hashes[1:3]:
                db.session.add(RiderPhoto(entry_id=1,sha256=digest,status='rejected'))
            db.session.commit()
        url='/photos/competition/?tab=rejected'
        html=self.client.get(url).get_data(as_text=True)
        self.assertEqual(html.count('data-reassign>'),2)
        self.assertIn('Volver a revisar',html)
        self.assertIn('Reasignar seleccionadas',html)
        self.assertNotIn('Confirmar seleccionadas',html)
        with self.client.session_transaction() as session:
            token=session['racing_token']
        data=dict(token=token,action='reassign',entry='new',year=2024,name='Segundo',
                  category='Fórmula 1',event='GP',circuit='Test',number=21)
        keys=['1:'+digest for digest in self.hashes[1:3]]
        self.assertEqual(self.client.post(url,data=dict(data,selected=keys,action='bulk')).status_code,400)
        self.client.post(url,data=dict(data,selected=keys+['1:'+self.hashes[0]]))
        with self.app.app_context():
            self.assertEqual(RiderPhoto.query.count(),3)
        self.client.post(url,data=dict(data,selected=keys))
        with self.app.app_context():
            self.assertEqual(RiderPhoto.query.filter_by(entry_id=1,status='rejected').count(),2)
            self.assertEqual(RiderPhoto.query.filter_by(entry_id=2,status='confirmed').count(),2)

    def test_mass_reassign(self):
        with self.app.app_context():
            for digest in self.hashes[1:3]:
                db.session.add(RiderPhoto(entry_id=1,sha256=digest,status='pending'))
            db.session.commit()
        url='/photos/competition/?tab=pending'
        self.client.get(url)
        with self.client.session_transaction() as session:
            token=session['racing_token']
        data=dict(token=token,action='reassign',entry='new',year=2024,name='Segundo',
                  category='Fórmula 1',event='GP',circuit='Test',number=21)
        keys=['1:'+digest for digest in self.hashes[1:3]]
        self.client.post(url,data=dict(data,selected=keys+['1:'+self.hashes[0]]))
        with self.app.app_context():
            self.assertEqual(RiderPhoto.query.filter_by(status='pending').count(),2)
        self.client.post(url,data=dict(data,selected=keys))
        with self.app.app_context():
            self.assertEqual(RiderPhoto.query.filter_by(entry_id=1,status='rejected').count(),2)
            self.assertEqual(RiderPhoto.query.filter_by(entry_id=2,status='confirmed').count(),2)

    def test_unknown_documents(self):
        from datetime import date, datetime
        from app.models.racing import Classification
        from app.services.racing_editions import publish
        data = self.unknown_setup()
        with self.app.app_context():
            race = Classification(start=date(2024,6,21),end=date(2024,6,23),category='Fórmula 1',
                event='Barcelona',circuit='Montmeló',source='https://example.org/result',
                participants=[[55,'Carlos Sainz','Ferrari','Ferrari']])
            db.session.add(race)
            db.session.flush()
            publish(race)
            for i,month in [(2,6),(3,7)]:
                photo = db.session.get(MultimediaFile,i)
                db.session.add(MultimediaMetadata(path=photo.path, sha256=photo.sha256, size_bytes=1,
                    mtime_ns=1, profile_version=1,status='processed',captured_at=datetime(2024,month,22)))
            db.session.commit()
        html=self.client.get(self.unknown).get_data(as_text=True)
        self.assertIn('Pilotos de la documentación',html)
        import json,re
        drivers=json.loads(re.search(r'const drivers=(.*), undated=',html)[1])
        self.assertEqual(len(drivers),1)
        self.assertEqual(drivers[0]['eligible'],[self.hashes[1]])
        data.update(action='assign',entry='new',selected=self.hashes[1])
        for key in ('year','name','number','team','manufacturer','event','category','circuit'):
            data[key]=drivers[0][key]
        self.client.post(self.unknown,data=data)
        with self.app.app_context():
            self.assertEqual(Rider.query.filter_by(name='Carlos Sainz').count(),1)
            self.assertEqual(RiderPhoto.query.filter_by(sha256=self.hashes[1]).one().status,'confirmed')

    def test_unknown_new_entry(self):
        data = self.unknown_setup()
        data.update(action='assign', entry='new', selected=self.hashes[1], year=2023, number=55,
                    name='Prueba nueva', event='GP', category='Fórmula 1', circuit='Test')
        self.client.post(self.unknown, data=data)
        with self.app.app_context():
            self.assertEqual(Rider.query.count(),1)
        self.client.post(self.unknown, data=dict(data,year=2024))
        with self.app.app_context():
            self.assertEqual(Rider.query.count(),2)
            self.assertEqual(RiderPhoto.query.filter_by(sha256=self.hashes[1]).one().status,'confirmed')
        self.client.post(self.unknown, data=dict(data,action='no_rider',selected=self.hashes[2]))
        self.assertIn('Sin identificar (0)',self.client.get(self.unknown).get_data(as_text=True))

    def test_unknown_batch_scope(self):
        from unittest.mock import patch
        data = self.unknown_setup()
        with patch('app.services.racing_vision.scope',return_value=None), patch.object(jobs,'scope',return_value=None):
            def view(**args):
                return self.client.get(self.unknown,query_string=args).get_data(as_text=True)
            self.assertIn('Sin identificar (2)',view(folder=str(self.folder.parent), category='_unknown'))
            self.assertIn('Sin identificar (0)',view(folder=str(self.folder.parent), depth='exact'))
            self.client.post(self.unknown,data=dict(data,action='retry'))
            jobs.tick(self.app,self.progress,lambda:lambda im: {})
            run=jobs.snapshot(self.progress)['runs'][0]
            self.assertEqual((run['unknown'],run['identified_pct']),(2,0))
            self.assertIn('Sin identificar (2)',view(run=run['id']))
            self.assertIn('Sin identificar (0)',view(run=run['id']+1))
            self.client.post(self.unknown,data=dict(data,action='assign',entry=1))
            self.assertIn('Sin identificar (0)',view(run=run['id']))
            self.assertEqual(jobs.snapshot(self.progress)['runs'][0]['unknown'],2)

    def test_unknown_retry_priority(self):
        data = self.unknown_setup()
        jobs.change(self.progress,'save',1,60)
        jobs.change(self.progress,'pause')
        self.client.post(self.unknown,data=dict(data,action='retry'))
        self.assertFalse(jobs.snapshot(self.progress)['enabled'])
        self.assertIn('2 fotos en cola', self.client.get(self.unknown).get_data(as_text=True))
        jobs.change(self.progress,'resume')
        jobs.tick(self.app,self.progress,lambda:lambda im: {'16':.98,'Ferrari':.91})
        with self.app.app_context():
            self.assertEqual(RiderPhoto.query.filter_by(sha256=self.hashes[1]).one().status,'pending')
        with closing(jobs.connect(self.progress)) as conn:
            self.assertEqual(jobs.schedule(conn)['covered'],3)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM dot_progress WHERE result='reanalysis'").fetchone()[0],1)
        jobs.change(self.progress,'now')
        jobs.tick(self.app,self.progress,lambda:lambda im: {})
        html=self.client.get(self.unknown).get_data(as_text=True)
        self.assertIn('Seleccionar 2.jpg',html)
        self.assertIn('0 fotos en cola',html)
        self.assertEqual(jobs.snapshot(self.progress)['total'],3)

    def test_missing_numbers(self):
        import json
        from app.services.racing_results import moto_rows
        good = dict(rider=dict(number=24,full_name='Piloto'),team=dict(name='Leopard Racing'),
                    constructor=dict(name='Honda'))
        raw = json.dumps(dict(classification=[dict(rider=dict(number=None),team=None), good]))
        self.assertEqual(moto_rows(raw), [[24, 'Piloto', 'Leopard Racing', 'Honda']])

    def test_direction_and_team_clues(self):
        from app.services.racing_vision import same_burst, burst_readings, save_result
        from app.services.racing_clues import Readings
        from types import SimpleNamespace
        from unittest.mock import patch
        a = SimpleNamespace(folder_path='a',filename='IMG_0100.JPG',sha256='a'*64)
        b = SimpleNamespace(folder_path='a',filename='IMG_0102.JPG',sha256='b'*64)
        when = '2024:06:22 12:45:00'
        self.assertTrue(same_burst(a,b,when,when))
        self.assertFalse(same_burst(a,b,when,'2024:06:22 12:45:09'))
        im = SimpleNamespace(info={'race_date':when})
        reader = SimpleNamespace(bursts={})
        source, target = Readings(), Readings()
        source.pairs = {'24':.94}
        results = [('Moto3','GP','Test','https://example.org/',[24,'Otro piloto','Leopard Racing','Honda'])]
        with patch('app.services.racing_vision.features',return_value=True), patch(
                'app.services.racing_vision.agreement',return_value=48):
            for pic, words in [(a,source),(b,target)]:
                words.colors={'azul'}
                words['LEOPARD']=.98
                burst_readings(reader,pic,im,results,words)
        self.assertNotIn('24',target.pairs)
        self.assertEqual(target.burst[2],24)
        self.assertEqual(len(reader.bursts),1)
        with self.app.app_context():
            pic = MultimediaFile.query.filter_by(sha256=self.hashes[1]).one()
            empty = Readings()
            empty.colors = {'azul'}
            empty.pairs = {'24':.98}
            self.assertEqual(save_result(pic,empty,2024,'Moto3',results=results)[1],0)
            self.assertEqual(save_result(pic,target,2024,'Moto3',results=results)[1],0)
            self.assertFalse(RiderPhoto.query.filter_by(sha256=pic.sha256).first())

    def test_visual_needs_local_number(self):
        from app.services.racing_vision import save_result
        from app.services.racing_dorsal import suggestions
        from app.services.racing_clues import Readings
        with self.app.app_context():
            pic = MultimediaFile.query.filter_by(sha256=self.hashes[1]).one()
            ref = (1,(97,'ref.jpg',self.hashes[0],'misma carpeta'))
            for numbers in ([], [43,46], [16,43], [16]):
                words = Readings()
                for n in numbers:
                    words[str(n)] = .99
                    words.votes[n] += 1
                expected = int(numbers==[16])
                self.assertEqual(len(suggestions(pic,words,[],2024,'MotoGP',ref)),expected)
                self.assertEqual(save_result(pic,words,2024,'MotoGP',ref)[1],expected)
                db.session.rollback()
