"""Run only with the application's disposable SQLite test settings."""
import tempfile
import pytest
from pathlib import Path
from unittest.mock import Mock, patch

from django.test import TestCase
from django.conf import settings
if not settings.configured or settings.SETTINGS_MODULE != 'config.settings_supervisor_tests':
    pytest.skip('Requires explicit disposable application test settings', allow_module_level=True)
from apps.common.models import BotDbSyncJob, BotDbSyncLockLease, BotDbSyncRecovery
from deploy.bluegreen.cancel_queue import cancel_existing_jobs
from deploy.bluegreen.store import read_json, atomic_json


class CancelQueueTests(TestCase):
    def test_missing_owner_path_does_not_default_to_current_backend_directory(self):
        with tempfile.TemporaryDirectory() as directory:
            job = BotDbSyncJob.objects.create(domain='produtividade', status='pending')
            BotDbSyncLockLease.objects.create(lane='high', owner_metadata={})
            result = cancel_existing_jobs(Path(directory) / 'manifest.json', Path.cwd(),
                                          read=read_json, write=atomic_json)
            job.refresh_from_db()
            assert result['biBlocked'] and job.status == 'pending'

    def test_repeat_does_not_cancel_jobs_created_after_snapshot(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            first = BotDbSyncJob.objects.create(domain='produtividade', status='pending')
            result = cancel_existing_jobs(root / 'manifest.json', root, read=read_json, write=atomic_json)
            assert result == {'biCancelled': 1, 'biInterrupted': 0, 'biBlocked': 0}
            later = BotDbSyncJob.objects.create(domain='produtividade', status='pending')
            cancel_existing_jobs(root / 'manifest.json', root, read=read_json, write=atomic_json)
            first.refresh_from_db()
            later.refresh_from_db()
            assert first.status == 'skipped' and later.status == 'pending'

    def test_foreign_active_owner_blocks_shared_database_cancellation(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            job = BotDbSyncJob.objects.create(domain='produtividade', status='pending')
            BotDbSyncLockLease.objects.create(lane='high', owner_metadata={'backend_path': str(root.parent / 'foreign')})
            result = cancel_existing_jobs(root / 'manifest.json', root, read=read_json, write=atomic_json)
            job.refresh_from_db()
            assert result['biBlocked'] and job.status == 'pending'

    def test_parallel_worker_refusal_is_preserved_and_audited(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            job = BotDbSyncJob.objects.create(domain='produtividade', status='running')
            BotDbSyncLockLease.objects.create(lane='high', process_pid=123, owner_metadata={
                'backend_path': str(root / 'release/backend'), 'job_id': job.pk, 'worker_concurrency': 2,
                'process_started': 1})
            process = Mock()
            process.pid = 123
            process.create_time.return_value = 1
            with patch('apps.common.bi_sync_monitor._process', return_value=process):
                result = cancel_existing_jobs(root / 'manifest.json', root, read=read_json, write=atomic_json)
            process.terminate.assert_not_called()
            job.refresh_from_db()
            assert result['biBlocked'] and job.status == 'running'
            assert BotDbSyncRecovery.objects.get().outcome == 'failed'

    def test_reused_pid_is_not_signalled_even_with_legacy_timestamp_tolerance(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            job = BotDbSyncJob.objects.create(domain='produtividade', status='running')
            BotDbSyncLockLease.objects.create(lane='high', process_pid=123, owner_metadata={
                'backend_path': str(root / 'release/backend'), 'job_id': job.pk,
                'process_started': 100.0, 'worker_concurrency': 1})
            process = Mock()
            process.pid = 123
            process.create_time.return_value = 100.001
            with patch('apps.common.bi_sync_monitor._process', return_value=process):
                result = cancel_existing_jobs(root / 'manifest.json', root, read=read_json, write=atomic_json)
            process.terminate.assert_not_called()
            assert result['biBlocked'] == 1
