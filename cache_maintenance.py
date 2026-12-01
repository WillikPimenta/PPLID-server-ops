"""Bounded PostgreSQL cache upkeep, executed outside API workers."""
import json
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path('C:/PPLID')
sys.path.insert(0, str(ROOT / 'deploy/MAIN/current/backend'))
os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'config.settings')
os.environ.setdefault('PPLID_ENVIRONMENT', 'MAIN')
from django.conf import settings
from django.db import connections


def main():
    started = time.monotonic()
    record = {'at': datetime.now(timezone.utc).isoformat(), 'removed': 0}
    db = connections['shared_cache']
    table = db.ops.quote_name(settings.CACHE_DB_TABLE)
    log_dir = ROOT / 'logs/cache-maintenance'
    log_dir.mkdir(exist_ok=True)
    locked = False
    try:
        with db.cursor() as c:
            c.execute('SET lock_timeout=500')
            c.execute('SET statement_timeout=5000')
            c.execute('SELECT pg_try_advisory_lock(771246, 1)')
            locked = c.fetchone()[0]
            if not locked:
                record['status'] = 'skipped_already_running'
                return
            while time.monotonic() - started < 90:
                c.execute(f'''WITH expired AS MATERIALIZED (
                    SELECT ctid FROM {table} WHERE expires < CURRENT_TIMESTAMP
                    LIMIT 500 FOR UPDATE SKIP LOCKED
                ) DELETE FROM {table} d USING expired e WHERE d.ctid=e.ctid''')
                removed = c.rowcount
                record['removed'] += removed
                if not removed:
                    break
                time.sleep(0.05)
            c.execute(f'SELECT count(*), count(*) FILTER (WHERE expires < CURRENT_TIMESTAMP) FROM {table}')
            total, expired = c.fetchone()
            record.update(total=total, expired=expired, valid=total-expired)
            c.execute(f"""SELECT split_part(regexp_replace(cache_key, '^:[^:]*:', ''), ':', 1),
                count(*) FROM {table} GROUP BY 1 ORDER BY 2 DESC LIMIT 30""")
            # Only family prefixes are logged; cache values and complete keys are excluded.
            record['prefixes'] = [{'prefix': p[:80], 'count': n} for p, n in c.fetchall()]
            record['limit'] = settings.CACHES['default']['OPTIONS']['MAX_ENTRIES']
            record['status'] = 'warning' if total >= 80000 else 'ok'
    except Exception as exc:
        record.update(status='error', error_type=type(exc).__name__)
        raise
    finally:
        record['duration_seconds'] = round(time.monotonic()-started, 3)
        if locked:
            try:
                with db.cursor() as c:
                    c.execute('SELECT pg_advisory_unlock(771246, 1)')
            finally:
                db.close()
        line = json.dumps(record, ensure_ascii=True)
        with (log_dir / (datetime.now(timezone.utc).strftime('%Y-%m') + '.jsonl')).open('a', encoding='utf-8') as f:
            f.write(line + '\n')
        (log_dir / 'latest.json').write_text(line, encoding='utf-8')
        if record.get('status') in ('warning', 'error'):
            with (log_dir / 'alerts.jsonl').open('a', encoding='utf-8') as f:
                f.write(line + '\n')
        print(line)


if __name__ == '__main__':
    main()
