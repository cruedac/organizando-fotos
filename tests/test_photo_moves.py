import hashlib
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch
from werkzeug.datastructures import MultiDict

from app.services import photo_moves as moves


class PhotoMovesTest(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root=Path(tmp.name).resolve()
        self.source=self.root/'Temporada 2011'
        self.source.mkdir()
        self.dest=self.source/'GP2'
        self.main=self.root/'test.db'
        self.dot=self.root/'test.sqlite'
        self.config={'MULTIMEDIA_ALLOWED_ROOTS':[str(self.root)]}
        moves.jobs.initialize(self.dot)
        self.form=MultiDict(dict(action='move',source='1',target='1',child='GP2'))
        with closing(sqlite3.connect(self.main)) as c, c:
            moves.install(c)
            c.executescript("""
              CREATE TABLE multimedia_root(id INTEGER PRIMARY KEY,root_path,active_generation,candidate_generation);
              CREATE TABLE multimedia_operation_lock(root_path);
              CREATE TABLE multimedia_file(id INTEGER PRIMARY KEY,path UNIQUE,folder_path,sha256,size_bytes,mtime_ns,status,media_type);
              CREATE TABLE multimedia_metadata(path,sidecar_path,iso);
              CREATE TABLE multimedia_folder(id INTEGER PRIMARY KEY,root_id,parent_id,path,relative_path,name,
                direct_file_count,direct_media_file_count,direct_subfolder_count,discovery_status,
                discovery_generation,error_count,updated_at);
              CREATE TABLE multimedia_discovered_file(id INTEGER PRIMARY KEY,root_id,discovery_generation,folder_id,
                path UNIQUE,relative_path,updated_at);
            """)
            c.execute("INSERT INTO multimedia_root VALUES(1,?,1,NULL)",(str(self.root),))
            c.execute("INSERT INTO multimedia_folder VALUES(1,1,NULL,?,'','',2,2,0,'completed',1,0,NULL)",(str(self.source),))
            for i in [1,2]:
                path=self.source/f'{i}.jpg'
                path.write_bytes(bytes([i]))
                h=hashlib.sha256(path.read_bytes()).hexdigest()
                self.form.add('selected',f'{i}:{h}')
                c.execute("INSERT INTO multimedia_file VALUES(?,?,?,?,1,?,'indexed','image')",
                          (i,str(path),str(self.source),h,path.stat().st_mtime_ns))
                c.execute("INSERT INTO multimedia_metadata VALUES(?,NULL,400)",(str(path),))
                c.execute("INSERT INTO multimedia_discovered_file VALUES(?,1,1,1,?,'',NULL)",(i,str(path)))
                with closing(moves.jobs.connect(self.dot)) as d,d:
                    d.execute("INSERT INTO dot_progress(path,sha256,result) VALUES(?,?,'unidentified')",(str(path),h))

    def apply(self,action=None):
        return moves.transfer(self.config,self.main,self.dot,
            MultiDict(dict(action=action,id='1')) if action else self.form)

    def test_roundtrip(self):
        self.apply()
        self.assertTrue((self.dest/'1.jpg').exists())
        with closing(sqlite3.connect(self.main)) as c:
            self.assertEqual(c.execute('SELECT path,iso FROM multimedia_metadata LIMIT 1').fetchone(),
                             (str(self.dest/'1.jpg').lower(),400))
            self.assertEqual(c.execute('SELECT direct_file_count FROM multimedia_folder ORDER BY id').fetchall(),[(0,),(2,)])
        with closing(moves.jobs.connect(self.dot)) as d:
            self.assertEqual(d.execute('SELECT path FROM dot_progress ORDER BY path LIMIT 1').fetchone()[0],
                             str(self.dest/'1.jpg').lower())
        self.apply('undo')
        self.assertEqual((self.source/'1.jpg').read_bytes(),bytes([1]))

    def test_recover(self):
        real=moves.rename
        def fail(config,item,old,new):
            if item['id']==2:
                raise OSError('interrumpido')
            real(config,item,old,new)
        with patch.object(moves,'rename',side_effect=fail):
            self.assertRaises(OSError,self.apply)
        self.assertTrue((self.dest/'1.jpg').exists())
        self.apply('recover')
        self.assertTrue((self.source/'1.jpg').exists())
        self.assertTrue((self.source/'2.jpg').exists())

    def test_collision_and_change(self):
        self.apply()
        (self.source/'1.jpg').write_bytes(b'other')
        self.assertRaises(ValueError,self.apply,'undo')
        (self.dest/'2.jpg').write_bytes(b'changed')
        self.assertTrue((self.dest/'1.jpg').exists())
        self.assertEqual((self.source/'1.jpg').read_bytes(),b'other')

    def test_same_size_change(self):
        import os
        self.apply()
        photo=self.dest/'1.jpg'
        stamp=photo.stat().st_mtime_ns
        photo.write_bytes(b'X')
        os.utime(photo,ns=(stamp,stamp))
        self.assertRaises(ValueError,self.apply,'undo')
        self.assertEqual(photo.read_bytes(),b'X')

    def test_busy_and_auxiliary(self):
        with moves.jobs.exclusive(self.dot):
            self.assertRaises(ValueError,self.apply)
        (self.source/'1.xmp').write_text('test')
        self.assertRaises(ValueError,self.apply)
        self.assertFalse(self.dest.exists())

    def test_create_only(self):
        self.form.poplist('selected')
        self.form['action']='create'
        self.apply()
        self.assertTrue(self.dest.is_dir())
        self.assertTrue((self.source/'1.jpg').exists())

    def test_queue(self):
        self.form['retry']='1'
        self.apply()
        with closing(moves.jobs.connect(self.dot)) as d:
            self.assertEqual(d.execute('SELECT COUNT(*) FROM racing_folder_files').fetchone()[0],2)

    def test_traversal(self):
        self.form['child']='../other'
        self.assertRaises(ValueError,self.apply)
