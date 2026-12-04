"""Per-record recovery; caller owns the environment lock. Never cancels jobs."""
import base64
import json
import re
from pathlib import Path

from .store import atomic_json, read_json, utc
from .unit_evidence import containment, fingerprint, record_id


def inspect_record(control, path, queue):
    if path.is_symlink() or path.resolve().parent != control.units.resolve():
        raise ValueError('Registro fora do diretorio de unidades')
    raw = path.read_bytes()
    unit = json.loads(raw)
    state = control.read()
    if path.stem != unit.get('token') or not re.fullmatch('[0-9a-f]{32}', path.stem):
        raise ValueError('Registro malformado')
    kind = unit.get('kind', '')
    execution = unit.get('execution') or {}
    lane = kind.partition(':')[2] if kind.startswith('db-sync-lane:') else execution.get('lane')
    revision = raw + json.dumps([state['instanceId'], state.get('drainingInstances', [])], sort_keys=True).encode()
    result = {'recordId': record_id(path.stem), 'fingerprint': fingerprint(revision), 'kind': kind,
              'generation': unit.get('instanceId'), 'lane': lane,
              'pid': (unit.get('child') or unit.get('owner') or {}).get('pid'),
              'created': (unit.get('child') or unit.get('owner') or {}).get('created'),
              'classification': 'suspect', 'evidence': []}
    if unit.get('instanceId') not in [state['instanceId'], *state.get('drainingInstances', [])]:
        result['evidence'] = ['Geracao desconhecida']
        return result, raw
    try:
        finished, evidence = containment(control, unit)
        result['evidence'] = evidence
        if finished is False:
            result['classification'] = 'active'
        elif finished:
            with queue.probe(lane, execution) as sample:
                result['evidence'].extend(sample['evidence'])
                if sample['idle']:
                    result['classification'] = 'confirmed'
                result['queue'] = sample.get('queue')
    except Exception as error:
        result['evidence'].append(str(error) if isinstance(error, (ValueError, RuntimeError))
                                  else type(error).__name__ + ': prova ausente, inacessivel ou consulta indisponivel')
    return result, raw


def execute(control, queue, *, environment, operator, body=None):
    body = body or {}
    action_id = body.get('commandId')
    if body:
        if not operator or not re.fullmatch('[0-9a-f]{32}', action_id or ''):
            raise ValueError('Operador e identidade da operacao obrigatorios')
        if not re.fullmatch('[0-9a-f]{64}', body.get('recordId', '')) or not re.fullmatch('[0-9a-f]{64}', body.get('fingerprint', '')):
            raise ValueError('Registro ou impressao digital invalida')
    receipts = control.root / 'recovery/actions'
    receipt = receipts / (str(action_id) + '.json')
    with control.lock():
        if body and receipt.exists():
            old = read_json(receipt)
            if any(old.get(key) != value for key, value in (
                    ('environment', environment), ('operator', operator), ('recordId', body['recordId']),
                    ('fingerprint', body['fingerprint']))):
                raise ValueError('Identidade de operacao reutilizada com parametros diferentes')
            if old['result'] in ('archived', 'already_archived'):
                return public_receipt(old)
        rows = []
        for path in sorted(control.units.glob('*.json')):
            if body and record_id(path.stem) != body['recordId']:
                continue
            try:
                unit = json.loads(path.read_bytes())
                if not (unit.get('kind', '').startswith('db-sync-lane:') or unit.get('kind') == 'db-sync-job'):
                    continue
                if body:
                    # Hold lane lock across classification AND unlink. Reentrant
                    # queue probes below borrow this helper-owned handle only.
                    lane = unit['kind'].partition(':')[2] if ':' in unit['kind'] else (unit.get('execution') or {}).get('lane')
                    with queue.probe(lane, unit.get('execution') or {}) as protected:
                        row, raw = inspect_record(control, path, queue)
                        evidence = {'environment': environment, 'operator': operator, 'at': utc(),
                                    'commandId': action_id,
                                    'recordId': body['recordId'], 'fingerprint': body['fingerprint'],
                                    'lane': lane, 'evidence': row['evidence'], 'result': 'refused'}
                        if row['fingerprint'] != body['fingerprint']:
                            evidence['evidence'].append('Registro mudou desde a consulta')
                        elif row['classification'] == 'confirmed' and protected['idle']:
                            archive = control.root / 'recovery' / (path.stem + '.json')
                            payload = {**evidence, 'result': 'prepared', 'unit': unit,
                                       'originalBase64': base64.b64encode(raw).decode(),
                                       'originalSha256': fingerprint(raw)}
                            # Persist the observed empty Job Object as durable
                            # containment proof for nested units, even if the
                            # launch watcher has not written its receipt yet.
                            if unit.get('accountingReady') and unit.get('jobName') == 'Local\\PPLID-worker-' + unit['token']:
                                payload['unit'] = {**unit, 'completion': unit.get('completion') or {
                                    'reason': 'job-object-empty', 'at': __import__('time').time()}}
                            if archive.exists():
                                saved = read_json(archive)
                                if saved.get('unit') != unit and saved.get('originalSha256') != fingerprint(raw):
                                    raise ValueError('Arquivo de recuperacao conflitante')
                            receipts.mkdir(parents=True, exist_ok=True)
                            atomic_json(receipt, payload)
                            if not archive.exists():
                                atomic_json(archive, payload)
                            if path.read_bytes() != raw:
                                raise ValueError('Registro alterado durante a recuperacao')
                            path.unlink()
                            evidence['result'] = 'archived'
                        receipts.mkdir(parents=True, exist_ok=True)
                        atomic_json(receipt, evidence)
                        return public_receipt(evidence)
                row, _ = inspect_record(control, path, queue)
                rows.append({**row, 'environment': environment})
            except FileNotFoundError:
                continue
        if body:
            # Another operation may have archived this exact immutable record.
            for path in (control.root / 'recovery').glob('*.json'):
                saved = read_json(path)
                if saved.get('recordId') == body['recordId'] and saved.get('fingerprint') == body['fingerprint']:
                    evidence = {'environment': environment, 'operator': operator, 'at': utc(),
                                'recordId': body['recordId'], 'fingerprint': body['fingerprint'],
                                'result': 'already_archived', 'evidence': ['Registro ja arquivado'],
                                'originCommandId': saved.get('commandId')}
                    receipts.mkdir(parents=True, exist_ok=True)
                    atomic_json(receipt, evidence)
                    return public_receipt(evidence)
            raise ValueError('Registro nao encontrado; atualizar consulta')
        archived = []
        for path in sorted(receipts.glob('*.json'), key=lambda p: p.stat().st_mtime, reverse=True)[:20]:
            item = read_json(path)
            if item.get('result') == 'archived':
                public = public_receipt(item)
                if item.get('lane') and hasattr(queue, 'observe'):
                    try:
                        public['resumption'] = queue.observe(item['lane'], item['at'])
                    except Exception:
                        public['resumption'] = {'state': 'unavailable'}
                archived.append(public)
        return {'records': rows, 'archived': archived}


def public_receipt(value):
    return {key: value.get(key) for key in ('environment', 'recordId', 'result', 'at', 'lane', 'evidence')}
