"""Operator-only queue adapter using the installed application's audited APIs."""
import argparse
from pathlib import Path
import sys


def interrupt_registered_owner(owner):
    """Strengthen legacy timestamp tolerance in this one-shot helper only."""
    from apps.common import bi_sync_monitor as monitor
    original = monitor._process
    def exact_identity(lease):
        process = original(lease)
        created = (lease.owner_metadata or {}).get('process_started')
        if (type(created) not in (int, float) or process.pid != lease.process_pid
                or process.create_time() != created):
            raise ValueError('PID ou criacao nao corresponde ao registro; processo preservado')
        return process
    monitor._process = exact_identity
    try:
        return monitor.interrupt_owner(owner, None)
    finally:
        monitor._process = original


def cancel_existing_jobs(manifest_path, environment_root, *, read, write):
    from apps.common.models import BotDbSyncJob, BotDbSyncLockLease
    from apps.common.bot_db_sync_queue import cancel_pending_job
    root = Path(environment_root).resolve()
    def local_owner(owner):
        metadata = owner.owner_metadata
        backend = metadata.get('backend_path') if isinstance(metadata, dict) else None
        return isinstance(backend, str) and bool(backend.strip()) and Path(backend).resolve().is_relative_to(root)
    if manifest_path.exists():
        manifest = read(manifest_path)
    else:
        owners = list(BotDbSyncLockLease.objects.all())
        # A shared DB with a foreign active owner is not an environment-scoped queue.
        if any(not local_owner(o) for o in owners):
            return {'biCancelled': 0, 'biInterrupted': 0, 'biBlocked': len(owners) or 1}
        manifest = {'pending': list(BotDbSyncJob.objects.filter(status='pending').values_list('pk', flat=True)),
                    'owners': [str(o.owner_token) for o in owners], 'processed': [],
                    'biCancelled': 0, 'biInterrupted': 0, 'biBlocked': 0}
        write(manifest_path, manifest)
    for job_id in manifest['pending']:
        key = 'job:' + str(job_id)
        if key in manifest['processed']:
            continue
        job = BotDbSyncJob.objects.filter(pk=job_id).first()
        try:
            if job and job.status == 'pending':
                cancel_pending_job(job_id)
                manifest['biCancelled'] += 1
            elif job and job.status == 'running':
                manifest['biBlocked'] += 1
        except (ValueError, LookupError):
            manifest['biBlocked'] += 1
        manifest['processed'].append(key)
        write(manifest_path, manifest)
    for owner in manifest['owners']:
        key = 'owner:' + owner
        if key in manifest['processed']:
            continue
        lease = BotDbSyncLockLease.objects.filter(owner_token=owner).first()
        try:
            if lease:
                if not local_owner(lease):
                    raise ValueError('Foreign owner')
                interrupt_registered_owner(owner)
                manifest['biInterrupted'] += 1
        except Exception:
            # Existing API refuses shared/parallel workers, missing PID+creation
            # evidence and foreign hosts. Preserve those refusals and DB records.
            manifest['biBlocked'] += 1
        manifest['processed'].append(key)
        write(manifest_path, manifest)
    # Running work without an audited lock owner must never be guessed away.
    unowned = BotDbSyncJob.objects.filter(status='running').count()
    return {k: manifest[k] for k in ('biCancelled', 'biInterrupted')} | {
        'biBlocked': max(manifest['biBlocked'], unowned)}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--spec', type=Path, required=True)
    args = parser.parse_args()
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
    from deploy.bluegreen.store import read_json, atomic_json
    spec = read_json(args.spec)
    backend = Path(spec['release']) / 'backend'
    sys.path.insert(0, str(backend))
    sys.path.insert(0, str(Path(spec['release']) / 'automacoes'))
    from slot_worker import load_environment
    load_environment(backend, args.spec.parent, web_only=True,
                     worker_control=spec['control'], environment=spec['environment'])
    import os
    os.chdir(backend)
    os.environ['DJANGO_SETTINGS_MODULE'] = 'config.settings'
    import django
    django.setup()
    try:
        result = cancel_existing_jobs(Path(spec['manifest']), spec['environmentRoot'],
                                      read=read_json, write=atomic_json)
    except Exception:
        import logging
        logging.exception('Installed queue cancellation API unavailable; records preserved')
        result = {'biCancelled': 0, 'biInterrupted': 0, 'biBlocked': 1}
    atomic_json(Path(spec['result']), result)


if __name__ == '__main__':
    main()
