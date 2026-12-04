from types import SimpleNamespace

from deploy.bluegreen.automatic_migrations import compatible_remaining, advisory_key, database_binding
from deploy.bluegreen.migration_process import options
import pytest


def test_remaining_plan_keeps_order_hashes_and_allows_applied_prefix():
    a, b = {'name': 'app.a', 'sha256': 'a'}, {'name': 'app.b', 'sha256': 'b'}
    assert compatible_remaining([a, b], [b])
    assert compatible_remaining([a, b], [])
    assert not compatible_remaining([a, b], [b, a])
    assert not compatible_remaining([a, b], [dict(b, sha256='changed')])
    assert not compatible_remaining([a, b], [{'name': 'other', 'sha256': 'x'}])


def test_advisory_key_is_stable_database_scoped_signed_bigint():
    assert advisory_key(['db', '127.0.0.1', 123]) == advisory_key(['db', '127.0.0.1', 123])
    assert advisory_key(['db', '127.0.0.1', 123]) == advisory_key(['db', 'other-alias', 123])
    assert advisory_key(['db', '127.0.0.1', 123]) != advisory_key(['other', '127.0.0.1', 123])
    assert -(2 ** 63) <= advisory_key(['db', '127.0.0.1', 123]) < 2 ** 63


def test_limits_reject_unbounded_or_invalid_configuration():
    assert options(SimpleNamespace(bg={}))['totalSeconds'] == 900
    with pytest.raises(ValueError):
        options(SimpleNamespace(bg={'migrations': {'totalSeconds': 0}}))


def test_database_binding_detects_target_change_without_including_password():
    source = {'ENGINE': 'postgresql', 'HOST': '127.0.0.1', 'PORT': '1234', 'NAME': 'lab', 'PASSWORD': 'a'}
    expected = database_binding(SimpleNamespace(settings_dict=source))
    assert expected == database_binding(SimpleNamespace(settings_dict={**source, 'PASSWORD': 'b'}))
    assert expected != database_binding(SimpleNamespace(settings_dict={**source, 'PORT': '9876'}))
