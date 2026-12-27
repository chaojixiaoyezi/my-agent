"""在两档历史上按真实读写入口数调用，下一步重新判断库和观测。"""
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.agent_core.model import context_calibration_carry as carry
from agent_py_agent.agent.user_space import kept_files


@pytest.fixture(params=["local/main", "providers/feishu/users/ou_history"])
def owner(tmp_path, request):
    home = tmp_path / "owners" / request.param
    home.mkdir(parents=True, mode=0o700)
    try:
        with kept_files.writable_process_scope():
            yield home
    finally:
        kept_files.close_connections(home)


@pytest.fixture(params=[4500, 45000])
def history(request):
    def fill(db, insert):
        db.execute("WITH RECURSIVE n(i) AS (VALUES(1) UNION ALL SELECT i+1 FROM n WHERE i<?) "
                   + insert + " FROM n", (request.param,))
    return fill


def test_ratio_writes_only_on_effective_change_or_refresh(owner, history, monkeypatch):
    path = owner / "data/context/calibration.json"
    agent = SimpleNamespace(home_paths=SimpleNamespace(owner_context_calibration_json=path))
    assert carry.record_owner_ratio(agent, "scope", 10000, 2000)
    with kept_files.transaction(owner, scope="user") as db:
        history(db, "INSERT INTO kept_files(family,key,body,revision,mtime_ns) SELECT 'other',i,x'01',1,i")
    writes = []
    save = kept_files.write

    def count(name, data, **kwargs):
        writes.append(name)
        return save(name, data, **kwargs)

    monkeypatch.setattr(kept_files, "write", count)
    for raw, used in ((12001, 3000), (14000, 6500), (20000, 10000)):
        assert carry.record_owner_ratio(agent, "scope", raw, used)
    assert writes == []
    assert carry.record_owner_ratio(agent, "scope", 12000, 9000)
    current = carry.read_owner_ratio(agent, "scope")
    assert current["provider_input_tokens"] == 9000 and writes == [path]
    monkeypatch.setattr(carry, "time", SimpleNamespace(time=lambda: current["observed_at"] + carry._REFRESH_SECONDS))
    assert carry.record_owner_ratio(agent, "scope", 12000, 9000)
    assert writes == [path, path]
