"""仅对合成的 v1 记录做格式往返，不执行账号操作。"""
import json

import pytest

from agent_py_agent.agent.user_space.local_user_store import LocalUserStore


@pytest.mark.parametrize("phase,suspended", [("committed", "disabled"), ("provisioning", "provision_failed")])
def test_pending_record_survives_legacy_projection_and_reopen(tmp_path, phase, suspended):
    uid = "fixture"
    initial = {"user_id": uid, "display_name": "示例", "status": "enabled", "revision": 1,
               "quota_revision": 1, "created_at": "t0", "updated_at": "t0"}
    pending = {"schema": "local-user.v1", "user": {**initial, "status": "deleting", "revision": 2},
               "provision": {"phase": phase, "operation_id": "fixture-op"},
               "operations": {"fixture-op": initial} if phase == "committed" else {},
               "deletion": {"key": "b" * 32, "source": None}}
    # 中间版本直接保存 deleting；本版重存应让只看 user.status 的旧读口看到停用快照。
    path = tmp_path / "local_users" / f"{uid}.json"
    path.parent.mkdir()
    path.write_text(json.dumps(pending), encoding="utf-8")
    store = LocalUserStore(tmp_path)
    current = store.read_record(uid)
    assert current == pending
    store.save(uid, current)
    original = path.read_bytes()
    legacy = json.loads(original)
    assert legacy == {**pending, "user": {**pending["user"], "status": suspended}}
    assert current == pending
    assert LocalUserStore(tmp_path).read_record(uid) == pending
    assert path.read_bytes() == original and not (tmp_path / "owners").exists()
