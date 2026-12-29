import tempfile
import unittest
from datetime import datetime, timedelta
from logging.handlers import RotatingFileHandler
from pathlib import Path

from sqlalchemy import text

from app import create_app, db
from app.models.multimedia import (
    MultimediaDuplicateReview,
    MultimediaFile,
    MultimediaIndexJob,
    MultimediaOperationLock,
    MultimediaVisualJob,
)
from config import Config


class MaintenanceTablesTestCase(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.temp_path = Path(self.temp_dir.name)

        class TestConfig(Config):
            pass

        TestConfig.SQLALCHEMY_DATABASE_URI = 'sqlite:///' + str(
            self.temp_path / 'maintenance.db'
        ).replace('\\', '/')
        TestConfig.TESTING = True
        self.app = create_app(TestConfig)
        self.client = self.app.test_client()
        with self.app.app_context():
            with db.engine.begin() as connection:
                connection.execute(text(
                    'CREATE TABLE maintenance_custom ('
                    'id INTEGER PRIMARY KEY AUTOINCREMENT, '
                    'name TEXT NOT NULL, '
                    'quantity INTEGER, '
                    'active BOOLEAN NOT NULL DEFAULT 0)'
                ))
                connection.execute(text(
                    "INSERT INTO maintenance_custom (name, quantity, active) "
                    "VALUES ('Inicial', 2, 1)"
                ))
                connection.execute(text(
                    'CREATE TABLE maintenance_read_only (name TEXT)'
                ))

    def tearDown(self):
        with self.app.app_context():
            db.session.remove()
            db.drop_all()
            db.engine.dispose()
        for handler in self.app.logger.handlers[:]:
            if isinstance(handler, RotatingFileHandler):
                self.app.logger.removeHandler(handler)
                handler.close()
        self.temp_dir.cleanup()

    def test_all_database_tables_get_an_operate_action(self):
        response = self.client.get('/maintenance/')
        self.assertEqual(response.status_code, 200)
        page = response.get_data(as_text=True)
        self.assertIn('maintenance_custom', page)
        self.assertIn('/maintenance/table/maintenance_custom/operate', page)
        self.assertIn('Operar', page)

        protected = self.client.get('/maintenance/table/multimedia_file/operate')
        self.assertEqual(protected.status_code, 200)
        self.assertIn('protegida'.encode(), protected.data)
        self.assertNotIn('Añadir registro'.encode(), protected.data)

    def test_unregistered_table_records_can_be_created_updated_and_deleted(self):
        listing = self.client.get('/maintenance/table/maintenance_custom/operate')
        self.assertEqual(listing.status_code, 200)
        self.assertIn(b'Inicial', listing.data)
        self.assertIn(b'A\xc3\xb1adir registro', listing.data)

        created = self.client.post(
            '/maintenance/table/maintenance_custom/records/new',
            data={'name': 'Nuevo', 'quantity': '7', 'active': 'true'},
            follow_redirects=True,
        )
        self.assertEqual(created.status_code, 200)
        with self.app.app_context():
            row = db.session.execute(
                text("SELECT id, quantity, active FROM maintenance_custom WHERE name='Nuevo'")
            ).first()
            self.assertEqual((row.quantity, row.active), (7, 1))
            record_id = row.id

        updated = self.client.post(
            '/maintenance/table/maintenance_custom/records/{}/edit'.format(record_id),
            data={'name': 'Actualizado', 'quantity': '9', 'active': 'false'},
            follow_redirects=True,
        )
        self.assertEqual(updated.status_code, 200)
        with self.app.app_context():
            row = db.session.execute(
                text('SELECT name, quantity, active FROM maintenance_custom WHERE id=:id'),
                {'id': record_id},
            ).first()
            self.assertEqual((row.name, row.quantity, row.active), ('Actualizado', 9, 0))

        deleted = self.client.post(
            '/maintenance/table/maintenance_custom/records/{}/delete'.format(record_id),
            follow_redirects=True,
        )
        self.assertEqual(deleted.status_code, 200)
        with self.app.app_context():
            count = db.session.execute(
                text('SELECT COUNT(*) FROM maintenance_custom WHERE id=:id'),
                {'id': record_id},
            ).scalar()
            self.assertEqual(count, 0)

    def test_tables_without_simple_primary_key_are_operable_read_only(self):
        response = self.client.get('/maintenance/table/maintenance_read_only/operate')
        self.assertEqual(response.status_code, 200)
        self.assertIn('no tiene una clave primaria simple'.encode(), response.data)
        self.assertNotIn(b'A\xc3\xb1adir registro', response.data)

    def test_inventory_tables_show_reset_action_and_reset_only_inventory_data(self):
        source_file = self.temp_path / 'original.jpg'
        source_file.write_bytes(b'original media')
        with self.app.app_context():
            inventory_file = MultimediaFile(
                path=str(source_file),
                folder_path=str(self.temp_path),
                filename=source_file.name,
                extension='.jpg',
                media_type='image',
                size_bytes=source_file.stat().st_size,
                mtime_ns=source_file.stat().st_mtime_ns,
                sha256='a' * 64,
            )
            db.session.add(inventory_file)
            db.session.flush()
            db.session.add(MultimediaDuplicateReview(
                file_id=inventory_file.id,
                sha256='a' * 64,
                decision='keep',
            ))
            db.session.add(MultimediaIndexJob(
                root_path=str(self.temp_path),
                scan_token='inventory-token',
                status='completed',
            ))
            db.session.add(MultimediaVisualJob(
                root_path=str(self.temp_path),
                scan_token='visual-token',
                status='completed',
                algorithm_version=1,
            ))
            db.session.commit()

        listing = self.client.get('/maintenance/table/multimedia_file/operate')
        self.assertEqual(listing.status_code, 200)
        self.assertIn(b'Reiniciar datos del inventario', listing.data)
        self.assertIn(b'REINICIAR INVENTARIO', listing.data)

        blocked = self.client.post(
            '/maintenance/multimedia-inventory/reset',
            data={'confirmation': 'REINICIAR INVENTARIO'},
            follow_redirects=True,
        )
        self.assertIn(b'contiene decisiones de revisi', blocked.data)
        with self.app.app_context():
            self.assertEqual(MultimediaFile.query.count(), 1)
            self.assertEqual(MultimediaDuplicateReview.query.count(), 1)
            # The positive case below models a disposable inventory with no decisions.
            db.session.delete(MultimediaDuplicateReview.query.one())
            db.session.commit()

        response = self.client.post(
            '/maintenance/multimedia-inventory/reset',
            data={'confirmation': 'REINICIAR INVENTARIO'},
            follow_redirects=True,
        )
        self.assertEqual(response.status_code, 200)
        self.assertIn(b'Inventario multimedia reiniciado', response.data)
        with self.app.app_context():
            self.assertEqual(MultimediaFile.query.count(), 0)
            self.assertEqual(MultimediaDuplicateReview.query.count(), 0)
            self.assertEqual(MultimediaIndexJob.query.count(), 0)
            self.assertEqual(MultimediaVisualJob.query.count(), 0)
            self.assertEqual(MultimediaOperationLock.query.count(), 0)
        self.assertTrue(source_file.exists())
        self.assertEqual(source_file.read_bytes(), b'original media')

    def test_inventory_reset_requires_explicit_confirmation(self):
        with self.app.app_context():
            db.session.add(MultimediaIndexJob(
                root_path=str(self.temp_path),
                scan_token='inventory-token',
                status='completed',
            ))
            db.session.commit()

        response = self.client.post(
            '/maintenance/multimedia-inventory/reset',
            data={'confirmation': 'yes'},
            follow_redirects=True,
        )

        self.assertEqual(response.status_code, 200)
        self.assertIn(b'Escribe REINICIAR INVENTARIO', response.data)
        with self.app.app_context():
            self.assertEqual(MultimediaIndexJob.query.count(), 1)

    def test_inventory_reset_is_blocked_by_an_active_operation(self):
        with self.app.app_context():
            db.session.add(MultimediaOperationLock(
                root_path=str(self.temp_path),
                job_type='inventory',
                job_id=1,
                scan_token='active-token',
            ))
            db.session.commit()

        response = self.client.post(
            '/maintenance/multimedia-inventory/reset',
            data={'confirmation': 'REINICIAR INVENTARIO'},
            follow_redirects=True,
        )

        self.assertEqual(response.status_code, 200)
        self.assertIn(b'mientras haya trabajos activos', response.data)
        with self.app.app_context():
            self.assertEqual(MultimediaOperationLock.query.count(), 1)

    def test_inventory_reset_is_blocked_by_an_active_job_without_a_lock_row(self):
        with self.app.app_context():
            db.session.add(MultimediaIndexJob(
                root_path=str(self.temp_path),
                scan_token='active-job-token',
                status='running',
                lease_expires_at=datetime.utcnow() + timedelta(minutes=5),
            ))
            db.session.commit()

        response = self.client.post(
            '/maintenance/multimedia-inventory/reset',
            data={'confirmation': 'REINICIAR INVENTARIO'},
            follow_redirects=True,
        )

        self.assertEqual(response.status_code, 200)
        self.assertIn(b'mientras haya trabajos activos', response.data)
        with self.app.app_context():
            self.assertEqual(MultimediaIndexJob.query.count(), 1)

    def test_table_and_record_identifiers_are_validated(self):
        self.assertEqual(
            self.client.get('/maintenance/table/nonexistent/operate').status_code,
            404,
        )
        self.assertEqual(
            self.client.get('/maintenance/table/maintenance_custom/records/999/edit').status_code,
            404,
        )
