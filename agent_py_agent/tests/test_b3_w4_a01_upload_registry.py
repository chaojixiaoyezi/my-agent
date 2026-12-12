"""首个 owner 服务集合的锁目录计入配额，即使配额扫描尚不完整也不留下悬空预留。"""
import json

from agent_py_agent.agent.user_space import owner_quota
from agent_py_agent.agent.user_space.owner_policy import OwnerServiceStore as V13Store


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
