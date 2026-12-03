"""Apply the reviewed portion of a release's migration plan before promotion."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import sys

if __package__:
    from .slot_worker import load_environment
else:
    from slot_worker import load_environment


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


def main(backend, review_file, environment, *, plan_only=False):
    reviewed = json.loads(review_file.read_text(encoding="utf-8"))["migrations"]
    os.chdir(backend)
    sys.path[:0] = [str(backend), str(backend.parent / "automacoes")]
    load_environment(backend, review_file.parent, environment=environment)
    os.environ["DJANGO_SETTINGS_MODULE"] = "config.settings"
    import django
    django.setup()
    from django.core.management import call_command
    from django.db import connections
    from django.db.migrations.executor import MigrationExecutor

    connection = connections["default"]
    if connection.vendor != "postgresql":
        raise RuntimeError("Automatic migrations require PostgreSQL")
    connection.close()
    options = connection.settings_dict["OPTIONS"]
    options["options"] = (options.get("options", "") + " -c lock_timeout=2000 -c statement_timeout=60000").strip()
    try:
        pending = pending_migrations(MigrationExecutor(connection))
        require_review(pending, reviewed)
        if plan_only:
            print(json.dumps(pending))
            return
        if pending:
            print("Applying reviewed migrations: " + ", ".join(pending), flush=True)
            call_command("migrate_preserving_rbac", interactive=False)
        if pending_migrations(MigrationExecutor(connection)):
            raise RuntimeError("The reviewed migration step left pending migrations")
    finally:
        connections.close_all()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("backend", type=Path)
    parser.add_argument("review_file", type=Path)
    parser.add_argument("environment")
    parser.add_argument("--plan-only", action="store_true")
    args = parser.parse_args()
    main(args.backend, args.review_file, args.environment, plan_only=args.plan_only)
