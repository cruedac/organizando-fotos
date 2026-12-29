import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from flask import Flask
from app import db
from app.routes.maintenance import bp


class BackupTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.source = Path(folder.name) / 'source.db'
        self.target = self.source.with_suffix('.bk')
        app = Flask('app')
        app.config.update(TESTING=True, SECRET_KEY='test',
                          SQLALCHEMY_DATABASE_URI='sqlite:///' + self.source.as_posix())
        db.init_app(app)
        app.register_blueprint(bp)
        self.client = app.test_client()
        self.conn = sqlite3.connect(self.source)
        self.addCleanup(self.conn.close)
        self.conn.execute('PRAGMA journal_mode=WAL')
        self.conn.execute('CREATE TABLE photos (data BLOB)')
        self.conn.execute('INSERT INTO photos VALUES (zeroblob(6000000))')
        self.conn.commit()

    def backup(self, path):
        response = self.client.post('/maintenance/backup', data={'target_path': str(path)},
                                    headers={'Accept': 'application/x-ndjson'})
        return [json.loads(line) for line in response.data.splitlines()]

    def test_progress_and_wal(self):
        events = self.backup(self.target)
        self.assertTrue(any(0 < e.get('percent', 0) < 99 for e in events))
        self.assertTrue(events[-1]['done'])
        self.assertEqual(events[-1]['percent'], 100)
        with closing(sqlite3.connect(self.target)) as saved:
            self.assertEqual(saved.execute('PRAGMA integrity_check').fetchone(), ('ok',))
            self.assertEqual(saved.execute('SELECT length(data) FROM photos').fetchone(), (6000000,))

    def test_protect_source_and_previous_copy(self):
        self.assertIn('error', self.backup(self.source)[-1])
        self.target.write_bytes(b'previous')
        with patch('app.services.manual_backup.os.replace', side_effect=PermissionError()):
            self.assertIn('error', self.backup(self.target)[-1])
        self.assertEqual(self.target.read_bytes(), b'previous')

    def test_no_script(self):
        response = self.client.post('/maintenance/backup', data={'target_path': str(self.target)})
        self.assertEqual(response.status_code, 302)
        self.assertTrue(self.target.exists())
