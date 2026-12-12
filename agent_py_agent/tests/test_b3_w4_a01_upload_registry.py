import errno
import json
import os
import shutil

import pytest

from agent_py_agent.agent.common import nofollow_fs
from agent_py_agent.agent.common.directory_lock import locked_private_directory
from agent_py_agent.agent.plugin_host.errors import HostAPIError
from agent_py_agent.agent.user_space import owner_quota
from agent_py_agent.agent.user_space.owner_policy import OwnerServiceStore as V13Store
from agent_py_agent.agent.user_space.owner_policy_seed_payloads import default_quota_payload
from agent_py_agent.tests.test_mega_business_api_actions import native_http as native_http
from agent_py_agent.tests.test_mega_business_api_actions import native_request
from agent_py_agent.tests.test_rework_r5_media_registry_atomicity import _download, _seed, _upload


def _create_space(http):
    status, _, raw = native_request(http, 'POST', '/client/business', {
        'action': 'spaces.create', 'request_id': 'a01-space-create',
        'params': {'name': '产物分段核验'}, 'idempotency_key': 'a01-create-space-key',
    })
    assert status == 200, raw
    services, = http[0]._business_services.values()
    home = services.owner_home
    (home / 'quota.json').write_text(json.dumps(default_quota_payload()), encoding='utf-8')
    return json.loads(raw)['data']['space_id'], services
















def test_v13_first_store_lock_directory_is_accounted_with_incomplete_quota_scan(tmp_path, monkeypatch):
    home = tmp_path / 'owner'
    (home / 'data').mkdir(parents=True)
    (home / 'data' / 'seed').write_bytes(b'existing owner data')
    (home / 'quota.json').write_text(json.dumps({'max_disk_mb': 10}), encoding='utf-8')
    owner_quota.reconcile_owner_quota_slice(home, max_entries=1000, max_ms=5000)
    assert not (home / 'data' / 'business_v13').exists()
    monkeypatch.setattr(owner_quota, '_bounded_quota_snapshot', lambda *_args, **_kwargs: (0, 0, False))
    store = V13Store(home, owner_id='local/test')
    result = store.transaction('first_store', lambda _records: {'ok': True},
        idempotency_key='a01-first-store-key', params_digest='first-transaction')
    assert result == {'ok': True}
    assert store.revision('first_store') == 1
    after = owner_quota._read_quota_ledger(home)
    assert after['dirty_since'] is None and not after['reservations']
