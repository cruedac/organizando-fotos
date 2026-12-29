import tempfile
import unittest
from pathlib import Path

from sqlalchemy import create_engine, inspect, text

from migrations.add_multimedia_active_generations import upgrade


class MultimediaGenerationMigrationTestCase(unittest.TestCase):
    def test_upgrade_versions_folders_and_preserves_manifest_references(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            engine = create_engine(
                'sqlite:///' + str(Path(temp_dir) / 'legacy-schema.db').replace('\\', '/')
            )
            try:
                with engine.begin() as connection:
                    connection.exec_driver_sql(
                        'CREATE TABLE multimedia_root ('
                        'id INTEGER PRIMARY KEY, '
                        'root_path VARCHAR(1024) NOT NULL UNIQUE, '
                        'discovery_generation INTEGER NOT NULL DEFAULT 0)'
                    )
                    connection.exec_driver_sql(
                        'CREATE TABLE multimedia_folder ('
                        'id INTEGER PRIMARY KEY, '
                        'root_id INTEGER NOT NULL, '
                        'parent_id INTEGER, '
                        'path VARCHAR(1024) NOT NULL, '
                        'relative_path VARCHAR(1024) NOT NULL, '
                        'name VARCHAR(255) NOT NULL, '
                        'direct_file_count INTEGER NOT NULL, '
                        'direct_media_file_count INTEGER NOT NULL, '
                        'direct_subfolder_count INTEGER NOT NULL, '
                        'discovery_status VARCHAR(24) NOT NULL, '
                        'discovery_generation INTEGER NOT NULL, '
                        'last_discovered_at DATETIME, '
                        'error_count INTEGER NOT NULL, '
                        'last_error TEXT, '
                        'updated_at DATETIME NOT NULL, '
                        'CONSTRAINT uq_multimedia_folder_root_path '
                        'UNIQUE (root_id, path), '
                        'FOREIGN KEY(root_id) REFERENCES multimedia_root(id) '
                        'ON DELETE CASCADE, '
                        'FOREIGN KEY(parent_id) REFERENCES multimedia_folder(id) '
                        'ON DELETE CASCADE)'
                    )
                    connection.exec_driver_sql(
                        'CREATE TABLE multimedia_discovered_file ('
                        'id INTEGER PRIMARY KEY, '
                        'folder_id INTEGER NOT NULL, '
                        'FOREIGN KEY(folder_id) REFERENCES multimedia_folder(id) '
                        'ON DELETE CASCADE)'
                    )
                    connection.execute(text(
                        'INSERT INTO multimedia_root '
                        '(id, root_path, discovery_generation) '
                        "VALUES (1, 'C:/media', 1)"
                    ))
                    connection.execute(text(
                        'INSERT INTO multimedia_folder VALUES '
                        "(1, 1, NULL, 'C:/media', '', 'media', 1, 1, 0, "
                        "'completed', 1, NULL, 0, NULL, '2026-01-01')"
                    ))
                    connection.execute(text(
                        'INSERT INTO multimedia_folder VALUES '
                        "(2, 1, 1, 'C:/media/child', 'child', 'child', "
                        "1, 1, 0, 'completed', 1, NULL, 0, NULL, '2026-01-01')"
                    ))
                    connection.execute(text(
                        'INSERT INTO multimedia_discovered_file (id, folder_id) '
                        'VALUES (1, 2)'
                    ))

                upgrade(engine)

                inspector = inspect(engine)
                root_columns = {
                    column['name']
                    for column in inspector.get_columns('multimedia_root')
                }
                self.assertIn('active_generation', root_columns)
                self.assertIn('candidate_generation', root_columns)
                self.assertIn(
                    ('root_id', 'discovery_generation', 'path'),
                    {
                        tuple(constraint['column_names'])
                        for constraint in inspector.get_unique_constraints(
                            'multimedia_folder'
                        )
                    },
                )
                with engine.begin() as connection:
                    connection.execute(text(
                        'INSERT INTO multimedia_folder '
                        '(id, root_id, parent_id, path, relative_path, name, '
                        'direct_file_count, direct_media_file_count, '
                        'direct_subfolder_count, discovery_status, '
                        'discovery_generation, error_count, updated_at) '
                        "VALUES (3, 1, NULL, 'C:/media', '', 'media', "
                        "1, 1, 0, 'pending', 2, 0, '2026-02-01')"
                    ))
                    self.assertEqual(
                        connection.execute(text(
                            'SELECT folder_id FROM multimedia_discovered_file'
                        )).scalar_one(),
                        2,
                    )
                    self.assertEqual(
                        connection.exec_driver_sql(
                            'PRAGMA foreign_key_check'
                        ).fetchall(),
                        [],
                    )
            finally:
                engine.dispose()
