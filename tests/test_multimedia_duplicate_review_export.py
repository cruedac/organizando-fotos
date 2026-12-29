import hashlib
import json
import tempfile
import unittest
from datetime import datetime
from pathlib import Path

from flask import Flask
from sqlalchemy import text

from app import db
from app.models.multimedia import MultimediaDuplicateReview, MultimediaFile
from app.routes.photos import bp


class MultimediaDuplicateReviewExportTestCase(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.temp_path = Path(self.temp_dir.name)
        self.app = Flask(__name__)
        self.app.config.update(
            SQLALCHEMY_DATABASE_URI='sqlite:///' + str(
                self.temp_path / 'duplicate-review-export.db'
            ).replace('\\', '/'),
            SQLALCHEMY_TRACK_MODIFICATIONS=False,
            TESTING=True,
        )
        db.init_app(self.app)
        self.app.register_blueprint(bp)
        with self.app.app_context():
            db.create_all()
        self.client = self.app.test_client()

    def tearDown(self):
        with self.app.app_context():
            db.session.remove()
            db.drop_all()
            db.engine.dispose()
        self.temp_dir.cleanup()

    def _add_file(self, file_id, path, digest):
        with self.app.app_context():
            db.session.add(MultimediaFile(
                id=file_id,
                path=path,
                folder_path=str(Path(path).parent),
                filename=Path(path).name,
                extension='.jpg',
                media_type='image',
                size_bytes=123,
                mtime_ns=456,
                sha256=digest,
                status='indexed',
            ))
            db.session.commit()

    def test_export_contains_decisions_relations_and_verifiable_checksum(self):
        digest = hashlib.sha256(b'duplicate').hexdigest()
        self._add_file(11, str(self.temp_path / 'keep.jpg'), digest)
        self._add_file(12, str(self.temp_path / 'candidate.jpg'), digest)
        self._add_file(13, str(self.temp_path / 'custom.jpg'), digest)
        with self.app.app_context():
            db.session.add_all([
                MultimediaDuplicateReview(
                    file_id=11,
                    sha256=digest,
                    decision='keep',
                    updated_at=datetime(2026, 1, 2, 3, 4, 5),
                ),
                MultimediaDuplicateReview(
                    file_id=12,
                    sha256=digest,
                    decision='candidate',
                    updated_at=datetime(2026, 1, 2, 3, 5, 6),
                ),
                MultimediaDuplicateReview(
                    file_id=13,
                    sha256=digest,
                    decision='custom_state',
                    updated_at=datetime(2026, 1, 2, 3, 6, 7),
                ),
            ])
            db.session.commit()

        response = self.client.get(
            '/photos/api/inventory/duplicate-review/export'
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.mimetype, 'application/json')
        self.assertIn('.json', response.headers['Content-Disposition'])
        document = json.loads(response.data)
        self.assertEqual(document['format_version'], 1)
        self.assertEqual(document['database_decision_count'], 3)
        self.assertEqual(document['exported_decision_count'], 3)
        self.assertFalse(document['integrity']['valid'])
        self.assertEqual(
            {item['decision_id']: item['decision'] for item in document['decisions']},
            {11: 'keep', 12: 'candidate', 13: 'custom_state'},
        )
        exported = {item['file_id']: item for item in document['decisions']}
        self.assertEqual(
            exported[11]['related_files'][0]['path'],
            str(self.temp_path / 'keep.jpg'),
        )
        self.assertEqual(exported[12]['reviewed_sha256'], digest)
        self.assertEqual(exported[13]['decision'], 'custom_state')
        self.assertIn(
            'invalid_decision',
            {error['code'] for error in document['integrity']['errors']},
        )

        expected_digest = document['integrity']['payload_sha256']
        document['integrity']['payload_sha256'] = None
        canonical = json.dumps(
            document,
            ensure_ascii=False,
            sort_keys=True,
            separators=(',', ':'),
        ).encode('utf-8')
        self.assertEqual(hashlib.sha256(canonical).hexdigest(), expected_digest)
        with self.app.app_context():
            self.assertEqual(MultimediaDuplicateReview.query.count(), 3)
            persisted_decisions = {
                row.file_id: row.decision
                for row in MultimediaDuplicateReview.query.all()
            }
            self.assertEqual(
                persisted_decisions,
                {11: 'keep', 12: 'candidate', 13: 'custom_state'},
            )

    def test_export_reports_invalid_dates_and_stale_reviewed_digest(self):
        reviewed_digest = hashlib.sha256(b'reviewed').hexdigest()
        current_digest = hashlib.sha256(b'current').hexdigest()
        self._add_file(
            21,
            str(self.temp_path / 'changed.jpg'),
            current_digest,
        )
        with self.app.app_context():
            db.session.add(MultimediaDuplicateReview(
                file_id=21,
                sha256=reviewed_digest,
                decision='keep',
                updated_at=datetime(2026, 1, 2, 3, 4, 5),
            ))
            db.session.commit()
            db.session.execute(text(
                'UPDATE multimedia_duplicate_review '
                'SET updated_at = :value WHERE file_id = :file_id'
            ), {'value': 'not-a-date', 'file_id': 21})
            db.session.execute(text(
                'UPDATE multimedia_file '
                'SET indexed_at = :value WHERE id = :file_id'
            ), {'value': 'not-a-date', 'file_id': 21})
            db.session.commit()

        response = self.client.get(
            '/photos/api/inventory/duplicate-review/export'
        )
        document = json.loads(response.data)
        error_codes = {
            error['code'] for error in document['integrity']['errors']
        }
        self.assertEqual(response.status_code, 200)
        self.assertFalse(document['integrity']['valid'])
        self.assertEqual(document['exported_decision_count'], 1)
        self.assertEqual(document['decisions'][0]['decision'], 'keep')
        self.assertEqual(document['decisions'][0]['updated_at'], 'not-a-date')
        self.assertEqual(
            document['decisions'][0]['related_files'][0]['indexed_at'],
            'not-a-date',
        )
        self.assertTrue({
            'invalid_updated_at',
            'invalid_file_indexed_at',
            'reviewed_digest_differs_from_current_file',
        }.issubset(error_codes))

    def test_export_preserves_orphan_decision_and_reports_invalid_relation(self):
        with self.app.app_context():
            connection = db.engine.raw_connection()
            try:
                cursor = connection.cursor()
                cursor.execute('PRAGMA foreign_keys=OFF')
                cursor.execute(
                    'INSERT INTO multimedia_duplicate_review '
                    '(file_id, sha256, decision, updated_at) '
                    'VALUES (?, ?, ?, ?)',
                    (
                        99,
                        hashlib.sha256(b'orphan').hexdigest(),
                        'keep',
                        '2026-01-02 03:04:05',
                    ),
                )
                connection.commit()
            finally:
                connection.close()

        response = self.client.get(
            '/photos/api/inventory/duplicate-review/export'
        )
        document = json.loads(response.data)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(document['database_decision_count'], 1)
        self.assertEqual(document['exported_decision_count'], 1)
        self.assertFalse(document['integrity']['valid'])
        self.assertEqual(document['decisions'][0]['decision_id'], 99)
        self.assertEqual(document['decisions'][0]['related_files'], [])
        self.assertIn(
            'missing_multimedia_file',
            {error['code'] for error in document['integrity']['errors']},
        )
