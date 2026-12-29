import hashlib
import os
import tempfile
import threading
import time
import unittest
from datetime import datetime, timedelta
from logging.handlers import RotatingFileHandler
from pathlib import Path
from unittest.mock import patch

from PIL import Image, ImageDraw
from sqlalchemy import inspect

from app import create_app, db
from app.models.multimedia import (
    MultimediaDiscoveredFile,
    MultimediaDiscoveryJob,
    MultimediaFile,
    MultimediaFolder,
    MultimediaVisualJob,
)
from app.services.multimedia_folder_discovery import register_discovery_root
from app.services.visual_hashing import (
    VISUAL_HASH_VERSION,
    compute_visual_hashes,
    hamming_distance,
)
from app.services.visual_indexer import (
    create_visual_job,
    recover_expired_visual_jobs,
    resume_visual_job,
    run_visual_job,
    start_visual_thread,
    stop_visual_job,
)
from app.services.visual_similarity import BKTree, build_similar_groups
from config import Config
from migrations.add_multimedia_inventory import upgrade


THRESHOLDS = {
    'very_high': {'phash': 4, 'dhash': 4},
    'high': {'phash': 8, 'dhash': 8},
    'moderate': {'phash': 12, 'dhash': 12},
}


class VisualSimilarityTestCase(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.temp_path = Path(self.temp_dir.name)
        self.root = self.temp_path / 'visual-media'
        self.root.mkdir()

        class TestConfig(Config):
            pass

        TestConfig.SQLALCHEMY_DATABASE_URI = 'sqlite:///' + str(
            self.temp_path / 'visual.db'
        ).replace('\\', '/')
        TestConfig.TESTING = True
        TestConfig.VISUAL_SIMILARITY_THRESHOLDS = THRESHOLDS
        self.config = TestConfig
        self.app = create_app(TestConfig)
        with self.app.app_context():
            root = register_discovery_root(str(self.root))
            root.discovery_generation = 1
            root.active_generation = 1
            root.availability_status = 'available'
            db.session.add(MultimediaDiscoveryJob(
                root_id=root.id,
                generation=1,
                scan_token='test-visual-discovery-{}'.format(root.id),
                status='completed',
                include_subfolders=False,
                folders_total=1,
                folders_processed=1,
                file_manifest_version=1,
            ))
            db.session.add(MultimediaFolder(
                root_id=root.id,
                parent_id=None,
                path=os.path.normcase(os.path.normpath(str(self.root))),
                relative_path='',
                name=root.label,
                discovery_status='completed',
                discovery_generation=1,
            ))
            db.session.commit()
            self.discovery_root_id = root.id
        self.client = self.app.test_client()

    def tearDown(self):
        other_app = getattr(self, 'other_app', None)
        if other_app is not None:
            with other_app.app_context():
                db.session.remove()
                db.engine.dispose()
        with self.app.app_context():
            db.session.remove()
            db.drop_all()
            db.engine.dispose()
        for handler in self.app.logger.handlers[:]:
            if isinstance(handler, RotatingFileHandler):
                self.app.logger.removeHandler(handler)
                handler.close()
        self.temp_dir.cleanup()

    def _pattern_image(self, path, size=(128, 96), color_shift=0):
        image = Image.new('RGB', size, (242, 238, 224))
        draw = ImageDraw.Draw(image)
        draw.rectangle((8 + color_shift, 9, 57, 47), fill=(24, 78, 152))
        draw.ellipse((63, 12, 113, 62), fill=(190, 41, 54))
        draw.line((5, 76, 120, 71 - color_shift), fill=(25, 30, 35), width=5)
        draw.polygon(
            [(34, 55), (48, 86), (18, 88)],
            fill=(28, 146, 83)
        )
        image.save(path)
        image.close()
        return path

    def _inventory(self, path):
        info = path.stat()
        record = MultimediaFile(
            path=os.path.normcase(os.path.normpath(str(path))),
            folder_path=os.path.normcase(os.path.normpath(str(path.parent))),
            filename=path.name,
            extension=path.suffix.lower(),
            media_type='image',
            size_bytes=info.st_size,
            mtime_ns=info.st_mtime_ns,
            sha256=hashlib.sha256(path.read_bytes()).hexdigest(),
            status='indexed',
        )
        with self.app.app_context():
            db.session.add(record)
            folder = MultimediaFolder.query.filter_by(root_id=self.discovery_root_id).one()
            db.session.add(MultimediaDiscoveredFile(
                root_id=self.discovery_root_id, discovery_generation=1, folder_id=folder.id,
                path=record.path, relative_path=record.filename, filename=record.filename,
                extension=record.extension, media_type='image', size_bytes=record.size_bytes,
                mtime_ns=record.mtime_ns, attempt_token='fixture',
            ))
            folder.direct_file_count += 1
            folder.direct_media_file_count += 1
            MultimediaDiscoveryJob.query.filter_by(root_id=self.discovery_root_id).one().files_found += 1
            db.session.commit()
            return record.id

    def _analyze(self, file_ids=None, force_reanalysis=False):
        with self.app.app_context():
            job = create_visual_job(
                self.root.resolve(),
                file_ids=file_ids,
                force_reanalysis=force_reanalysis,
            )
            job_id = job.id
        run_visual_job(self.app, job_id)
        with self.app.app_context():
            job = MultimediaVisualJob.query.get(job_id)
            return job_id, job.status, job.files_processed, job.files_skipped, job.files_with_errors

    def _records_by_name(self):
        with self.app.app_context():
            return {
                item.filename: item
                for item in MultimediaFile.query.order_by(MultimediaFile.id).all()
            }

    def test_hashes_are_64_bit_and_exact_copy_is_visual_duplicate(self):
        first = self._pattern_image(self.root / 'first.png')
        second = self.root / 'second.png'
        second.write_bytes(first.read_bytes())
        first_bytes, first_mtime = first.read_bytes(), first.stat().st_mtime_ns
        self._inventory(first)
        self._inventory(second)

        _, status, processed, skipped, errors = self._analyze()
        records = self._records_by_name()

        self.assertEqual((status, processed, skipped, errors), ('completed', 2, 0, 0))
        self.assertEqual(len(records['first.png'].visual_phash), 16)
        self.assertEqual(len(records['first.png'].visual_dhash), 16)
        self.assertEqual(records['first.png'].visual_phash, records['second.png'].visual_phash)
        self.assertEqual(records['first.png'].visual_dhash, records['second.png'].visual_dhash)
        self.assertEqual(records['first.png'].visual_algorithm_version, VISUAL_HASH_VERSION)
        self.assertEqual(first.read_bytes(), first_bytes)
        self.assertEqual(first.stat().st_mtime_ns, first_mtime)
        with self.app.app_context():
            groups = build_similar_groups(THRESHOLDS)
        self.assertEqual(groups[0]['kind'], 'visual_duplicate')
        self.assertEqual(groups[0]['file_count'], 2)

    def test_png_jpeg_resize_and_quality_changes_remain_close(self):
        base_path = self._pattern_image(self.root / 'source.png')
        source = Image.open(base_path)
        source.save(self.root / 'converted.jpg', quality=95)
        source.resize((64, 48), Image.Resampling.LANCZOS).save(
            self.root / 'resized.jpg',
            quality=90,
        )
        source.save(self.root / 'compressed.jpg', quality=35)
        source.close()
        for path in sorted(self.root.glob('*')):
            self._inventory(path)

        self._analyze()
        records = self._records_by_name()
        reference = records['source.png']
        for filename in ('converted.jpg', 'resized.jpg', 'compressed.jpg'):
            self.assertLessEqual(
                hamming_distance(reference.visual_phash, records[filename].visual_phash),
                THRESHOLDS['moderate']['phash'],
            )
            self.assertLessEqual(
                hamming_distance(reference.visual_dhash, records[filename].visual_dhash),
                THRESHOLDS['moderate']['dhash'],
            )

    def test_slight_edit_is_similar_but_unrelated_pattern_is_not(self):
        edited = self._pattern_image(self.root / 'edited.png', color_shift=1)
        unrelated = Image.new('RGB', (128, 96), 'black')
        draw = ImageDraw.Draw(unrelated)
        for x in range(0, 128, 8):
            draw.line((x, 0, 127 - x, 95), fill=(255, 255, 255), width=3)
        unrelated.save(self.root / 'unrelated.png')
        unrelated.close()
        self._pattern_image(self.root / 'original.png')
        self._inventory(edited)
        self._inventory(self.root / 'original.png')
        self._inventory(self.root / 'unrelated.png')

        self._analyze()
        records = self._records_by_name()
        self.assertLessEqual(
            hamming_distance(
                records['original.png'].visual_phash,
                records['edited.png'].visual_phash,
            ),
            THRESHOLDS['moderate']['phash'],
        )
        self.assertGreater(
            hamming_distance(
                records['original.png'].visual_phash,
                records['unrelated.png'].visual_phash,
            ),
            THRESHOLDS['moderate']['phash'],
        )

    def test_corrupt_and_unsupported_images_report_errors_and_continue(self):
        good = self._pattern_image(self.root / 'good.png')
        corrupt = self.root / 'broken.png'
        corrupt.write_bytes(b'\x89PNG\r\n\x1a\nnot an image')
        unsupported = self.root / 'unsupported.jpg'
        unsupported.write_text('plain text with a deceptive image extension')
        self._inventory(corrupt)
        self._inventory(good)
        self._inventory(unsupported)

        _, status, processed, _, errors = self._analyze()
        records = self._records_by_name()

        self.assertEqual(status, 'completed_with_errors')
        self.assertEqual(processed, 1)
        self.assertEqual(errors, 2)
        self.assertEqual(records['broken.png'].visual_status, 'error')
        self.assertEqual(records['unsupported.jpg'].visual_status, 'error')
        self.assertEqual(records['good.png'].visual_status, 'indexed')

    def test_file_modified_during_analysis_is_not_assigned_stale_hashes(self):
        path = self._pattern_image(self.root / 'changed.png')
        self._inventory(path)
        original_compute = compute_visual_hashes

        def mutate_after_hash(root, file_path, max_pixels):
            result = original_compute(root, file_path, max_pixels)
            with file_path.open('ab') as target:
                target.write(b'changed')
            return result

        with patch(
            'app.services.visual_indexer.compute_visual_hashes',
            side_effect=mutate_after_hash,
        ):
            _, status, processed, _, errors = self._analyze()

        record = self._records_by_name()['changed.png']
        self.assertEqual((status, processed, errors), ('completed_with_errors', 0, 1))
        self.assertEqual(record.visual_status, 'error')
        self.assertIsNone(record.visual_phash)
        self.assertIsNone(record.visual_dhash)

    def test_unchanged_hashes_are_reused_but_algorithm_version_recalculates(self):
        path = self._pattern_image(self.root / 'incremental.png')
        self._inventory(path)
        self._analyze()

        with patch(
            'app.services.visual_indexer.compute_visual_hashes',
            side_effect=AssertionError('compatible visual hash should be reused'),
        ):
            _, status, processed, skipped, _ = self._analyze()
        self.assertEqual((status, processed, skipped), ('completed', 0, 1))

        with self.app.app_context():
            record = MultimediaFile.query.one()
            record.visual_algorithm_version = VISUAL_HASH_VERSION - 1
            db.session.commit()
        with patch(
            'app.services.visual_indexer.compute_visual_hashes',
            wraps=compute_visual_hashes,
        ) as compute:
            _, status, processed, _, _ = self._analyze()
        self.assertEqual((status, processed), ('completed', 1))
        compute.assert_called_once()

    def test_visual_inventory_starts_with_cached_images_and_only_opens_pending(self):
        self._inventory(self._pattern_image(self.root / 'cached.png'))
        self._analyze()
        self._inventory(self._pattern_image(self.root / 'new.png'))
        with self.app.app_context():
            folder = MultimediaFolder.query.filter_by(root_id=self.discovery_root_id).one()
            job = create_visual_job(self.root, discovered_directories=[folder.path],
                                    discovery_root_id=folder.root_id, discovery_generation=1,
                                    discovery_folder_id=folder.id)
            self.assertEqual((job.files_total, job.files_skipped), (2, 1))
            job_id = job.id
        with patch('app.services.visual_indexer.validate_image_path') as validate:
            run_visual_job(self.app, job_id)
        self.assertEqual([call.args[1].name for call in validate.call_args_list], ['new.png'])
        with self.app.app_context():
            job = db.session.get(MultimediaVisualJob, job_id)
            self.assertEqual((job.status, job.files_processed, job.files_skipped), ('completed', 1, 1))

    def test_visual_resume_counts_cached_files_after_cursor_only_once(self):
        broken = self.root / 'broken.png'
        broken.write_bytes(b'not an image')
        self._inventory(broken)
        cached = self._inventory(self._pattern_image(self.root / 'cached.png'))
        self._analyze(file_ids=[cached])
        self._inventory(self._pattern_image(self.root / 'new.png'))
        with self.app.app_context():
            folder = MultimediaFolder.query.filter_by(root_id=self.discovery_root_id).one()
            job_id = create_visual_job(self.root, discovered_directories=[folder.path],
                                       discovery_root_id=folder.root_id, discovery_generation=1,
                                       discovery_folder_id=folder.id).id

        def stop_before_last(root, path, max_pixels):
            if path.name == 'new.png':
                with self.app.app_context():
                    stop_visual_job(job_id)
            return compute_visual_hashes(root, path, max_pixels=max_pixels)

        with patch('app.services.visual_indexer.compute_visual_hashes', side_effect=stop_before_last):
            run_visual_job(self.app, job_id)
        with self.app.app_context():
            job = db.session.get(MultimediaVisualJob, job_id)
            self.assertEqual((job.status, job.files_skipped, job.files_with_errors), ('stopped', 1, 1))
            resume_visual_job(job_id)
        with patch('app.services.visual_indexer.compute_visual_hashes', wraps=compute_visual_hashes) as compute:
            run_visual_job(self.app, job_id)
        self.assertEqual([call.args[1].name for call in compute.call_args_list], ['new.png'])
        with self.app.app_context():
            job = db.session.get(MultimediaVisualJob, job_id)
            self.assertEqual(job.status, 'completed_with_errors')
            self.assertEqual((job.files_processed, job.files_skipped, job.files_with_errors), (1, 1, 1))

    def test_force_reanalysis_recalculates_hashes(self):
        path = self._pattern_image(self.root / 'forced.png')
        self._inventory(path)
        self._analyze()
        with patch(
            'app.services.visual_indexer.compute_visual_hashes',
            wraps=compute_visual_hashes,
        ) as compute:
            _, status, processed, skipped, _ = self._analyze(force_reanalysis=True)
        self.assertEqual((status, processed, skipped), ('completed', 1, 0))
        compute.assert_called_once()

    def test_changed_file_signature_invalidates_saved_visual_hash(self):
        path = self._pattern_image(self.root / 'changed-metadata.png')
        self._inventory(path)
        self._analyze()
        with self.app.app_context():
            old_hash = MultimediaFile.query.one().visual_phash
        os.utime(
            path,
            ns=(path.stat().st_atime_ns, path.stat().st_mtime_ns + 2_000_000),
        )
        with patch(
            'app.services.visual_indexer.compute_visual_hashes',
            wraps=compute_visual_hashes,
        ) as compute:
            self._analyze()
        compute.assert_called_once()
        self.assertEqual(self._records_by_name()['changed-metadata.png'].visual_status, 'indexed')
        self.assertEqual(self._records_by_name()['changed-metadata.png'].visual_phash, old_hash)

    def test_interrupted_job_resumes_after_last_committed_file(self):
        first = self._pattern_image(self.root / 'first-resume.png')
        second = self._pattern_image(self.root / 'second-resume.png', color_shift=1)
        first_id = self._inventory(first)
        self._inventory(second)
        with self.app.app_context():
            job = create_visual_job(self.root.resolve())
            job_id = job.id

        original_compute = compute_visual_hashes
        calls = []

        def interrupt_second(root, file_path, max_pixels):
            calls.append(file_path.name)
            if len(calls) == 2:
                raise SystemExit('simulated restart')
            return original_compute(root, file_path, max_pixels)

        with patch(
            'app.services.visual_indexer.compute_visual_hashes',
            side_effect=interrupt_second,
        ):
            with self.assertRaises(SystemExit):
                run_visual_job(self.app, job_id)

        with self.app.app_context():
            job = MultimediaVisualJob.query.get(job_id)
            self.assertEqual(job.last_file_id, first_id)
            first_record = MultimediaFile.query.filter_by(filename=first.name).one()
            self.assertEqual(first_record.visual_status, 'indexed')
            job.lease_expires_at = datetime.utcnow() - timedelta(seconds=1)
            db.session.commit()
            self.assertEqual(recover_expired_visual_jobs(), 0)
            with patch('app.services.multimedia_index_jobs.process_is_running', return_value=False):
                self.assertEqual(recover_expired_visual_jobs(), 1)
            resumed = resume_visual_job(job_id)
            self.assertEqual(resumed.last_file_id, first_id)
            self.assertFalse(resumed.force_reanalysis)

        with patch(
            'app.services.visual_indexer.compute_visual_hashes',
            wraps=compute_visual_hashes,
        ) as compute:
            run_visual_job(self.app, job_id)
        self.assertEqual(compute.call_count, 1)
        with self.app.app_context():
            job = MultimediaVisualJob.query.get(job_id)
            self.assertEqual(job.status, 'completed')
            self.assertEqual(job.files_processed, 2)
            self.assertEqual(job.files_skipped, 0)

    def test_detached_visual_worker_commits_image(self):
        image_id = self._inventory(self._pattern_image(self.root / 'detached.png'))
        with self.app.app_context():
            job_id = create_visual_job(self.root).id
            start_visual_thread(self.app, job_id)
            job = db.session.get(MultimediaVisualJob, job_id)
            self.assertIsNotNone(job.worker_pid)
            self.assertNotEqual(job.worker_pid, os.getpid())
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            with self.app.app_context():
                job = db.session.get(MultimediaVisualJob, job_id)
                if job.status in ('completed', 'failed', 'interrupted', 'completed_with_errors'):
                    self.assertEqual(job.status, 'completed', job.error_message)
                    self.assertEqual(job.last_file_id, image_id)
                    self.assertEqual(db.session.get(MultimediaFile, image_id).visual_status, 'indexed')
                    break
            time.sleep(.1)
        else:
            self.fail('El proceso visual no terminó a tiempo.')
        for thread in threading.enumerate():
            if thread.name == f'visual-watch-{job_id}':
                thread.join(5)
                self.assertFalse(thread.is_alive())

    def test_visual_stop_retains_checkpoint_and_resume_processes_remaining_image(self):
        first = self._inventory(self._pattern_image(self.root / 'first-stop.png'))
        second = self._inventory(self._pattern_image(self.root / 'second-stop.png', color_shift=1))
        with self.app.app_context():
            job_id = create_visual_job(self.root).id

        def stop_during_second(root, path, max_pixels):
            if path.name == 'second-stop.png':
                with self.app.app_context():
                    self.assertEqual(stop_visual_job(job_id).status, 'stopping')
            return compute_visual_hashes(root, path, max_pixels=max_pixels)

        with patch('app.services.visual_indexer.compute_visual_hashes', side_effect=stop_during_second):
            run_visual_job(self.app, job_id)
        with self.app.app_context():
            job = db.session.get(MultimediaVisualJob, job_id)
            self.assertEqual((job.status, job.last_file_id, job.files_processed), ('stopped', first, 1))
            self.assertIsNone(db.session.get(MultimediaFile, second).visual_phash)
            resume_visual_job(job_id)
        run_visual_job(self.app, job_id)
        with self.app.app_context():
            job = db.session.get(MultimediaVisualJob, job_id)
            self.assertEqual((job.status, job.last_file_id, job.files_processed), ('completed', second, 2))

    def test_independent_selection_and_api_do_not_expose_absolute_paths(self):
        first = self._pattern_image(self.root / 'selected.png')
        second = self._pattern_image(self.root / 'not-selected.png', color_shift=1)
        selected_id = self._inventory(first)
        self._inventory(second)

        response = self.client.post(
            '/photos/api/inventory/visual/jobs',
            json={
                'root_id': self.discovery_root_id,
                'relative_path': '',
                'file_ids': [selected_id],
            },
        )
        self.assertEqual(response.status_code, 202)
        job_id = response.get_json()['job_id']
        deadline = time.time() + 5
        while time.time() < deadline:
            progress = self.client.get(
                '/photos/api/inventory/visual/jobs/{}'.format(job_id)
            ).get_json()
            if progress['status'] in ('completed', 'completed_with_errors', 'failed'):
                break
            time.sleep(0.02)
        self.assertEqual(progress['status'], 'completed')
        self.assertNotIn('root_path', progress)
        with self.app.app_context():
            rows = {item.filename: item for item in MultimediaFile.query.all()}
            self.assertEqual(rows['selected.png'].visual_status, 'indexed')
            self.assertIsNone(rows['not-selected.png'].visual_status)

        file_response = self.client.get(
            '/photos/api/inventory/visual/files/{}'.format(selected_id)
        )
        self.assertEqual(file_response.status_code, 200)
        self.assertNotIn(str(self.root), file_response.get_data(as_text=True))
        thresholds_response = self.client.get(
            '/photos/api/inventory/visual/thresholds'
        )
        self.assertEqual(thresholds_response.status_code, 200)

    def test_api_rejects_selection_outside_root_and_invalid_force_flag(self):
        outside = self.temp_path / 'outside.png'
        self._pattern_image(outside)
        outside_id = self._inventory(outside)
        bad_selection = self.client.post(
            '/photos/api/inventory/visual/jobs',
            json={
                'root_id': self.discovery_root_id,
                'relative_path': '',
                'file_ids': [outside_id],
            },
        )
        bad_force = self.client.post(
            '/photos/api/inventory/visual/jobs',
            json={
                'root_id': self.discovery_root_id,
                'relative_path': '',
                'force_reanalysis': 'true',
            },
        )
        self.assertEqual(bad_selection.status_code, 400)
        self.assertEqual(bad_force.status_code, 400)
        with self.app.app_context():
            self.assertEqual(MultimediaVisualJob.query.count(), 0)

    def test_symlinked_image_is_rejected(self):
        outside = self.temp_path / 'outside-link-target.png'
        self._pattern_image(outside)
        link = self.root / 'linked.png'
        try:
            link.symlink_to(outside)
        except OSError as exc:
            self.skipTest('El sistema no permite enlaces simbólicos: {}'.format(exc))
        file_id = self._inventory(link)
        response = self.client.post(
            '/photos/api/inventory/visual/jobs',
            json={
                'root_id': self.discovery_root_id,
                'relative_path': '',
                'file_ids': [file_id],
            },
        )
        self.assertEqual(response.status_code, 400)

    def test_hamming_distance_and_bk_tree_radius_search(self):
        first = '0000000000000000'
        second = '0000000000000003'
        self.assertEqual(hamming_distance(first, second), 2)
        tree = BKTree()
        tree.add(first, 'first')
        tree.add(second, 'second')
        self.assertEqual(
            {item for item, _ in tree.search('0000000000000001', 1)},
            {'first', 'second'},
        )
        with self.assertRaises(ValueError):
            hamming_distance('not-a-hash', second)

    def test_grouping_does_not_merge_transitively_similar_images(self):
        names = ('a.png', 'b.png', 'c.png')
        hashes = (
            ('0000000000000000', '0000000000000000'),
            ('0000000000000001', '0000000000000000'),
            ('0000000000000003', '0000000000000000'),
        )
        with self.app.app_context():
            for name, (phash, dhash) in zip(names, hashes):
                db.session.add(MultimediaFile(
                    path=str(self.root / name),
                    folder_path=str(self.root),
                    filename=name,
                    extension='.png',
                    media_type='image',
                    status='indexed',
                    visual_phash=phash,
                    visual_dhash=dhash,
                    visual_algorithm_version=VISUAL_HASH_VERSION,
                    visual_status='indexed',
                ))
            db.session.commit()
            groups = build_similar_groups({
                'very_high': {'phash': 0, 'dhash': 0},
                'high': {'phash': 0, 'dhash': 0},
                'moderate': {'phash': 1, 'dhash': 0},
            })
        self.assertEqual(len(groups), 1)
        self.assertEqual(groups[0]['file_count'], 2)

    def test_only_current_algorithm_version_appears_in_groups(self):
        with self.app.app_context():
            db.session.add(MultimediaFile(
                path=str(self.root / 'legacy.png'),
                folder_path=str(self.root),
                filename='legacy.png',
                extension='.png',
                media_type='image',
                status='indexed',
                visual_phash='0000000000000000',
                visual_dhash='0000000000000000',
                visual_algorithm_version=VISUAL_HASH_VERSION - 1,
                visual_status='indexed',
            ))
            db.session.add(MultimediaFile(
                path=str(self.root / 'current.png'),
                folder_path=str(self.root),
                filename='current.png',
                extension='.png',
                media_type='image',
                status='indexed',
                visual_phash='0000000000000000',
                visual_dhash='0000000000000000',
                visual_algorithm_version=VISUAL_HASH_VERSION,
                visual_status='indexed',
            ))
            db.session.commit()
            groups = build_similar_groups(THRESHOLDS)
        self.assertEqual(groups, [])

    def test_visual_jobs_are_not_auto_started_and_duplicate_workers_are_blocked(self):
        path = self._pattern_image(self.root / 'pending.png')
        self._inventory(path)
        with self.app.app_context():
            job = create_visual_job(self.root.resolve())
            job_id = job.id
        self.other_app = create_app(self.config)
        with self.other_app.app_context():
            self.assertEqual(
                MultimediaVisualJob.query.get(job_id).status,
                'pending',
            )

        launcher = 'app.services.multimedia_index_worker.'
        with patch(launcher + 'subprocess.Popen') as process, patch(
            launcher + 'process_start_identity', return_value=12345,
        ), patch(launcher + 'Thread'):
            process.return_value.pid = 65432
            process.return_value.poll.return_value = None
            with self.app.app_context():
                start_visual_thread(self.app, job_id)
            with self.other_app.app_context():
                start_visual_thread(self.other_app, job_id)
            process.assert_called_once()

    def test_migration_is_idempotent_and_preserves_legacy_scan_schema(self):
        with self.app.app_context():
            scan_columns = {
                column['name']
                for column in inspect(db.engine).get_columns('photos_scan')
            }
            summary_columns = {
                column['name']
                for column in inspect(db.engine).get_columns('photos_scan_summary')
            }
            upgrade(db.engine)
            upgrade(db.engine)
            after_scan = {
                column['name']
                for column in inspect(db.engine).get_columns('photos_scan')
            }
            after_summary = {
                column['name']
                for column in inspect(db.engine).get_columns('photos_scan_summary')
            }
            visual_columns = {
                column['name']
                for column in inspect(db.engine).get_columns('multimedia_file')
            }
            job_tables = inspect(db.engine).get_table_names()

        self.assertEqual(scan_columns, after_scan)
        self.assertEqual(summary_columns, after_summary)
        self.assertTrue({
            'visual_phash',
            'visual_dhash',
            'visual_algorithm_version',
            'visual_status',
            'visual_analyzed_at',
            'visual_error',
            'visual_signature',
        }.issubset(visual_columns))
        self.assertIn('multimedia_visual_job', job_tables)


if __name__ == '__main__':
    unittest.main()
