from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys
import subprocess
import time
import re

from .config import Config
from .manager import Manager
from .build_process import run_build
from .store import atomic_json, environment_lock, utc, read_json


def _pipeline(config, manager, sha, run_id, *, build_only=False):
    """Keep ONE Python-owned named mutex over build, validation and promotion."""
    if not sha:
        raise ValueError("A target SHA is required")
    config.release(sha)
    state = manager.read(missing=True) if build_only else manager.read()
    if not state.get("active") and not build_only:
        raise RuntimeError("Initial prepare/activate must be completed before automatic deployment")
    full = subprocess.check_output(["git", "-C", str(config.root / "mirror"), "rev-parse", "--verify", sha + "^{commit}"],
                                   text=True, creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0).strip()
    if len(full) != 40 or not full.startswith(sha):
        raise ValueError("Target commit is not present in the environment mirror")
    def built_result(*, reused):
        release = config.release(sha)
        if manager.contract(release, sha) != full:
            raise RuntimeError('Built artifact does not identify the requested full commit')
        return {'built': True, 'reused': reused, 'sha': sha, 'shaFull': full,
                'release': str(release), 'metadata': read_json(release / 'meta.json')}
    # Rebuilding a running directory could change imports underneath its process.
    if any(s["shaFull"] == full for s in state["slots"].values()):
        if build_only:
            return built_result(reused=True)
        return manager.promote(sha, run_id)
    background_path = config.directory / 'background.json'
    if background_path.exists():
        try:
            background = read_json(background_path)
            background_sha = background['sha']
            pinned = config.release(background_sha)
            if Path(background['release']).resolve() != pinned.resolve():
                raise ValueError('Background release path does not match its SHA')
            if background.get('environment') != config.environment:
                raise ValueError('Background environment mismatch')
            metadata = read_json(pinned / 'meta.json')
            pinned_full = metadata['shaFull']
            if not re.fullmatch('[0-9a-f]{40}', pinned_full) or not pinned_full.startswith(background_sha):
                raise ValueError('Background release full SHA is inconsistent')
        except (OSError, ValueError, KeyError, TypeError) as error:
            raise RuntimeError('Independent supervisor pin is ambiguous; no build started') from error
        # Even a stopped generation remains pinned until an explicit rotation.
        # Reuse a validated immutable artifact; never bootstrap/rebuild it.
        if pinned.resolve() == config.release(sha).resolve() or pinned_full == full:
            try:
                if build_only:
                    return built_result(reused=True)
                manager.contract(config.release(sha), sha)
            except Exception as error:
                raise RuntimeError(f'Independent supervisor pins this release; rebuild refused: {error}') from error
            return manager.promote(sha, run_id)
    if os.environ.get("PPLID_RESUME_INCOMPLETE_RELEASE") == "1":
        if not build_only:
            raise RuntimeError("Incomplete build resume is restricted to the build action")
        from .resume import validate_resume
        validate_resume(config.release(sha), full, config.directory / 'builds' / (sha + '.json'))
    manager.resources()
    run_id = run_id or "bg-" + str(int(time.time()))
    script = Path(__file__).parents[1] / "bluegreen_prepare.ps1"
    log = config.root / "logs/runs" / run_id / "bluegreen-prepare.log"
    log.parent.mkdir(parents=True, exist_ok=True)
    started = time.monotonic()
    started_at = utc()
    error = None
    result_state = None
    try:
        environment = dict(os.environ)
        if not getattr(config, 'machine_path', None):
            raise RuntimeError('Build requires an explicit loaded machine configuration')
        environment['OPS_MACHINE_CONFIG'] = str(config.machine_path)
        environment['VITE_APP_VERSION'] = sha
        # Build with destination configuration. A dist compiled in DEV may
        # embed DEV API URLs and must not be blindly reused in HOM/MAIN.
        environment.pop("PPLID_PROMOTE_SOURCE", None)
        with log.open("ab") as stream:
            def check_build():
                manager.cancelled()
                manager.resources()
            result = run_build(["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(script),
                                     "-Environment", config.environment, "-TargetSha", sha, "-TargetShaFull", full, "-RunId", run_id],
                                    stdout=stream, env=environment,
                                    timeout=config.timeouts["commandSeconds"],
                                    receipt=config.directory / 'builds' / (sha + '.json'),
                                    release=config.release(sha), sha_full=full, check_alive=check_build)
        if result.returncode:
            raise RuntimeError(f"Build/validation failed; active version preserved. See {log}")
        if build_only:
            return built_result(reused=False)
        result_state = manager.promote(sha, run_id)
        return result_state
    except Exception as failure:
        error = str(failure)
        raise


