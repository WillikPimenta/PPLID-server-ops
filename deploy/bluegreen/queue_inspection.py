"""Run with the selected release Python, never with a developer database."""
from contextlib import contextmanager
import json
import os
from pathlib import Path
import sys


class QueueProbe:
    def __init__(self):
        self.held = set()

    def observe(self, lane, after):
        from datetime import datetime
        from apps.common.models import BotDbSyncJob
        entry = BotDbSyncJob.objects.filter(lane=lane, started_at__gt=datetime.fromisoformat(after)).order_by('-started_at').values('pk', 'status', 'started_at').first()
        if entry:
            return {'state': 'observed', 'job': entry}
        pending = BotDbSyncJob.objects.filter(lane=lane, status='pending').exists()
        return {'state': 'not_observed' if pending else 'no_pending'}

    @contextmanager
    def probe(self, lane, execution):
        from django.db import connection, transaction
        from django.utils import timezone
        from apps.common import bot_db_sync_queue as queue
        from apps.common.bot_db_sync_lanes import LANES
        from apps.common.bot_db_sync_gate import _slot_lock_key
        from apps.common.bot_db_sync_runtime import BOUNDS
        from apps.common.sync_resources import _LANE_RESOURCE_KEYS
        from apps.common.models import BotDbSyncJob, BotDbSyncLockLease
        if connection.vendor != 'postgresql' or lane not in LANES:
            yield {'idle': False, 'evidence': ['Lane ou banco sem contrato compativel']}
            return
        if execution and (not execution.get('jobId') or execution.get('attempt') is None):
            yield {'idle': False, 'evidence': ['Tentativa de negocio sem correlacao']}
            return
        borrowed = lane in self.held
        if not borrowed and not queue.acquire_drain_process_lock(lane):
            yield {'idle': False, 'evidence': ['Trava da lane ocupada']}
            return
        self.held.add(lane)
        try:
            with transaction.atomic():
                with connection.cursor() as cursor:
                    cursor.execute("SET LOCAL lock_timeout = '500ms'")
                    cursor.execute("SET LOCAL statement_timeout = '1500ms'")
                    maximum = max(limit[1] for key, limit in BOUNDS.items() if key.endswith('_concurrency'))
                    if not 1 <= maximum <= 256:
                        raise ValueError('Unsupported queue concurrency contract')
                    try:
                        keys = [_slot_lock_key(lane, slot) for slot in range(maximum)]
                    except KeyError:
                        # Some releases introduced quality via the existing
                        # resource gate before adding it to the legacy slot map.
                        keys = []
                    if lane in _LANE_RESOURCE_KEYS:
                        keys.append(_LANE_RESOURCE_KEYS[lane])
                    if not keys:
                        yield {'idle': False, 'evidence': ['Lane sem contrato conhecido de exclusividade PostgreSQL']}
                        return
                    cursor.execute('SELECT bool_and(pg_try_advisory_xact_lock(key)) FROM unnest(%s::bigint[]) AS keys(key)', [keys])
                    if not cursor.fetchone()[0]:
                        yield {'idle': False, 'evidence': ['Exclusividade PostgreSQL da lane ocupada']}
                        return
                leases = list(BotDbSyncLockLease.objects.select_for_update(nowait=True).filter(lane__in=[lane, lane + ':0']))
                # Parallel slots are all owners, including a stale lease: this
                # screen never steals a business lease using heartbeat alone.
                leases += list(BotDbSyncLockLease.objects.select_for_update(nowait=True).filter(lane__startswith=lane + ':').exclude(lane=lane + ':0'))
                running = list(BotDbSyncJob.objects.select_for_update(nowait=True).filter(lane=lane, status='running').values_list('pk', flat=True))
                if leases or running:
                    yield {'idle': False, 'evidence': ['Posse ou job em execucao no PostgreSQL']}
                    return
                if execution:
                    job = BotDbSyncJob.objects.select_for_update(nowait=True).filter(pk=execution['jobId']).first()
                    if not job or job.lane != lane or job.attempts != execution['attempt']:
                        yield {'idle': False, 'evidence': ['Job ou tentativa mudou; preservar registro']}
                        return
                pending = BotDbSyncJob.objects.filter(lane=lane, status='pending').count()
                latest = BotDbSyncJob.objects.filter(lane=lane).order_by('-started_at').values('id', 'status', 'started_at', 'finished_at').first()
                yield {'idle': True, 'evidence': ['Trava exclusiva; nenhuma posse ou execucao no PostgreSQL'],
                       'queue': {'pending': pending, 'latest': latest, 'sampledAt': timezone.now().isoformat()}}
        finally:
            if not borrowed:
                self.held.remove(lane)
                queue.release_drain_process_lock(lane)


def main(spec):
    ops = Path(__file__).resolve().parents[2]
    sys.path.insert(0, str(ops))
    from deploy.bluegreen.slot_worker import load_environment
    from deploy.bluegreen.worker_control import controller
    from deploy.bluegreen.orphan_records import execute
    release, runtime = Path(spec['release']), Path(spec['runtime'])
    backend = release / 'backend'
    load_environment(backend, runtime, worker_control=spec['control'], environment=spec['environment'])
    sys.path[:0] = [str(backend), str(release / 'automacoes')]
    os.environ['DJANGO_SETTINGS_MODULE'] = 'config.settings'
    # New connections, including those opened during setup, are bounded.
    os.environ['PGOPTIONS'] = '-c lock_timeout=500 -c statement_timeout=1500'
    import django
    django.setup()
    from django.db import connections
    try:
        control = controller(release, spec['control'])
        if spec.get('interruptCommand'):
            from deploy.bluegreen.unit_evidence import containment
            from deploy.bluegreen.store import atomic_json, read_json
            result = {'outcomes': []}
            from deploy.bluegreen.worker_control import verify_stopped
            verify_stopped(spec['stoppedRecord'])
            with control.lock():
                for path in (control.root / 'recovery/interruptions').glob('*.json'):
                    event = read_json(path)
                    if event.get('commandId') != spec['interruptCommand'] or event.get('phase') == 'reconciled':
                        continue
                    generation = (event.get('unit') or event.get('record') or {}).get('instanceId')
                    if generation != spec['stoppedRecord']['instanceId']:
                        raise ValueError('Interruption generation differs from shutdown proof')
                    for execution in event.get('executions', []):
                        from apps.common.bot_db_sync_queue import recover_interrupted_attempt
                        if execution.get('instanceId') != spec['stoppedRecord']['instanceId']:
                            raise ValueError('Business execution belongs to another generation')
                        meta = execution.get('execution') or {}
                        if not meta.get('jobId') or meta.get('attempt') is None or not meta.get('lane'):
                            raise ValueError('Interrupted business attempt has no correlation')
                        result['outcomes'].append(recover_interrupted_attempt(job_id=meta['jobId'],
                            attempt=meta['attempt'], lane=meta['lane'], identity=execution['owner'],
                            operation_id=spec['interruptCommand']))
                    event['phase'] = 'reconciled'
                    atomic_json(path, event)
        else:
            result = execute(control, QueueProbe(), environment=spec['environment'],
                             operator=spec['operator'], body=spec.get('body'))
        Path(spec['result']).write_text(json.dumps(result, default=str), encoding='utf-8')
    finally:
        connections.close_all()


if __name__ == '__main__':
    main(json.loads(Path(sys.argv[1]).read_text(encoding='utf-8')))
