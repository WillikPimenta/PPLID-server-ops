"""Pure worker alert policy. Age alone never makes healthy work critical."""
from .worker_diagnostics import MESSAGES


def alerts_for(snapshot, settings, previous=None, *, now):
    previous = previous or {}
    first_seen = {}
    alerts = []
    warn = settings.get('warnAfterSeconds', 600)
    critical = settings.get('criticalAfterSeconds', 1800)
    groups = {}
    for blocker in snapshot['blockers']:
        if blocker['code'] == 'operator_cancelled':
            continue
        key = blocker['code'] + ':' + str(blocker.get('instanceId', 'transaction'))
        groups.setdefault(key, []).append(blocker)
    for key, blockers in groups.items():
        code = blockers[0]['code']
        since = previous.get(key, now)
        first_seen[key] = since
        unhealthy = code not in ('work_running', 'work_registered', 'cleanup_pending', 'recovery_deferred_lock')
        age = max(0, now - since)
        drain_age = snapshot.get('drainAgeSeconds', 0)
        immediate = code in ('guardian_missing', 'invalid_journal')
        if not immediate and age < warn and drain_age < warn:
            continue
        severity = 'critical' if unhealthy and age >= critical else 'warn'
        alerts.append({'key': key, 'severity': severity, 'since': since,
                       'title': 'Workers: ' + MESSAGES[code],
                       'detail': f'{len(blockers)} registro(s); geracao {blockers[0].get("instanceId", "transacao")}; '
                                 f'condicao observada ha {int(age)} s.'})
    if snapshot.get('drainAgeSeconds', 0) >= warn and not groups and not snapshot.get('operatorCancelled'):
        key = 'draining:transaction'
        first_seen[key] = previous.get(key, now)
        alerts.append({'key': key, 'severity': 'warn', 'since': first_seen[key], 'title': 'Workers: drenagem prolongada',
                       'detail': 'Aguardando confirmacao do encerramento da geracao anterior.'})
    return alerts, first_seen