def pipeline(config, manager, sha, run_id, *, build_only=False):
    """Finalize every attempt, including artifact reuse and preflight failures."""
    started, started_at = time.monotonic(), utc()
    run_id = run_id or 'bg-' + __import__('uuid').uuid4().hex
    if not re.fullmatch(r'[A-Za-z0-9_-]{1,100}', run_id):
        raise ValueError('Invalid run ID')
    log_directory = config.root / 'logs/runs' / run_id
    log_directory.mkdir(parents=True, exist_ok=True)
    failure = None
    from_sha = None
    try:
        from .processes import identity
        attempt_path = config.root / 'deploy-state.json'
        attempt = read_json(attempt_path) if attempt_path.exists() else {}
        attempt.update(status='building' if build_only else 'promoting', attemptRunning=True, executor=identity(os.getpid()),
                       runId=run_id, targetSha=sha, startedAt=started_at)
        atomic_json(attempt_path, attempt)
        source = manager.read(missing=True) if build_only else manager.read()
        if source.get('active'):
            slot = source['slots'][source['active']]
            from_sha = slot.get('sha') or slot.get('shaFull')
        return _pipeline(config, manager, sha, run_id, build_only=build_only)
    except BaseException as error:
        failure = error
        raise
    finally:
        finished = utc()
        message = str(failure) if failure else None
        result = 'timeout' if isinstance(failure, (TimeoutError, subprocess.TimeoutExpired)) else 'cancelled' if isinstance(failure, KeyboardInterrupt) else 'failed' if failure else 'success'
        atomic_json(log_directory / 'run-summary.json', {
            'environment': config.environment, 'runId': run_id, 'toSha': sha, 'fromSha': from_sha,
            'result': result, 'startedAt': started_at, 'finishedAt': finished,
            'durationSec': round(time.monotonic() - started, 3), 'lastError': message,
            'trigger': 'blue-green-build' if build_only else 'blue-green'})
        path = config.root / 'deploy-state.json'
        legacy = read_json(path) if path.exists() else {}
        legacy.update(status='failed' if failure else 'idle', targetSha=sha, runId=run_id,
                      lastError=message, finishedAt=finished, attemptResult=result, attemptRunning=False)
        atomic_json(path, legacy)
        steps_path = log_directory / 'steps.json'
        if steps_path.exists():
            steps = json.loads(steps_path.read_text(encoding='utf-8-sig'))
            for step in steps:
                if step.get('status') == 'running':
                    step.update(status='error' if failure else 'success', finishedAt=finished)
                elif not build_only and step.get('status') == 'pending':
                    step.update(status='skipped', finishedAt=finished)
            atomic_json(steps_path, steps)


