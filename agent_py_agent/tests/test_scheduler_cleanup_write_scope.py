"""管理员两个前台入口均按目标 owner 声明清理写根。"""
import pytest

from agent_py_agent.tests.test_scheduler_control_lifecycle import local_case
from agent_py_agent.tests.test_scheduler_stuck_round_self_heal import (
    OWNERS,
    _admin_chat_run_params,
    _case,
)


@pytest.mark.parametrize("admin_entry", OWNERS)
def test_settle_stale_attempts_declares_the_target_owner_write_root(tmp_path, admin_entry):
    admin, *_ = local_case(tmp_path)
    target, _repo, _job = _case(tmp_path, "feishu-user")
    entry = "tui" if admin_entry == "tui-local-main" else "bound_admin_feishu"
    admin._current_run_params = _admin_chat_run_params(admin, entry)
    tool = admin.tools.tools["runtime_governance"]
    arguments = {"action": "settle_stale_attempts", "admin_authorized": True}
    local_roots = tool.effective_write_roots(arguments, None, None)
    assert local_roots == (str(admin.home_paths.owner_home_dir), str(tool.workspace))
    scoped = {**arguments, "owner_id": target.home_paths.owner_id, "run_ids": ["srun_scope_test"]}
    roots = tool.effective_write_roots(scoped, None, None)
    assert roots == (str(target.home_paths.owner_home_dir),)
