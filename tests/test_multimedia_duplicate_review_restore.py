import hashlib
import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from flask import Flask

from app import db
from app.models.multimedia import MultimediaDuplicateReview, MultimediaFile
from app.services.multimedia_indexer import normalize_path
from app.services.multimedia_duplicate_review_restore import (
    resolve_duplicate_review_restore,
)


class MultimediaDuplicateReviewRestoreTestCase(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.temp_path = Path(self.temp_dir.name)
        self.app = Flask(__name__)
        self.app.config.update(
            SQLALCHEMY_DATABASE_URI='sqlite:///' + str(
                self.temp_path / 'duplicate-review-restore.db'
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
        return hashlib.sha256(content.encode('utf-8')).hexdigest()

    def _entry(self, file_id, path, digest, decision='keep'):
        timestamp = '2026-11-30T12:00:00Z'
        return {
            'decision_id': file_id,
            'file_id': file_id,
            'reviewed_sha256': digest,
            'decision': decision,
            'updated_at': timestamp,
            'related_multimedia_file_ids': [file_id],
            'related_files': [{
                'id': file_id,
                'path': str(path),
                'filename': Path(path).name,
                'current_sha256': digest,
                'status': 'indexed',
                'size_bytes': 123,
                'mtime_ns': 456,
                'indexed_at': timestamp,
            }],
        }

    def _archive(self, entries, errors=None):
        errors = errors or []
        document = {
            'format': 'organizando-fotos.multimedia-duplicate-review',
            'format_version': 1,
            'generated_at': '2026-12-01T12:00:00Z',
            'decision_id_field': 'file_id',
            'database_decision_count': len(entries),
            'exported_decision_count': len(entries),
            'decisions': entries,
            'integrity': {
                'valid': not errors,
                'count_matches': True,
                'errors': errors,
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

    def _add_file(self, file_id, path, digest, decision=None):
        with self.app.app_context():
            file_record = MultimediaFile(
                id=file_id,
                path=normalize_path(Path(path)),
                folder_path=normalize_path(Path(path).parent),
                filename=Path(path).name,
                extension='.jpg',
                media_type='image',
                size_bytes=123,
                mtime_ns=456,
                sha256=digest,
                status='indexed',
            )
            db.session.add(file_record)
            if decision is not None:
                db.session.add(MultimediaDuplicateReview(
                    file_id=file_id,
                    sha256=digest,
                    decision=decision,
                    updated_at=datetime(2026, 11, 30, 12, 0, 0),
                ))
            db.session.commit()

    def _resolve(self, archive):
        with self.app.app_context():
            return resolve_duplicate_review_restore(archive)

    def test_exact_path_and_sha_is_automatically_recoverable(self):
        digest = self._digest('same content')
        original_path = self.temp_path / 'photos' / 'keep.jpg'
        new_copy_path = self.temp_path / 'photos' / 'new-copy.jpg'
        self._add_file(501, original_path, digest)
        self._add_file(502, new_copy_path, digest)

        report = self._resolve(self._archive([
            self._entry(11, original_path, digest),
        ]))

        decision = report['decisions'][0]
        self.assertTrue(report['archive_valid'])
        self.assertEqual(decision['classification'], 'exact_match')
        self.assertEqual(decision['proposed_file']['id'], 501)
        self.assertTrue(decision['recoverable_automatically'])
        self.assertFalse(decision['requires_human_intervention'])
        with self.app.app_context():
            self.assertEqual(MultimediaDuplicateReview.query.count(), 0)

    def test_same_path_with_different_sha_is_modified(self):
        path = self.temp_path / 'photos' / 'changed.jpg'
        self._add_file(501, path, self._digest('new content'))

        report = self._resolve(self._archive([
            self._entry(11, path, self._digest('old content')),
        ]))

        decision = report['decisions'][0]
        self.assertEqual(decision['classification'], 'modified')
        self.assertEqual(decision['proposed_file']['id'], 501)
        self.assertFalse(decision['recoverable_automatically'])

    def test_unique_same_sha_at_another_path_is_possible_move(self):
        digest = self._digest('moved content')
        old_path = self.temp_path / 'old' / 'photo.jpg'
        new_path = self.temp_path / 'new' / 'photo.jpg'
        self._add_file(501, new_path, digest)

        decision = self._resolve(self._archive([
            self._entry(11, old_path, digest),
        ]))['decisions'][0]

        self.assertEqual(decision['classification'], 'possible_move')
        self.assertEqual(decision['proposed_file']['id'], 501)
        self.assertTrue(decision['requires_human_intervention'])
        self.assertFalse(decision['recoverable_automatically'])

    def test_multiple_same_sha_targets_are_ambiguous(self):
        digest = self._digest('copied content')
        old_path = self.temp_path / 'old' / 'photo.jpg'
        self._add_file(501, self.temp_path / 'new-a' / 'photo.jpg', digest)
        self._add_file(502, self.temp_path / 'new-b' / 'photo.jpg', digest)

        decision = self._resolve(self._archive([
            self._entry(11, old_path, digest),
        ]))['decisions'][0]

        self.assertEqual(decision['classification'], 'ambiguous')
        self.assertIsNone(decision['proposed_file'])
        self.assertEqual(
            {item['id'] for item in decision['candidate_files']},
            {501, 502},
        )
        self.assertFalse(decision['recoverable_automatically'])

    def test_missing_file_is_not_found(self):
        digest = self._digest('missing content')
        decision = self._resolve(self._archive([
            self._entry(11, self.temp_path / 'gone.jpg', digest),
        ]))['decisions'][0]

        self.assertEqual(decision['classification'], 'not_found')
        self.assertIsNone(decision['proposed_file'])
        self.assertTrue(decision['requires_human_intervention'])

    def test_checksum_error_marks_decisions_invalid(self):
        digest = self._digest('checksum content')
        path = self.temp_path / 'photo.jpg'
        document = json.loads(self._archive([
            self._entry(11, path, digest),
        ]))
        document['decisions'][0]['decision'] = 'candidate'

        report = self._resolve(json.dumps(document))

        self.assertFalse(report['archive_valid'])
        self.assertIn(
            'checksum_mismatch',
            {error['code'] for error in report['validation_errors']},
        )
        self.assertEqual(report['decisions'][0]['classification'], 'invalid')

    def test_unsupported_version_invalidates_decisions(self):
        digest = self._digest('unsupported version')
        document = json.loads(self._archive([
            self._entry(11, self.temp_path / 'photo.jpg', digest),
        ]))
        document['format_version'] = 2
        document['integrity']['payload_sha256'] = None
        document['integrity']['payload_sha256'] = hashlib.sha256(
            json.dumps(
                document,
                ensure_ascii=False,
                sort_keys=True,
                separators=(',', ':'),
            ).encode('utf-8')
        ).hexdigest()

        report = self._resolve(json.dumps(document))

        self.assertFalse(report['archive_valid'])
        self.assertIn(
            'unsupported_format_version',
            {error['code'] for error in report['validation_errors']},
        )
        self.assertEqual(report['decisions'][0]['classification'], 'invalid')

    def test_count_mismatch_invalidates_decisions(self):
        digest = self._digest('count mismatch')
        document = json.loads(self._archive([
            self._entry(11, self.temp_path / 'photo.jpg', digest),
        ]))
        document['database_decision_count'] = 2
        document['integrity']['payload_sha256'] = None
        document['integrity']['payload_sha256'] = hashlib.sha256(
            json.dumps(
                document,
                ensure_ascii=False,
                sort_keys=True,
                separators=(',', ':'),
            ).encode('utf-8')
        ).hexdigest()

        report = self._resolve(json.dumps(document))

        self.assertFalse(report['archive_valid'])
        self.assertIn(
            'decision_count_mismatch',
            {error['code'] for error in report['validation_errors']},
        )
        self.assertEqual(report['decisions'][0]['classification'], 'invalid')

    def test_invalid_decision_is_preserved_and_marked_invalid(self):
        digest = self._digest('invalid decision content')
        path = self.temp_path / 'photo.jpg'
        archive = self._archive(
            [self._entry(11, path, digest, decision='custom-state')],
            errors=[{
                'code': 'invalid_decision',
                'decision_id': 11,
            }],
        )

        decision = self._resolve(archive)['decisions'][0]

        self.assertEqual(decision['decision'], 'custom-state')
        self.assertEqual(decision['classification'], 'invalid')
        self.assertIn('invalid_decision', decision['source_validation_errors'])

    def test_duplicate_decision_ids_are_invalid(self):
        digest = self._digest('duplicate identifiers')
        archive = self._archive([
            self._entry(11, self.temp_path / 'one.jpg', digest),
            self._entry(11, self.temp_path / 'two.jpg', digest),
        ])

        report = self._resolve(archive)

        self.assertEqual(
            [item['classification'] for item in report['decisions']],
            ['invalid', 'invalid'],
        )
        self.assertTrue(all(
            'duplicate_decision_id' in item['source_validation_errors']
            for item in report['decisions']
        ))

    def test_inconsistent_related_file_id_is_invalid(self):
        digest = self._digest('inconsistent relation')
        document = json.loads(self._archive([
            self._entry(11, self.temp_path / 'photo.jpg', digest),
        ]))
        document['decisions'][0]['related_files'][0]['id'] = 99
        document['integrity']['payload_sha256'] = None
        document['integrity']['payload_sha256'] = hashlib.sha256(
            json.dumps(
                document,
                ensure_ascii=False,
                sort_keys=True,
                separators=(',', ':'),
            ).encode('utf-8')
        ).hexdigest()

        decision = self._resolve(json.dumps(document))['decisions'][0]

        self.assertEqual(decision['classification'], 'invalid')
        self.assertIn(
            'related_file_id_mismatch',
            decision['source_validation_errors'],
        )

    def test_invalid_review_timestamp_is_invalid(self):
        digest = self._digest('invalid timestamp')
        document = json.loads(self._archive([
            self._entry(11, self.temp_path / 'photo.jpg', digest),
        ]))
        document['decisions'][0]['updated_at'] = '2026-11-30'
        document['integrity']['payload_sha256'] = None
        document['integrity']['payload_sha256'] = hashlib.sha256(
            json.dumps(
                document,
                ensure_ascii=False,
                sort_keys=True,
                separators=(',', ':'),
            ).encode('utf-8')
        ).hexdigest()

        decision = self._resolve(json.dumps(document))['decisions'][0]

        self.assertEqual(decision['classification'], 'invalid')
        self.assertIn('invalid_updated_at', decision['source_validation_errors'])

    def test_existing_destination_decision_is_never_overwritten(self):
        digest = self._digest('existing decision content')
        path = self.temp_path / 'photo.jpg'
        self._add_file(501, path, digest, decision='candidate')

        decision = self._resolve(self._archive([
            self._entry(11, path, digest, decision='keep'),
        ]))['decisions'][0]

        self.assertEqual(decision['classification'], 'existing_decision')
        self.assertFalse(decision['recoverable_automatically'])
        self.assertFalse(decision['existing_decision']['matches_archive'])
        with self.app.app_context():
            stored = MultimediaDuplicateReview.query.filter_by(
                file_id=501
            ).one()
            self.assertEqual(stored.decision, 'candidate')

    def test_incoherent_groups_are_classified_as_group_conflict(self):
        shared_digest = self._digest('two keeps')
        orphan_candidate_digest = self._digest('candidate without keep')
        first_path = self.temp_path / 'first.jpg'
        second_path = self.temp_path / 'second.jpg'
        candidate_path = self.temp_path / 'candidate.jpg'
        self._add_file(501, first_path, shared_digest)
        self._add_file(502, second_path, shared_digest)
        self._add_file(503, candidate_path, orphan_candidate_digest)
        archive = self._archive([
            self._entry(11, first_path, shared_digest, decision='keep'),
            self._entry(12, second_path, shared_digest, decision='keep'),
            self._entry(
                13,
                candidate_path,
                orphan_candidate_digest,
                decision='candidate',
            ),
        ])

        report = self._resolve(archive)
        classifications = {
            item['decision_id']: item['classification']
            for item in report['decisions']
        }

        self.assertEqual(classifications, {
            11: 'group_conflict',
            12: 'group_conflict',
            13: 'group_conflict',
        })
        self.assertEqual(report['summary']['automatically_recoverable_count'], 0)

    def test_candidate_requires_a_resolved_keep_and_target_is_not_reused(self):
        digest = self._digest('shared physical copy')
        old_keep_path = self.temp_path / 'old-keep.jpg'
        candidate_path = self.temp_path / 'candidate.jpg'
        self._add_file(501, candidate_path, digest)
        archive = self._archive([
            self._entry(11, old_keep_path, digest, decision='keep'),
            self._entry(12, candidate_path, digest, decision='candidate'),
        ])

        report = self._resolve(archive)

        self.assertEqual(
            {item['classification'] for item in report['decisions']},
            {'group_conflict'},
        )
        self.assertEqual(
            {item['proposed_file']['id'] for item in report['decisions']},
            {501},
        )
        self.assertEqual(report['summary']['automatically_recoverable_count'], 0)

    def test_candidate_and_exact_keep_can_both_be_resolved(self):
        digest = self._digest('reviewed duplicate group')
        keep_path = self.temp_path / 'keep.jpg'
        candidate_path = self.temp_path / 'candidate.jpg'
        self._add_file(501, keep_path, digest)
        self._add_file(502, candidate_path, digest)

        report = self._resolve(self._archive([
            self._entry(11, keep_path, digest, decision='keep'),
            self._entry(12, candidate_path, digest, decision='candidate'),
        ]))

        self.assertEqual(
            {item['classification'] for item in report['decisions']},
            {'exact_match'},
        )
        self.assertEqual(report['summary']['automatically_recoverable_count'], 2)

    def test_resolver_does_not_flush_pending_session_changes(self):
        digest = self._digest('read only session')
        path = self.temp_path / 'existing.jpg'
        self._add_file(501, path, digest)
        archive = self._archive([
            self._entry(11, path, digest),
        ])

        with self.app.app_context():
            pending = MultimediaFile(
                id=999,
                path=normalize_path(self.temp_path / 'pending.jpg'),
                folder_path=normalize_path(self.temp_path),
                filename='pending.jpg',
                extension='.jpg',
                media_type='image',
                sha256=digest,
                status='indexed',
            )
            db.session.add(pending)
            report = resolve_duplicate_review_restore(archive)
            self.assertIn(pending, db.session.new)
            self.assertEqual(report['decisions'][0]['classification'], 'exact_match')
            db.session.rollback()


if __name__ == '__main__':
    unittest.main()
