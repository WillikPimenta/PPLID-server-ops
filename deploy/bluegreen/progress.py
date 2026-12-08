"""Normal Ops Console step records for Python-owned deployment phases."""
from .store import atomic_json, read_json, utc


def step(config, run_id, identity, status, message):
    if not run_id or not getattr(config, 'root', None):
        return
    path = config.root / 'logs/runs' / run_id / 'steps.json'
    path.parent.mkdir(parents=True, exist_ok=True)
    rows = read_json(path) if path.exists() else []
    entry = next((row for row in rows if row.get('id') == identity), None)
    if entry is None:
        entry = {'id': identity, 'startedAt': utc()}
        rows.append(entry)
    entry.update(status=status, message=message, updatedAt=utc())
    if status in ('success', 'error', 'skipped', 'warning'):
        entry['finishedAt'] = utc()
    else:
        entry.pop('finishedAt', None)
    atomic_json(path, rows)
