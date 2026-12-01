"""Read-only projection of blue-green journals for the console."""
import json
import re
from datetime import datetime
from pathlib import Path

PHASE_LABELS = {
    'preparing': 'Preparando a nova versão',
    'starting': 'Iniciando e verificando a candidata',
    'switching': 'Trocando o tráfego para a candidata',
    'observing': 'Observando a saúde da nova versão',
    'draining': 'Aguardando a conclusão das requisições anteriores',
    'recovering': 'Recuperando a publicação',
    'recovery-required': 'Publicação requer recuperação',
    'failed': 'Publicação falhou',
    'idle': 'Publicação concluída',
}
ACTIVE_PHASES = frozenset({'preparing', 'starting', 'switching', 'observing', 'draining', 'recovering'})


def read_json(path):
    try:
        value = Path(path).read_text(encoding='utf-8-sig')
        data = json.loads(value)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def valid_run(run_id):
    return bool(re.fullmatch(r'[A-Za-z0-9_.-]{1,128}', run_id or '')) and run_id not in ('.', '..')


def runtime_state(base_dir, env_name):
    return read_json(Path(base_dir) / 'deploy' / env_name / 'bluegreen/state.json')


def overlay_state(base_dir, env_name, legacy):
    """The runtime remains authoritative while legacy status lags promotion."""
    state = runtime_state(base_dir, env_name)
    if state.get('phase') not in ACTIVE_PHASES or not valid_run(state.get('runId')):
        return legacy
    # A subsequent promotion retires its previous warm slot before assigning
    # the new runId to the runtime journal. Keep the pipeline's current run.
    if (state['phase'] == 'draining' and legacy.get('status') in ('building', 'validating', 'promoting')
            and valid_run(legacy.get('runId')) and legacy['runId'] != state['runId']):
        return {**legacy, 'status': 'promoting', 'finishedAt': None, 'runtimePhase': 'draining'}
    slots = state.get('slots') or {}
    candidate = slots.get(state.get('candidate')) or {}
    if state['phase'] in ('switching', 'observing') and not candidate:
        candidate = slots.get(state.get('active')) or {}
    events = run_events(base_dir, env_name, state['runId'])
    return {**legacy, 'status': 'promoting', 'runId': state['runId'],
            'targetSha': candidate.get('sha') or legacy.get('targetSha'),
            'startedAt': events[0].get('at') if events else legacy.get('startedAt'),
            'finishedAt': None, 'runtimePhase': state['phase']}


def run_events(base_dir, env_name, run_id):
    if not valid_run(run_id):
        return []
    path = Path(base_dir) / 'deploy' / env_name / 'bluegreen/events.jsonl'
    try:
        # Bound the read; partial trailing writes and older runs are harmless.
        with path.open('rb') as stream:
            stream.seek(0, 2)
            start = max(0, stream.tell() - 512 * 1024)
            stream.seek(start)
            lines = stream.read().decode('utf-8', errors='replace').splitlines()
        if start:
            lines = lines[1:]
    except OSError:
        return []
    events = []
    for line in lines:
        try:
            event = json.loads(line)
            if event.get('runId') == run_id:
                events.append(event)
        except (ValueError, AttributeError):
            continue
    return events


def event_lines(base_dir, env_name, run_id):
    lines = []
    for event in run_events(base_dir, env_name, run_id):
        try:
            timestamp = datetime.fromisoformat(event['at']).astimezone().strftime('%Y-%m-%d %H:%M:%S')
        except (ValueError, TypeError, KeyError):
            continue
        phase = event.get('phase', '')
        text = PHASE_LABELS.get(phase, phase)
        if event.get('error'):
            text += ': ' + str(event['error'])
        lines.append(f"[{timestamp}] [{'ERROR' if event.get('error') else 'INFO'}] {text}")
    return lines


def publication_step(base_dir, env_name, run_id):
    events = run_events(base_dir, env_name, run_id)
    state = runtime_state(base_dir, env_name)
    if not events and state.get('phase') == 'draining':
        legacy = read_json(Path(base_dir) / 'deploy' / env_name / 'deploy-state.json')
        effective = overlay_state(base_dir, env_name, legacy)
        if effective.get('runId') == run_id:
            return {'id': 'bluegreen_publication', 'label': PHASE_LABELS['draining'],
                    'phase': 'promoting', 'status': 'running', 'startedAt': state.get('updatedAt'),
                    'finishedAt': None, 'logFile': 'bluegreen-prepare.log', 'runtimePhase': 'draining', 'error': None}
    if not events:
        return None
    last = events[-1]
    phase = last.get('phase')
    if state.get('runId') == run_id:
        phase = state.get('phase', phase)
    status = 'running' if phase in ACTIVE_PHASES else ('error' if last.get('error') or phase in ('failed', 'recovery-required') else 'success')
    return {'id': 'bluegreen_publication', 'label': PHASE_LABELS.get(phase, phase),
            'phase': 'promoting', 'status': status, 'startedAt': events[0].get('at'),
            'finishedAt': None if status == 'running' else last.get('at'),
            'logFile': 'bluegreen.log', 'runtimePhase': phase, 'error': last.get('error')}