def main():
    parser = argparse.ArgumentParser(description="Opt-in blue-green operations; never installs services")
    parser.add_argument("action", choices=("build", "prepare", "activate", "pipeline", "promote", "rollback", "recover", "status", "cancel", "shutdown", "workers-start", "workers-stop", "workers-update", "workers-reconcile", "supervisor-action", "notes-retry"))
    parser.add_argument("--machine-config", type=Path, default=os.environ.get("OPS_MACHINE_CONFIG"))
    parser.add_argument("--environment", choices=("MAIN", "DEV", "HOM"), required=True)
    parser.add_argument("--sha", default="")
    parser.add_argument("--run-id", default="")
    parser.add_argument('--operation', choices=('start', 'restart', 'cancel-all'))
    parser.add_argument('--command-id', default='')
    parser.add_argument('--expected-instance', default='')
    parser.add_argument('--requested-at', default='')
    parser.add_argument('--drain-timeout', type=int)
    parser.add_argument('--interrupt-after-timeout', action='store_true')
    args = parser.parse_args()
    try:
        if args.action == 'workers-reconcile' and args.environment not in ('DEV', 'HOM'):
            raise ValueError('Worker reconciliation is restricted to DEV/HOM')
        if not args.machine_config:
            raise ValueError("Pass an explicit --machine-config (or OPS_MACHINE_CONFIG)")
        config = Config.load(Path(args.machine_config), args.environment)
        config.interrupt_after_timeout = args.interrupt_after_timeout
        if args.drain_timeout is not None:
            if not 1 <= args.drain_timeout <= 3600:
                raise ValueError('Drain timeout must be between 1 and 3600 seconds')
            if args.action in ('pipeline', 'promote', 'workers-update'):
                config.timeouts['commandSeconds'] = args.drain_timeout
        if args.run_id and not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", args.run_id):
            raise ValueError("Invalid run ID")
        manager = Manager(config)
        if args.action == "status":
            result = manager.read(missing=True)
            from .worker_update import summary
            update_path = config.directory / 'worker-update.json'
            if update_path.exists():
                result['workerUpdate'] = summary(read_json(update_path))
            result['databaseConnectionBudget'] = config.connection_budget
            if args.environment in ('DEV', 'HOM'):
                from .worker_diagnostics import public_snapshot
                result['workerDrain'] = public_snapshot(config.directory)
        elif args.action == "cancel":
            # Cooperative request intentionally does not acquire the mutex
            # currently held by the deploy. Never taskkill a process tree.
            atomic_json(config.root / "cancel-requested.json", {"runId": args.run_id, "at": utc()})
            result = {"cancelRequested": True}
        else:
            with environment_lock(args.environment, config.root):
                if args.action == "build":
                    result = pipeline(config, manager, args.sha, args.run_id, build_only=True)
                elif args.action == "prepare":
                    result = manager.prepare(args.sha)
                elif args.action == "activate":
                    result = manager.activate()
                elif args.action == 'notes-retry':
                    result = manager.publish_portal_notes(strict=True)
                    receipt = read_json(config.root / 'portal-release.json')
                    if receipt.get('phase') != 'published':
                        raise RuntimeError('deploy concluído, notas pendentes')
                elif args.action == "promote":
                    result = manager.promote(args.sha, args.run_id)
                elif args.action == "pipeline":
                    result = pipeline(config, manager, args.sha, args.run_id)
                elif args.action == "rollback":
                    result = manager.rollback(args.sha)
                elif args.action == "shutdown":
                    result = manager.shutdown()
                elif args.action == "workers-start":
                    result = manager.workers_start(args.sha)
                elif args.action == "workers-stop":
                    result = manager.workers_stop()
                elif args.action == 'workers-update':
                    from .worker_update import WorkerUpdate
                    if not re.fullmatch('[0-9a-f]{32}', args.command_id):
                        raise ValueError('Explicit command ID and bounded drain timeout required')
                    if args.expected_instance:
                        current = read_json(config.directory / 'background.json')
                        transaction = config.directory / 'worker-update.json'
                        saved = read_json(transaction) if transaction.exists() else {}
                        resumed = (saved.get('id') == args.command_id and saved.get('fromInstanceId') == args.expected_instance
                                   and current.get('instanceId') in (saved.get('fromInstanceId'), saved.get('targetInstanceId')))
                        if current.get('instanceId') != args.expected_instance and not resumed:
                            raise RuntimeError('Supervisor generation changed since the operation was requested')
                    manager.contract(config.release(args.sha), args.sha)
                    from .schema_deploy import SchemaDeploy
                    schema_plan, _ = SchemaDeploy(manager).discover(args.sha, args.command_id + '-preflight')
                    if schema_plan['migrations']:
                        raise RuntimeError('Supervisor-only update requires current schema; use the normal pipeline for automatic migrations')
                    result = WorkerUpdate(manager).rotate(args.sha, args.run_id,
                        command_id=args.command_id, interrupt=args.interrupt_after_timeout)
                elif args.action == 'workers-reconcile':
                    from .worker_recovery import reconcile_once
                    result = reconcile_once(manager)
                elif args.action == 'supervisor-action':
                    from .supervisor_actions import advance, queue_adapter, native_adapter
                    result = advance(manager, args.operation, args.command_id,
                                     expected_instance=args.expected_instance or None,
                                     queue_cancel=queue_adapter(config),
                                     native_cancel=native_adapter(config) if args.operation == 'cancel-all' else None,
                                     requested_at=args.requested_at or None)
                else:
                    result = manager.recover()
        print(json.dumps({"ok": True, "state": result}, ensure_ascii=False))
        return 0
    except Exception as error:
        print(json.dumps({"ok": False, "error": str(error)}, ensure_ascii=False))
        return 1


if __name__ == "__main__":
    sys.exit(main())
