"""Read historical reviewed plans; execution now belongs to automatic_migrations."""
from __future__ import annotations

import re

def pending_migrations(executor):
    plan = executor.migration_plan(executor.loader.graph.leaf_nodes())
    if any(backwards for _, backwards in plan):
        raise RuntimeError("Automatic migration plans must only move forward")
    return [f"{migration.app_label}.{migration.name}" for migration, _ in plan]


def require_review(pending, reviewed):
    if (not isinstance(reviewed, list)
            or not all(isinstance(item, str) and re.fullmatch(r"\w+\.\w+", item) for item in reviewed)
            or len(reviewed) != len(set(reviewed))):
        raise RuntimeError("Invalid reviewed migration list")
    pending_names = set(pending)
    if pending != [name for name in reviewed if name in pending_names]:
        raise RuntimeError("Pending migrations differ from the reviewed plan: " + ", ".join(pending))


if __name__ == '__main__':
    raise SystemExit('Legacy reviewed migration runner disabled. Use the normal blue-green pipeline for automatic migrations.')
