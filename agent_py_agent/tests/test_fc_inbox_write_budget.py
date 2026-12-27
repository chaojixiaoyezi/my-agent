"""归还和重排沿用原账本的等待时间，成功后恢复连接的原值。"""
import pytest

from agent_py_agent.agent.gateway_parts import inbox_fairness as inbox
from agent_py_agent.agent.gateway_parts import io
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.user_space import kept_files


@pytest.mark.parametrize(("channel", "user"), [("local", "main"), ("feishu", "member")])
def test_inbox_return_and_requeue_share_configured_wait(tmp_path, monkeypatch, channel, user):
    policy = inbox.GatewayInboxPolicy(1, 1, 0, 0, return_wait_seconds=0.25)
    paths = gateway_paths_from_root(tmp_path / "gateway", inbox_policy=policy)
    kept_files.enable_gateway_on_startup(paths.root)
    payload = {"id": "first", "channel": channel, "user_id": user, "status": "pending", "prompt": "你好"}
    path = io.write_gateway_request(paths, payload)
    assert kept_files.exists(path)
    asked, real = [], kept_files._gateway_transaction
    monkeypatch.setattr(kept_files, "_gateway_transaction",
                        lambda path, durability, wait_ms, single: (
                            asked.append(wait_ms) or real(path, durability, wait_ms, single)))
    with kept_files.read_connection(paths.root) as conn:
        original = conn.execute("PRAGMA busy_timeout").fetchone()[0]
    with io.gateway_request_deadline_scope(0, http=True):
        assert inbox.release_gateway_inbox(paths, path.stem)
    assert inbox.track_gateway_inbox_requeue(paths, payload)
    assert asked == [250, 250]
    with kept_files.read_connection(paths.root) as conn:
        assert conn.execute("PRAGMA busy_timeout").fetchone()[0] == original
    with pytest.raises(inbox.GatewayInboxRefused) as refused:
        io.write_gateway_request(paths, {**payload, "id": "second"})
    assert refused.value.occupied == 1
