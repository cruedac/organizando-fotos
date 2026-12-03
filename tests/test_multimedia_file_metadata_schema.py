import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from sqlalchemy import create_engine

from app.models.multimedia import MultimediaDuplicateReview, MultimediaFile
from migrations.drop_multimedia_file_metadata_columns import REMOVED_COLUMNS, upgrade


class MultimediaFileMetadataSchemaTest(unittest.TestCase):
    def test_clean_schema_and_transactional_adaptation(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'inventory.db'
            engine = create_engine('sqlite:///' + path.as_posix())
            try:
                MultimediaFile.__table__.create(engine)
                MultimediaDuplicateReview.__table__.create(engine)
            finally:
                engine.dispose()

            with closing(sqlite3.connect(path)) as connection:
                def columns():
                    return {row[1] for row in connection.execute('PRAGMA table_info(multimedia_file)')}

                def related_schema():
                    return connection.execute(
                        'SELECT name, sql FROM sqlite_master '
                        "WHERE tbl_name IN ('multimedia_file', 'multimedia_duplicate_review') "
                        "AND name != 'multimedia_file' ORDER BY name"
                    ).fetchall()

                clean_columns = columns()
                self.assertTrue(clean_columns.isdisjoint(REMOVED_COLUMNS))
                schema = related_schema()
                for name in REMOVED_COLUMNS:
                    connection.execute(f'ALTER TABLE multimedia_file ADD COLUMN "{name}"')

                with connection:
                    connection.execute(
                        'INSERT INTO multimedia_file '
                        '(path, folder_path, filename, extension, media_type, indexed_at, last_seen_at, status) '
                        "VALUES ('a.jpg', '.', 'a.jpg', '.jpg', 'image', CURRENT_TIMESTAMP, "
                        "CURRENT_TIMESTAMP, 'indexed')"
                    )
                with self.assertRaisesRegex(RuntimeError, 'vacíos'):
                    upgrade(path)
                with connection:
                    connection.execute('DELETE FROM multimedia_file')
                    connection.execute('CREATE INDEX legacy_camera ON multimedia_file(camera_model)')
                with self.assertRaises(sqlite3.OperationalError):
                    upgrade(path)
                self.assertTrue(set(REMOVED_COLUMNS) <= columns())
                connection.execute('DROP INDEX legacy_camera')

                self.assertEqual(upgrade(path), REMOVED_COLUMNS)
                self.assertEqual(upgrade(path), ())
                self.assertEqual(clean_columns, columns())
                self.assertEqual(schema, related_schema())
                connection.execute('PRAGMA foreign_keys = ON')
                self.assertEqual(connection.execute('PRAGMA foreign_key_check').fetchall(), [])
                with self.assertRaises(sqlite3.IntegrityError):
                    connection.execute(
                        'INSERT INTO multimedia_duplicate_review '
                        "(file_id, sha256, decision, updated_at) VALUES (1, 'hash', 'keep', CURRENT_TIMESTAMP)"
                    )
