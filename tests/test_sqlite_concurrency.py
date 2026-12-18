import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from sqlalchemy import create_engine
from sqlalchemy.exc import OperationalError

from app.services.multimedia_folder_worker import _create_worker_app
from app.sqlite_runtime import _can_use_wal, init_sqlite, prepare_journal, sqlite_contention


class SQLiteConcurrencyTests(unittest.TestCase):
    def test_wal_allows_worker_commit_while_flask_holds_snapshot(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        path = Path(temporary.name) / 'inventory.sqlite'
        uri = 'sqlite:///' + path.as_posix()
        engine = create_engine(uri)
        self.addCleanup(engine.dispose)
        init_sqlite(engine)
        # The fixture directory is local. Exercise the policy without
        # depending on the drive assigned to temporary files by the host.
        with patch('app.sqlite_runtime._can_use_wal', return_value=True):
            prepare_journal(engine)
        with engine.begin() as writer:
            writer.exec_driver_sql('CREATE TABLE result (value INTEGER NOT NULL)')
            writer.exec_driver_sql('INSERT INTO result VALUES (1)')
        with engine.connect() as reader:
            reader.exec_driver_sql('BEGIN')
            self.assertEqual(reader.exec_driver_sql('SELECT value FROM result').scalar_one(), 1)
            subprocess.run([sys.executable, '-B', '-c', '''
import sys
from app import db
from app.services.multimedia_folder_worker import _create_worker_app
with _create_worker_app(sys.argv[1], existing_only=True).app_context():
    with db.engine.begin() as conn:
        for key, expected in (('journal_mode', 'wal'), ('busy_timeout', 30000),
                              ('synchronous', 2), ('foreign_keys', 1)):
            assert conn.exec_driver_sql('PRAGMA ' + key).scalar_one() == expected
        conn.exec_driver_sql('UPDATE result SET value=2')
''', uri], check=True, timeout=45, env={**os.environ, 'PYTHONDONTWRITEBYTECODE': '1'})
            self.assertEqual(reader.exec_driver_sql('SELECT value FROM result').scalar_one(), 1)
        with engine.connect() as reader:
            self.assertEqual(reader.exec_driver_sql('SELECT value FROM result').scalar_one(), 2)
        engine.dispose()

    def test_sync_location_preserves_delete_and_failed_commit_rolls_back(self):
        with tempfile.TemporaryDirectory() as directory:
            sync = Path(directory) / 'OneDrive'
            sync.mkdir()
            path = sync / 'inventory.sqlite'
            self.assertFalse(_can_use_wal(path.resolve()))
            engine = create_engine('sqlite:///' + path.as_posix())
            try:
                init_sqlite(engine)
                prepare_journal(engine)
                with engine.begin() as connection:
                    self.assertEqual(connection.exec_driver_sql('PRAGMA journal_mode').scalar_one(), 'delete')
                    connection.exec_driver_sql('CREATE TABLE attempts (status TEXT NOT NULL)')
                    connection.exec_driver_sql("INSERT INTO attempts VALUES ('interrupted')")
                with engine.connect() as reader, engine.connect() as writer:
                    reader.exec_driver_sql('BEGIN')
                    reader.exec_driver_sql('SELECT * FROM attempts').all()
                    writer.exec_driver_sql('PRAGMA busy_timeout=1')
                    writer.exec_driver_sql('BEGIN IMMEDIATE')
                    writer.exec_driver_sql("UPDATE attempts SET status='pending'")
                    with self.assertRaises(OperationalError) as failure:
                        writer.commit()
                    self.assertTrue(sqlite_contention(failure.exception))
                with engine.connect() as reader:
                    self.assertEqual(reader.exec_driver_sql('SELECT status FROM attempts').scalar_one(),
                                     'interrupted')
            finally:
                engine.dispose()

    def test_worker_rejects_missing_or_empty_database(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'inventory.sqlite'
            uri = 'sqlite:///' + path.as_posix()
            with self.assertRaises(RuntimeError):
                _create_worker_app(uri, existing_only=True)
            self.assertFalse(path.exists())
            path.touch()
            with self.assertRaises(RuntimeError):
                _create_worker_app(uri, existing_only=True)
            self.assertEqual(path.stat().st_size, 0)
