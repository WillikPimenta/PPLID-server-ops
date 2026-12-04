"""Read-only, fail-closed execution containment proof shared by operations."""
import hashlib
import json
import re

import psutil

from .worker_protocol import _named_job_active


def fingerprint(raw):
    return hashlib.sha256(raw).hexdigest()


def record_id(token):
    return hashlib.sha256(token.encode()).hexdigest()


def ended(identity):
    if not isinstance(identity, dict) or not identity.get('pid') or not identity.get('created'):
        raise ValueError('Identidade de processo incompleta')
    try:
        return psutil.Process(identity['pid']).create_time() != identity['created']
    except psutil.NoSuchProcess:
        return True


def containment(control, unit):
    """A live launcher is allowed; a live executor or uncertain tree is not."""
    proof = unit
    parent = unit.get('parentToken')
    if parent:
        if not re.fullmatch('[0-9a-f]{32}', parent):
            raise ValueError('Vinculo de contencao invalido')
        path = control.units / (parent + '.json')
        if path.exists():
            proof = json.loads(path.read_bytes())
        else:
            proof = json.loads((control.root / 'recovery' / (parent + '.json')).read_bytes())['unit']
        if (proof.get('token') != parent or proof.get('instanceId') != unit.get('instanceId')
                or proof.get('claimed') != unit.get('owner')):
            raise ValueError('Proprietario nao corresponde ao processo contido')
        if not ended(unit['owner']):
            return False, ['Executor proprietario ainda ativo']
    token = proof.get('token', '')
    if (not re.fullmatch('[0-9a-f]{32}', token) or not proof.get('accountingReady')
            or proof.get('jobName') != 'Local\\PPLID-worker-' + token or not proof.get('child')):
        return None, ['Registro sem prova duravel de contencao']
    for identity in [proof['child'], proof.get('claimed'), *proof.get('descendants', [])]:
        if identity and not ended(identity):
            return False, ['Filho ou descendente ainda ativo']
    count = _named_job_active(proof['jobName'])
    completion = proof.get('completion', {})
    if count == 0 or (count is None and completion.get('reason') == 'job-object-empty'):
        return True, ['Identidades encerradas; contabilidade comprova arvore vazia']
    return (False if count else None), ['Descendentes ativos ou contabilidade indisponivel']
