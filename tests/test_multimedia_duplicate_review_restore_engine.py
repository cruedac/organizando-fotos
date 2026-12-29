import hashlib
import json
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

from flask import Flask

from app import db
from app.models.multimedia import MultimediaDuplicateReview, MultimediaFile
from app.services.multimedia_indexer import normalize_path
import app.services.multimedia_duplicate_review_restore as restore_service


class MultimediaDuplicateReviewRestoreEngineTestCase(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.temp_path = Path(self.temp_dir.name)
        self.app = Flask(__name__)
        self.app.config.update(
            SQLALCHEMY_DATABASE_URI='sqlite:///' + str(
                self.temp_path / 'duplicate-review-restore-engine.db'
            ).replace('\\', '/'),
            SQLALCHEMY_TRACK_MODIFICATIONS=False,
            TESTING=True,
        )
        db.init_app(self.app)
        with self.app.app_context():
            db.create_all()

    def tearDown(self):
        with self.app.app_context():
            db.session.remove()
            db.drop_all()
            db.engine.dispose()
        self.temp_dir.cleanup()

    def _digest(self, content):
        return hashlib.sha256(content).hexdigest()

    def _add_physical_file(self, file_id, path, content):
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
        stat_result = path.stat()
        digest = self._digest(content)
        with self.app.app_context():
            db.session.add(MultimediaFile(
                id=file_id,
                path=normalize_path(path),
                folder_path=normalize_path(path.parent),
                filename=path.name,
                extension='.jpg',
                media_type='image',
                size_bytes=stat_result.st_size,
                mtime_ns=stat_result.st_mtime_ns,
                sha256=digest,
                status='indexed',
            ))
            db.session.commit()
        return digest

    def _archive(self, entries):
        document = {
            'format': 'organizando-fotos.multimedia-duplicate-review',
            'format_version': 1,
            'generated_at': '2026-12-01T12:00:00Z',
            'decision_id_field': 'file_id',
            'database_decision_count': len(entries),
            'exported_decision_count': len(entries),
            'decisions': entries,
            'integrity': {
                'valid': True,
                'count_matches': True,
                'errors': [],
                'payload_sha256': None,
            },
        }
        document['integrity']['payload_sha256'] = hashlib.sha256(
            json.dumps(
                document,
                ensure_ascii=False,
                sort_keys=True,
                separators=(',', ':'),
            ).encode('utf-8')
        ).hexdigest()
        return json.dumps(document, ensure_ascii=False)

    def _entry_for_file(self, old_id, path, digest, decision, updated_at):
        timestamp = '2026-11-30T12:00:00Z'
        return {
            'decision_id': old_id,
            'file_id': old_id,
            'reviewed_sha256': digest,
            'decision': decision,
            'updated_at': updated_at,
            'related_multimedia_file_ids': [old_id],
            'related_files': [{
                'id': old_id,
                'path': str(path),
                'filename': Path(path).name,
                'current_sha256': digest,
                'status': 'indexed',
                'size_bytes': 123,
                'mtime_ns': 456,
                'indexed_at': timestamp,
            }],
        }

    def _preview(self, archive):
        with self.app.app_context():
            return restore_service.resolve_duplicate_review_restore(archive)

    def _restore(self, archive, preview):
        with self.app.app_context():
            return restore_service.restore_duplicate_reviews(archive, preview)

    def test_restores_keep_and_candidates_and_preserves_original_times(self):
        content = b'temporary duplicate content'
        digest = self._digest(content)
        keep_path = self.temp_path / 'new' / 'keep.jpg'
        candidate_path = self.temp_path / 'new' / 'candidate.jpg'
        self._add_physical_file(501, keep_path, content)
        self._add_physical_file(502, candidate_path, content)
        old_updated_at = '2026-10-25T10:11:12Z'
        archive = self._archive([
            self._entry_for_file(
                11, keep_path, digest, 'keep', old_updated_at
            ),
            self._entry_for_file(
                12, candidate_path, digest, 'candidate', old_updated_at
            ),
        ])
        preview = self._preview(archive)

        report = self._restore(archive, preview)

        self.assertEqual(report['total_original'], 2)
        self.assertEqual(report['restored'], 2)
        self.assertEqual(report['already_existing'], 0)
        self.assertEqual(report['conflicts'], 0)
        self.assertEqual(report['pending'], 0)
        with self.app.app_context():
            rows = {
                row.file_id: row
                for row in MultimediaDuplicateReview.query.order_by(
                    MultimediaDuplicateReview.file_id
                ).all()
            }
            self.assertEqual(
                {file_id: row.decision for file_id, row in rows.items()},
                {501: 'keep', 502: 'candidate'},
            )
            self.assertEqual(
                rows[501].updated_at,
                datetime(2026, 10, 25, 10, 11, 12),
            )

    def test_repeating_restore_is_idempotent(self):
        content = b'idempotent content'
        digest = self._digest(content)
        path = self.temp_path / 'new' / 'keep.jpg'
        self._add_physical_file(501, path, content)
        archive = self._archive([
            self._entry_for_file(
                11, path, digest, 'keep', '2026-10-25T10:11:12Z'
            ),
        ])
        preview = self._preview(archive)

        first = self._restore(archive, preview)
        second = self._restore(archive, preview)

        self.assertEqual(first['restored'], 1)
        self.assertEqual(second['restored'], 0)
        self.assertEqual(second['already_existing'], 1)
        with self.app.app_context():
            self.assertEqual(MultimediaDuplicateReview.query.count(), 1)

    def test_conflicting_existing_decision_is_not_overwritten(self):
        content = b'conflict content'
        digest = self._digest(content)
        path = self.temp_path / 'new' / 'keep.jpg'
        self._add_physical_file(501, path, content)
        archive = self._archive([
            self._entry_for_file(
                11, path, digest, 'keep', '2026-10-25T10:11:12Z'
            ),
        ])
        preview = self._preview(archive)
        with self.app.app_context():
            db.session.add(MultimediaDuplicateReview(
                file_id=501,
                sha256=digest,
                decision='candidate',
                updated_at=datetime(2026, 11, 1, 0, 0, 0),
            ))
            db.session.commit()

        report = self._restore(archive, preview)

        self.assertEqual(report['conflicts'], 1)
        self.assertEqual(report['restored'], 0)
        with self.app.app_context():
            row = MultimediaDuplicateReview.query.filter_by(file_id=501).one()
            self.assertEqual(row.decision, 'candidate')
            self.assertEqual(row.updated_at, datetime(2026, 11, 1, 0, 0, 0))

    def test_candidate_without_valid_keep_remains_pending_as_conflict(self):
        content = b'candidate without keep'
        digest = self._digest(content)
        path = self.temp_path / 'new' / 'candidate.jpg'
        self._add_physical_file(501, path, content)
        archive = self._archive([
            self._entry_for_file(
                11, path, digest, 'candidate', '2026-10-25T10:11:12Z'
            ),
        ])
        preview = self._preview(archive)

        report = self._restore(archive, preview)

        self.assertEqual(report['restored'], 0)
        self.assertEqual(report['conflicts'], 1)
        self.assertEqual(report['decisions'][0]['status'], 'conflict')
        with self.app.app_context():
            self.assertEqual(MultimediaDuplicateReview.query.count(), 0)

    def test_candidate_waits_when_existing_keep_file_cannot_be_verified(self):
        content = b'keep and candidate content'
        digest = self._digest(content)
        keep_path = self.temp_path / 'new' / 'keep.jpg'
        candidate_path = self.temp_path / 'new' / 'candidate.jpg'
        self._add_physical_file(501, keep_path, content)
        self._add_physical_file(502, candidate_path, content)
        with self.app.app_context():
            db.session.add(MultimediaDuplicateReview(
                file_id=501,
                sha256=digest,
                decision='keep',
                updated_at=datetime(2026, 11, 1, 0, 0, 0),
            ))
            db.session.commit()
        archive = self._archive([
            self._entry_for_file(
                11, keep_path, digest, 'keep', '2026-10-25T10:11:12Z'
            ),
            self._entry_for_file(
                12, candidate_path, digest, 'candidate', '2026-10-25T10:11:12Z'
            ),
        ])
        preview = self._preview(archive)
        keep_path.write_bytes(b'changed existing keep file')

        report = self._restore(archive, preview)

        self.assertEqual(report['restored'], 0)
        self.assertEqual(report['pending'], 2)
        with self.app.app_context():
            rows = MultimediaDuplicateReview.query.order_by(
                MultimediaDuplicateReview.file_id
            ).all()
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0].file_id, 501)
            self.assertEqual(rows[0].decision, 'keep')

    def test_changed_file_after_preview_is_left_pending(self):
        original_content = b'content before preview'
        digest = self._digest(original_content)
        path = self.temp_path / 'new' / 'keep.jpg'
        self._add_physical_file(501, path, original_content)
        archive = self._archive([
            self._entry_for_file(
                11, path, digest, 'keep', '2026-10-25T10:11:12Z'
            ),
        ])
        preview = self._preview(archive)
        path.write_bytes(b'changed after preview')

        report = self._restore(archive, preview)

        self.assertEqual(report['restored'], 0)
        self.assertEqual(report['pending'], 1)
        self.assertIn('SHA-256 actual', report['decisions'][0]['reason'])
        with self.app.app_context():
            self.assertEqual(MultimediaDuplicateReview.query.count(), 0)

    def test_failed_group_transaction_rolls_back_and_can_resume(self):
        first_content = b'first independent group'
        second_content = b'second independent group'
        first_digest = self._digest(first_content)
        second_digest = self._digest(second_content)
        first_path = self.temp_path / 'first' / 'keep.jpg'
        second_path = self.temp_path / 'second' / 'keep.jpg'
        self._add_physical_file(501, first_path, first_content)
        self._add_physical_file(502, second_path, second_content)
        archive = self._archive([
            self._entry_for_file(
                11, first_path, first_digest, 'keep', '2026-10-25T10:11:12Z'
            ),
            self._entry_for_file(
                12, second_path, second_digest, 'keep', '2026-10-26T10:11:12Z'
            ),
        ])
        preview = self._preview(archive)
        actual_flush = restore_service._flush_restored_decisions
        calls = []

        def flush_then_fail_once(session):
            actual_flush(session)
            if not calls:
                calls.append(True)
                raise RuntimeError('fallo simulado durante flush')

        with patch.object(
            restore_service,
            '_flush_restored_decisions',
            side_effect=flush_then_fail_once,
        ):
            first_run = self._restore(archive, preview)

        self.assertEqual(first_run['restored'], 1)
        self.assertEqual(first_run['errors'], 1)
        with self.app.app_context():
            self.assertEqual(MultimediaDuplicateReview.query.count(), 1)

        resumed = self._restore(archive, preview)

        self.assertEqual(resumed['restored'], 1)
        self.assertEqual(resumed['already_existing'], 1)
        self.assertEqual(resumed['errors'], 0)
        with self.app.app_context():
            self.assertEqual(MultimediaDuplicateReview.query.count(), 2)


if __name__ == '__main__':
    unittest.main()
