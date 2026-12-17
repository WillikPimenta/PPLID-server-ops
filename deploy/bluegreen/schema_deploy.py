"""Automatic maintenance transaction. Never roll old code over changed schema."""
from copy import deepcopy
import hashlib
from pathlib import Path

from . import processes
from .caddy import build_config
from .store import atomic_json, read_json, utc, digest
from .migration_process import run
from .worker_update import WorkerUpdate


class SchemaDeploy:
    def __init__(self, manager):
        self.manager, self.config = manager, manager.config
        self.path = self.config.directory / 'schema-deploy.json'

    def save(self, value, phase):
        value.update(phase=phase, updatedAt=utc())
        atomic_json(self.path, value)
        from .progress import step
        restored = phase == 'complete' and value.get('rollback')
        status = 'error' if restored else 'success' if phase == 'complete' else 'running'
        message = 'A migração falhou. A versão anterior voltou a atender.' if restored else phase
        step(self.config, value.get('runId'), 'schema_migrations', status, message)

    def discover(self, sha, run_id):
        identity = hashlib.sha256((sha + ':' + run_id).encode()).hexdigest()[:32]
        runtime = self.config.directory / 'migration-operations' / identity
        plan = run(self.manager, sha, runtime, plan_only=True)
        if not plan['migrations']:
            from .progress import step
            step(self.config, run_id, 'schema_migrations', 'skipped', 'Nenhuma migration pendente')
        return plan, runtime

    def maintenance_config(self, value):
        desired = build_config(self.config, value['source']['slots'], value['source']['active'])
        for server in desired['apps']['http']['servers'].values():
            server['routes'] = [{'handle': [{'handler': 'static_response', 'status_code': 503,
                'headers': {'Retry-After': ['30'], 'Content-Type': ['text/plain; charset=utf-8']},
                'body': 'Atualizacao do banco em andamento. Tente novamente em instantes.'}], 'terminal': True}]
        return desired

    def maintain(self, state, value):
        desired = self.maintenance_config(value)
        self.save(value, 'maintenance-requested')
        self.manager.proxy.load(desired)
        state['proxyHash'] = digest(desired)
        state['maintenance'] = {'operation': value['id'], 'since': value['createdAt']}
        self.manager.save(state)
        self.save(value, 'maintenance')

    def execute(self, state, sha, run_id, plan, runtime):
        clusters = self.check_database_consumers(plan, run_id)
        value = read_json(self.path) if self.path.exists() else None
        if value and value['phase'] != 'complete':
            if value['sha'] != sha:
                raise RuntimeError('Unfinished schema transaction targets another release')
        else:
            self.rehearse(sha, run_id, plan, runtime, clusters)
            value = {'id': runtime.name, 'sha': sha, 'runId': run_id, 'runtime': str(runtime),
                     'source': deepcopy(state), 'createdAt': utc(), 'plan': plan,
                     'environment': self.config.environment, 'operator': __import__('getpass').getuser()}
            self.save(value, 'planned')
        return self.resume(state, value)

    def rehearse(self, sha, run_id, plan, runtime, clusters):
        from .migration_rehearsal import settings
        from .progress import step

        trial = runtime / 'rehearsal'
        try:
            cfg = settings(self.config)
            if cfg is None:
                step(self.config, run_id, 'migration_rehearsal', 'skipped', 'Banco de ensaio não configurado')
                return
            if not plan.get('clusterIdentity') or not plan.get('appliedHistory') or None in clusters:
                raise RuntimeError('Missing database identity for isolated rehearsal')
            step(self.config, run_id, 'migration_rehearsal', 'running', 'Executando migrações em banco isolado')
            result = run(self.manager, sha, trial, rehearsal=cfg, expected_plan=plan,
                         excluded_clusters=sorted(clusters))
            if result.get('plan') != plan:
                raise RuntimeError('Rehearsal receipt belongs to another migration plan')
            step(self.config, run_id, 'migration_rehearsal', 'success', 'Migrações validadas em banco isolado')
        except Exception as error:
            message = 'Validação das migrações falhou antes da manutenção. Consulte migration-rehearsal.log.'
            step(self.config, run_id, 'migration_rehearsal', 'error', message)
            log = trial / 'migrations.log'
            if not log.exists():
                trial.mkdir(parents=True, exist_ok=True)
                log.write_text(str(error) + '\n', encoding='utf-8')
            raise RuntimeError(message) from error
        finally:
            log = trial / 'migrations.log'
            if run_id and log.exists():
                target = self.config.root / 'logs/runs' / run_id / 'migration-rehearsal.log'
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(log.read_bytes())

    def check_database_consumers(self, plan, run_id):
        """Do not silently quiesce another environment during a scoped deploy."""
        from .config import Config
        from .manager import Manager
        clusters = {plan.get('clusterIdentity')}
        for name in ('MAIN', 'DEV', 'HOM'):
            supplied = getattr(self.config, 'environments', {}).get(name, {})
            if name == self.config.environment or supplied.get('enabled') is not True:
                continue
            peer_path = self.config.base / 'deploy' / name / 'bluegreen/state.json'
            if not peer_path.exists():
                raise RuntimeError('Enabled database consumer has no verifiable deployment contract')
            peer_state = read_json(peer_path)
            if not peer_state.get('active'):
                continue
            peer = Config(self.config.base, self.config.environments, name)
            peer_sha = peer_state['slots'][peer_state['active']]['sha']
            peer_plan, _ = SchemaDeploy(Manager(peer)).discover(peer_sha, run_id + '-scope')
            if peer_plan.get('databaseIdentity') == plan.get('databaseIdentity'):
                raise RuntimeError('Database shared with another active environment; coordinated deployment scope required')
            clusters.add(peer_plan.get('clusterIdentity'))
        return clusters

    def prove_unchanged(self, value, runtime):
        plan = value['plan']
        path, marker = runtime / 'migration.json', runtime / 'process.json'
        if not plan.get('appliedHistory') or not path.exists() or not marker.exists():
            return False
        receipt, process = read_json(path), read_json(marker)
        database = {key: plan[key] for key in ('databaseIdentity', 'databaseBinding', 'clusterIdentity', 'appliedHistory')}
        if (receipt.get('phase') != 'unchanged' or process.get('phase') != 'failed'
                or receipt.get('sha') != value['sha'] or process.get('sha') != value['sha']
                or receipt.get('database') != database or receipt.get('remaining') != plan['migrations']
                or not all(item.get('retrySafe') for item in plan['migrations'])):
            return False
        verified = run(self.manager, value['sha'], runtime / 'rollback-check', plan_only=True)
        return verified == plan

    def resume(self, state, value, *, recovery=False):
        sha = value['sha']
        self.manager.contract(self.config.release(sha), sha)
        runtime = Path(value['runtime']).resolve()
        if not runtime.is_relative_to((self.config.directory / 'migration-operations').resolve()):
            raise ValueError('Schema transaction runtime outside the environment')
        worker = WorkerUpdate(self.manager)
        try:
            if value['phase'] == 'planned':
                worker.rotate(sha, value['runId'], drain_only=True,
                              interrupt=getattr(self.config, 'interrupt_after_timeout', False))
                self.save(value, 'workers-stopped')
            if value['phase'] in ('workers-stopped', 'maintenance-requested'):
                self.maintain(state, value)
            if value['phase'] == 'maintenance':
                # No new public request reaches these instances. Their stop
                # handlers drain in-flight requests and close Django sessions.
                for slot in value['source']['slots'].values():
                    self.manager.reconcile_slot_process(slot)
                    if slot.get('process'):
                        processes.stop(slot['process'], Path(slot['stopFile']),
                                       self.config.timeouts['drainSeconds'] + self.config.timeouts['stopSeconds'])
                    processes.assert_free(slot['backendPort'])
                    processes.assert_free(slot['frontendPort'])
                self.save(value, 'web-stopped')
            if value['phase'] in ('web-stopped', 'migrating'):
                self.save(value, 'migrating')
                try:
                    run(self.manager, sha, value['runtime'])
                except Exception:
                    if not self.prove_unchanged(value, runtime):
                        raise
                    old = value['source']['slots'][value['source']['active']]
                    value['rollback'] = {'webSha': old['sha'], 'workerSha': worker.drained_source(sha, value['runId'])}
                self.save(value, 'migrated')
            state = self.finish_switch(state, value, worker)
            if value.get('rollback') and not recovery:
                raise RuntimeError('Migration failed; the previous release is serving again')
            return state
        except Exception as error:
            if value.get('phase') == 'complete':
                raise  # The attempt failed and the verified previous release is already live.
            if value.get('phase') == 'publishing':
                # Do not expose a partially verified publication after an
                # acknowledgement/health/junction error. Keep the same target
                # and phase so recovery reuses its processes.
                state['maintenance'] = {'operation': value['id'], 'since': value['createdAt']}
                try:
                    desired = self.maintenance_config(value)
                    self.manager.proxy.load(desired)
                    state['proxyHash'] = digest(desired)
                except Exception:
                    state['maintenance']['unconfirmed'] = True
            value['lastError'] = type(error).__name__ + ': schema deployment requires recovery'
            atomic_json(self.path, value)
            state['lastError'] = value['lastError']
            self.manager.save(state, 'recovery-required')
            from .progress import step
            step(self.config, value.get('runId'), 'schema_migrations', 'error', value['lastError'])
            raise
        finally:
            if value.get('runId'):
                log = runtime / 'migrations.log'
                if log.exists():
                    target = self.config.root / 'logs/runs' / value['runId'] / 'migrations.log'
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_bytes(log.read_bytes())

    def finish_switch(self, state, value, worker):
        rollback = value.get('rollback') or {}
        sha = rollback.get('webSha', value['sha'])
        if value['phase'] == 'migrated':
            source = value['source']
            same = source['slots'][source['active']]['sha'] == sha
            name = source['active'] if same else ('B' if source['active'] == 'A' else 'A')
            state.update(slots={}, active=None, previous=None, candidate=None, intent=None)
            state.pop('trafficHash', None)
            self.manager.save(state, 'starting')
            value['targetSlot'] = name
            self.save(value, 'starting')
        if value['phase'] == 'starting':
            name = value['targetSlot']
            slot = state['slots'].get(name)
            if slot:
                self.manager.reconcile_slot_process(slot)
                if not slot.get('process') or not processes.owned(slot['process']):
                    raise RuntimeError('Target web startup uncertain; preserve schema maintenance')
            else:
                slot = self.manager.start_slot(state, name, sha)
            self.manager.wait_ready(slot)
            self.save(value, 'web-ready')
        if value['phase'] == 'web-ready':
            if not rollback:
                self.manager.update_workers(state, sha, value['runId'])
            elif rollback.get('workerSha'):
                worker.retarget_drained(value['sha'], rollback['workerSha'], value['runId'])
                self.manager.update_workers(state, rollback['workerSha'], value['runId'])
            self.save(value, 'workers-ready')
        if value['phase'] in ('workers-ready', 'publishing'):
            name = value['targetSlot']
            slot = state['slots'][name]
            self.manager.wait_ready(slot)
            self.save(value, 'publishing')
            traffic = {'allowed': [slot['instanceId']]}
            atomic_json(self.config.directory / 'traffic.json', traffic)
            desired = build_config(self.config, state['slots'], name)
            self.manager.proxy.load(desired)
            state.update(active=name, candidate=None, previous=None, proxyHash=digest(desired),
                         trafficHash=digest(traffic), lastGoodSha=sha, lastError=None, recoveryError=None)
            state.pop('maintenance', None)
            self.manager.save(state, 'idle')
            self.manager.healthy(slot, public=True)
            self.manager.sync_legacy(state)
            self.save(value, 'complete')
        return state
