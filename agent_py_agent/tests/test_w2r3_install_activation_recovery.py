"""W2-R3-Install-Activation：安装升代与发布激活分离、故障恢复与根权限探测回归测试。"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
import sys
from contextlib import ExitStack, closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from agent_py_agent.agent.contracts.error_taxonomy import ERROR_CONTRACTS
from agent_py_agent.agent.runtime_db import offline_generation_adoption as adoption
from agent_py_agent.agent.runtime_db import schema as rt_schema
from agent_py_agent.agent.runtime_db.managed_operation_store import ManagedOperationStore
from agent_py_agent.agent.runtime_db.repository import RuntimeRepository
from agent_py_agent.agent.runtime_db.rollback_tool_results import prepare_runtime_db_rollback
from agent_py_agent.agent.tooling.models import ToolHandlerOutcome
from agent_py_agent.agent.tooling.tool_operation_coordinator import (
    ToolOperationExecutionRequest,
    execute_tool_operation,
)
from agent_py_agent.tests.test_private_release import _bundle
from agent_py_agent.tests.test_upgrade_offline_generation_adoption import (
    _probe_legacy_3db,
    _seed_local_externalized_owner,
    _seed_owner_with_source,
    legacy_3db_src,  # noqa: F401 - pytest fixture
    unfenced_7e9_src,  # noqa: F401 - pytest fixture
)
from scripts.private_release import installer


def _publishes(target: Path, dst, dst_dir_fd) -> bool:
    """安装器按目录句柄改名：给了句柄时只有名字，要连目录一起认。"""
    if dst_dir_fd is None:
        return Path(dst) == target
    return dst == target.name and os.path.samestat(os.fstat(dst_dir_fd), target.parent.stat())


def _sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _metadata(db_path: Path) -> dict[str, str]:
    with closing(sqlite3.connect(db_path)) as conn:
        return dict(conn.execute("SELECT key, value FROM metadata").fetchall())


def _install_update_context(
    stack: ExitStack,
    *,
    bundle: Path,
    prefix: Path,
    service_root: Path,
    service_events: list[dict],
    extra_patches: tuple = (),
) -> None:
    plan = {"unit": "synthetic.service", "unit_path": service_root / "absent.service", "unit_before": None, "unit_after": None}

    def fake_services(p: Path, *, restore=None):
        if restore is None:
            service_events.append({"action": "stop", "version": (p / "current").resolve().name})
            return ("previously_running",)
        service_events.append({"action": "restore", "version": (p / "current").resolve().name})
        return restore

    stack.enter_context(patch.object(installer, "__file__", str(bundle / "installer.py")))
    stack.enter_context(patch.object(sys, "argv", ["installer", "--prefix", str(prefix), "--update"]))
    stack.enter_context(patch.object(installer, "active_processes", return_value=[]))
    stack.enter_context(patch.object(installer, "assert_interactive_processes_exited", return_value=None))
    stack.enter_context(patch.object(installer, "skill_link_preflight", return_value=[]))
    stack.enter_context(patch.object(installer, "_update_service_paths", return_value=SimpleNamespace(root=service_root)))
    stack.enter_context(patch.object(installer, "_supervisor_unit_name", return_value="synthetic.service"))
    stack.enter_context(patch.object(installer, "plan_supervisor_unit_reconcile", return_value=plan))
    stack.enter_context(
        patch.object(
            installer,
            "apply_supervisor_unit_reconcile",
            side_effect=lambda _plan, restore=False: service_events.append({"unit_restore": bool(restore)}),
        )
    )
    stack.enter_context(patch.object(installer, "update_services", side_effect=fake_services))
    stack.enter_context(patch.object(installer, "_linux_bwrap_preflight", return_value=None))
    for ctx in extra_patches:
        stack.enter_context(ctx)


@pytest.mark.parametrize("owner_count", [1, 3])
def test_publication_io_error_after_adoption_blocks_incompatible_resume_and_records_identities(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    legacy_3db_src: Path,  # noqa: F811
    owner_count: int,
) -> None:
    """单/多 owner 升代后在 current 发布遭遇 I/O 错误：保留激活义务并阻止旧服务恢复。"""
    monkeypatch.setattr(installer, "active_processes", lambda _: [])
    prefix = tmp_path / "install"
    installer.install(_bundle(tmp_path / "old-bundle", "old-unfenced"), prefix)

    owner_homes = [
        prefix / "data/owners/local/cold-one",
        prefix / "data/owners/providers/feishu/users/cold-u1",
        prefix / "data/owners/providers/feishu/groups/cold-g1",
    ][:owner_count]
    seeds = {}
    for home in owner_homes:
        attempt_id, info = _seed_local_externalized_owner(home)
        seeds[home] = {"attempt_id": attempt_id, **info}

    pre_mutation_snapshots: list[dict] = []
    real_adopt = adoption.adopt_offline_runtime_db_generations
    state_path = prefix / adoption.ADOPTION_RECEIPT_FILENAME

    def capture_pre_mutation(*args, **kwargs):
        def before_adopt(target):
            if not pre_mutation_snapshots:
                pre_mutation_snapshots.append(json.loads(state_path.read_text(encoding="utf-8")))

        kwargs["on_before_adopt"] = before_adopt
        return real_adopt(*args, **kwargs)

    new_bundle = _bundle(tmp_path / "new-bundle", "candidate")
    actual_replace = os.replace
    service_events: list[dict] = []

    def fail_current(src, dst, *, src_dir_fd=None, dst_dir_fd=None):
        if _publishes(prefix / "current", dst, dst_dir_fd):
            raise OSError(5, "simulated I/O error at current publication")
        return actual_replace(src, dst, src_dir_fd=src_dir_fd, dst_dir_fd=dst_dir_fd)

    with ExitStack() as stack:
        _install_update_context(
            stack,
            bundle=new_bundle,
            prefix=prefix,
            service_root=tmp_path / "svc",
            service_events=service_events,
            extra_patches=(
                patch.object(adoption, "adopt_offline_runtime_db_generations", side_effect=capture_pre_mutation),
                patch.object(installer.os, "replace", side_effect=fail_current),
            ),
        )
        rc = installer.main()

    assert rc == 1
    assert (prefix / "current").resolve().name == "old-unfenced"
    assert service_events == [{"action": "stop", "version": "old-unfenced"}, {"unit_restore": False}]

    # 首个 owner 改写前已落盘旧版本与候选身份。
    assert len(pre_mutation_snapshots) == 1
    pre_snap = pre_mutation_snapshots[0]
    assert pre_snap["previous_release"]["version"] == "old-unfenced"
    assert pre_snap["candidate_release"]["version"] == "candidate"
    assert pre_snap["activation"]["state"] == "pending"

    receipt = adoption.load_adoption_receipt(state_path)
    assert receipt is not None
    assert receipt["state"] == "awaiting_activation"
    assert receipt["effect_outcome"] == "committed"
    assert receipt["data_adoption"]["state"] == "completed"
    assert receipt["data_adoption"]["adopted"] == owner_count
    assert receipt["activation"]["state"] == "pending"
    assert receipt["activation"]["required"] is True
    assert receipt["activation"]["previous_release"]["version"] == "old-unfenced"
    assert receipt["activation"]["candidate_release"]["version"] == "candidate"
    assert receipt["error_code"] == "PACKAGE_INSTALL_FAILED"
    assert receipt["error_code"] in ERROR_CONTRACTS
    assert installer._adoption_blocks_old_resume(prefix, OSError(5, "simulated")) is True

    # 所有 owner 均已处于 gen=2，真实旧版 3db 拒读/拒重放且 handler_calls=0；候选可读完整正文。
    for idx, home in enumerate(owner_homes):
        assert _metadata(home / "runtime.db")["schema_generation"] == "2"
        ro_store = ManagedOperationStore(RuntimeRepository(home / "runtime.db", read_only=True))
        rec = ro_store.get_tool_operation(owner_id="owner-r1", run_id="run-r1", operation_id="op-ext")
        assert rec is not None
        assert hashlib.sha256(rec.result["output"].encode("utf-8")).hexdigest() == seeds[home]["output_sha256"]

        legacy_res = _probe_legacy_3db(
            legacy_3db_src,
            home,
            seeds[home]["attempt_id"],
            "op-ext",
            action="read",
            mode="ro",
            work_dir=tmp_path / f"legacy_ro_{idx}",
        )
        assert legacy_res["kind"] == "error"
        assert legacy_res["code"] == "STORE_SCHEMA_NEWER"
        assert legacy_res["handler_calls"] == 0


def test_bin_eacces_zero_new_adoption_and_discovery_failure_retries_preserve_obligation_until_success(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    unfenced_7e9_src: Path,  # noqa: F811
    legacy_3db_src: Path,  # noqa: F811
) -> None:
    """bin/ EACCES 后零新升代重试与枚举失败重试均保留激活义务，修复后重试收敛。"""
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        pytest.skip("root bypasses chmod 0o555/0o000 permissions")

    monkeypatch.setattr(installer, "active_processes", lambda _: [])
    prefix = tmp_path / "install"
    installer.install(_bundle(tmp_path / "old-bundle", "prior-3db"), prefix)

    owner_home = prefix / "data/owners/local/finance"
    seed = _seed_owner_with_source(unfenced_7e9_src, owner_home, externalized=True, work_dir=tmp_path / "seed_7e9")
    new_bundle = _bundle(tmp_path / "new-bundle", "candidate-618")

    # 1. 首轮：owner 升代提交，但写入 bin/ 启动器时遭遇真实 EACCES。
    service_events: list[dict] = []
    (prefix / "bin").chmod(0o555)
    try:
        with ExitStack() as stack:
            _install_update_context(
                stack,
                bundle=new_bundle,
                prefix=prefix,
                service_root=tmp_path / "svc",
                service_events=service_events,
            )
            rc1 = installer.main()
    finally:
        (prefix / "bin").chmod(0o755)

    assert rc1 == 1
    assert (prefix / "current").resolve().name == "prior-3db"
    assert service_events == [{"action": "stop", "version": "prior-3db"}, {"unit_restore": False}]
    assert _metadata(owner_home / "runtime.db")["schema_generation"] == "2"

    # 2. 二轮（零新升代，所有 owner 已是 gen=2）：bin/ 仍无写权限 -> 不得写成 completed/not_started！
    service_events.clear()
    (prefix / "bin").chmod(0o555)
    try:
        with ExitStack() as stack:
            _install_update_context(
                stack,
                bundle=new_bundle,
                prefix=prefix,
                service_root=tmp_path / "svc",
                service_events=service_events,
            )
            rc2 = installer.main()
    finally:
        (prefix / "bin").chmod(0o755)

    assert rc2 == 1
    assert (prefix / "current").resolve().name == "prior-3db"
    assert service_events == [{"action": "stop", "version": "prior-3db"}, {"unit_restore": False}]
    receipt2 = adoption.load_adoption_receipt(prefix / adoption.ADOPTION_RECEIPT_FILENAME)
    assert receipt2 is not None
    assert receipt2["state"] == "awaiting_activation"
    assert receipt2["effect_outcome"] == "committed"
    assert receipt2["data_adoption"]["state"] == "completed"
    assert receipt2["activation"]["state"] == "pending"
    assert receipt2["activation"]["previous_release"]["version"] == "prior-3db"
    assert installer._adoption_blocks_old_resume(prefix, None) is True

    # 3. 三轮（枚举阶段 EACCES）：仍保留未决激活义务并阻止旧服务恢复。
    service_events.clear()
    blocked_ns = prefix / "data/owners/providers"
    blocked_ns.mkdir(parents=True, exist_ok=True)
    blocked_ns.chmod(0o000)
    try:
        with ExitStack() as stack:
            _install_update_context(
                stack,
                bundle=new_bundle,
                prefix=prefix,
                service_root=tmp_path / "svc",
                service_events=service_events,
            )
            rc3 = installer.main()
    finally:
        blocked_ns.chmod(0o700)

    assert rc3 == 1
    assert service_events == [{"action": "stop", "version": "prior-3db"}, {"unit_restore": False}]
    receipt3 = adoption.load_adoption_receipt(prefix / adoption.ADOPTION_RECEIPT_FILENAME)
    assert receipt3 is not None
    assert receipt3["state"] == "partial"
    assert receipt3["effect_outcome"] == "committed"
    assert receipt3["error_code"] == "OWNER_SCOPE_UNAVAILABLE"
    assert receipt3["activation"]["state"] == "pending"
    assert installer._adoption_blocks_old_resume(prefix, None) is True

    # 4. 修复权限后重试：完成 current 切换、结清激活义务并拉起新版服务。
    service_events.clear()
    with ExitStack() as stack:
        _install_update_context(
            stack,
            bundle=new_bundle,
            prefix=prefix,
            service_root=tmp_path / "svc",
            service_events=service_events,
        )
        rc4 = installer.main()

    assert rc4 == 0
    assert (prefix / "current").resolve().name == "candidate-618"
    assert service_events[-1] == {"action": "restore", "version": "candidate-618"}
    final_receipt = adoption.load_adoption_receipt(prefix / adoption.ADOPTION_RECEIPT_FILENAME)
    assert final_receipt is not None
    assert final_receipt["state"] == "completed"
    assert final_receipt["effect_outcome"] == "committed"
    assert final_receipt["activation"]["state"] == "completed"
    assert final_receipt["activation"]["verified_current"]["version"] == "candidate-618"
    assert any(item["version"] == "candidate-618" for item in final_receipt["compatible_releases"])
    assert installer._adoption_blocks_old_resume(prefix, None) is False

    ro_store = ManagedOperationStore(RuntimeRepository(owner_home / "runtime.db", read_only=True))
    rec = ro_store.get_tool_operation(owner_id="owner-cold", run_id="run-cold", operation_id="op-ok")
    assert rec is not None
    assert hashlib.sha256(rec.result["output"].encode("utf-8")).hexdigest() == seed["ops"]["op-ok"]["output_sha256"]

    legacy_replay = _probe_legacy_3db(
        legacy_3db_src,
        owner_home,
        seed["attempt_id"],
        "op-ok",
        action="replay",
        mode="rw",
        work_dir=tmp_path / "legacy_after_ok",
    )
    assert legacy_replay["kind"] == "error" and legacy_replay["code"] == "STORE_SCHEMA_NEWER"
    assert legacy_replay["handler_calls"] == 0


def test_interruption_after_current_publication_recovers_idempotently(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """current 已原子发布但最终结清回执被中断：可核验实际 current 并幂等结清。"""
    monkeypatch.setattr(installer, "active_processes", lambda _: [])
    prefix = tmp_path / "install"
    installer.install(_bundle(tmp_path / "old-bundle", "old-v1"), prefix)

    owner_home = prefix / "data/owners/local/alice"
    _seed_local_externalized_owner(owner_home)
    new_bundle = _bundle(tmp_path / "new-bundle", "candidate-v2")
    state_path = prefix / adoption.ADOPTION_RECEIPT_FILENAME
    service_events: list[dict] = []

    def crash_at_settle(*_args, **_kwargs):
        raise OSError(5, "simulated failure after current publication before settlement")

    with ExitStack() as stack:
        _install_update_context(
            stack,
            bundle=new_bundle,
            prefix=prefix,
            service_root=tmp_path / "svc",
            service_events=service_events,
            extra_patches=(
                patch.object(adoption, "verify_and_settle_release_activation", side_effect=crash_at_settle),
            ),
        )
        rc = installer.main()

    # current 已指向兼容的 candidate-v2：reconcile/恢复逻辑识别已发布兼容版本且不回退 unit。
    assert rc == 1
    assert (prefix / "current").resolve().name == "candidate-v2"
    assert {"unit_restore": True} not in service_events

    # 手工构造“尚未被 _adoption_blocks_old_resume 结清”的中断态窗口验证 reconcile_activation_state 幂等性。
    receipt = adoption.load_adoption_receipt(state_path)
    assert receipt is not None
    unsettled = {
        **receipt,
        "phase": "awaiting_activation",
        "state": "awaiting_activation",
        "activation": {**receipt["activation"], "state": "pending", "verified_current": None, "settled_at": None},
    }
    state_path.write_text(json.dumps(unsettled, ensure_ascii=False, indent=2), encoding="utf-8")

    reconciled_1 = adoption.reconcile_activation_state(state_path, prefix / "current")
    assert reconciled_1 is not None
    assert reconciled_1["state"] == "completed"
    assert reconciled_1["activation"]["state"] == "completed"
    assert reconciled_1["activation"]["verified_current"]["version"] == "candidate-v2"

    reconciled_2 = adoption.reconcile_activation_state(state_path, prefix / "current")
    assert reconciled_2 is not None and reconciled_2["state"] == "completed"

    # 重跑 installer.main() 同样顺利收敛到 0。
    service_events.clear()
    with ExitStack() as stack:
        _install_update_context(
            stack,
            bundle=new_bundle,
            prefix=prefix,
            service_root=tmp_path / "svc",
            service_events=service_events,
        )
        assert installer.main() == 0
    assert (prefix / "current").resolve().name == "candidate-v2"


def test_already_compatible_gen2_current_and_empty_inline_owners_allow_safe_restoration(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    unfenced_7e9_src: Path,  # noqa: F811
    legacy_3db_src: Path,  # noqa: F811
) -> None:
    """空库/纯内联库与已兼容代际 2 current 在发布失败时允许安全恢复原服务。"""
    monkeypatch.setattr(installer, "active_processes", lambda _: [])

    # 1. 空库 + 纯内联库：升级在 os.replace(current) 失败 -> 允许恢复旧服务且保持零写入。
    prefix_inline = tmp_path / "install-inline"
    installer.install(_bundle(tmp_path / "b-old", "old-v1"), prefix_inline)
    empty_home = prefix_inline / "data/owners/local/empty"
    empty_home.mkdir(parents=True, exist_ok=True)
    RuntimeRepository(empty_home / "runtime.db")
    inline_home = prefix_inline / "data/owners/local/inline"
    seed_inline = _seed_owner_with_source(
        unfenced_7e9_src, inline_home, externalized=False, work_dir=tmp_path / "seed_inline"
    )

    actual_replace = os.replace

    def fail_replace_inline(src, dst, *, src_dir_fd=None, dst_dir_fd=None):
        if _publishes(prefix_inline / "current", dst, dst_dir_fd):
            raise OSError(5, "simulated publication error on inline install")
        return actual_replace(src, dst, src_dir_fd=src_dir_fd, dst_dir_fd=dst_dir_fd)

    events_inline: list[dict] = []
    with ExitStack() as stack:
        _install_update_context(
            stack,
            bundle=_bundle(tmp_path / "b-cand", "cand-v2"),
            prefix=prefix_inline,
            service_root=tmp_path / "svc-inline",
            service_events=events_inline,
            extra_patches=(patch.object(installer.os, "replace", side_effect=fail_replace_inline),),
        )
        assert installer.main() == 1

    assert (prefix_inline / "current").resolve().name == "old-v1"
    assert events_inline[-1] == {"action": "restore", "version": "old-v1"}
    assert {"unit_restore": True} in events_inline
    assert "schema_generation" not in _metadata(empty_home / "runtime.db")
    assert "schema_generation" not in _metadata(inline_home / "runtime.db")
    inline_receipt = adoption.load_adoption_receipt(prefix_inline / adoption.ADOPTION_RECEIPT_FILENAME)
    assert inline_receipt is not None and inline_receipt["effect_outcome"] == "not_started"
    assert inline_receipt["activation"]["state"] == "not_required"

    legacy_inline = _probe_legacy_3db(
        legacy_3db_src,
        inline_home,
        seed_inline["attempt_id"],
        "op-inline",
        action="replay",
        mode="rw",
        work_dir=tmp_path / "legacy_inline_ok",
    )
    assert legacy_inline["kind"] == "replay_result" and legacy_inline["ok"] is True
    assert legacy_inline["handler_calls"] == 0

    # 2. 已激活兼容 gen-2 current（v1 -> v2 成功），后续 v2 -> v3 发布失败 -> 安全恢复 v2 服务。
    prefix_gen2 = tmp_path / "install-gen2"
    installer.install(_bundle(tmp_path / "g-v1", "v1"), prefix_gen2)
    _seed_local_externalized_owner(prefix_gen2 / "data/owners/local/alice")
    res_v2 = installer.install(_bundle(tmp_path / "g-v2", "v2"), prefix_gen2)
    assert res_v2["runtime_db_generation_adoption"]["activation"]["state"] == "completed"

    def fail_replace_v3(src, dst, *, src_dir_fd=None, dst_dir_fd=None):
        if _publishes(prefix_gen2 / "current", dst, dst_dir_fd):
            raise OSError(5, "simulated publication error on v3")
        return actual_replace(src, dst, src_dir_fd=src_dir_fd, dst_dir_fd=dst_dir_fd)

    events_v3: list[dict] = []
    with ExitStack() as stack:
        _install_update_context(
            stack,
            bundle=_bundle(tmp_path / "g-v3", "v3"),
            prefix=prefix_gen2,
            service_root=tmp_path / "svc-v3",
            service_events=events_v3,
            extra_patches=(patch.object(installer.os, "replace", side_effect=fail_replace_v3),),
        )
        assert installer.main() == 1

    assert (prefix_gen2 / "current").resolve().name == "v2"
    assert events_v3[-1] == {"action": "restore", "version": "v2"}
    assert installer._adoption_blocks_old_resume(prefix_gen2, OSError(5, "v3 failed")) is False

    # 3. 声明 gen-2 能力的发行包（含 offline_generation_adoption 模块/能力声明）：发布失败允许安全恢复。
    prefix_cap = tmp_path / "install-cap"
    cap_v2 = _bundle(tmp_path / "cap-v2", "cap-v2")
    manifest_v2 = json.loads((cap_v2 / "release.json").read_text(encoding="utf-8"))
    manifest_v2["runtime_db_schema_generation"] = 2
    (cap_v2 / "release.json").write_text(json.dumps(manifest_v2), encoding="utf-8")
    installer.install(cap_v2, prefix_cap)
    _seed_local_externalized_owner(prefix_cap / "data/owners/local/alice")

    def fail_replace_cap(src, dst, *, src_dir_fd=None, dst_dir_fd=None):
        if _publishes(prefix_cap / "current", dst, dst_dir_fd):
            raise OSError(5, "simulated publication error on cap-v3")
        return actual_replace(src, dst, src_dir_fd=src_dir_fd, dst_dir_fd=dst_dir_fd)

    events_cap: list[dict] = []
    with ExitStack() as stack:
        _install_update_context(
            stack,
            bundle=_bundle(tmp_path / "cap-v3", "cap-v3"),
            prefix=prefix_cap,
            service_root=tmp_path / "svc-cap",
            service_events=events_cap,
            extra_patches=(patch.object(installer.os, "replace", side_effect=fail_replace_cap),),
        )
        assert installer.main() == 1

    assert (prefix_cap / "current").resolve().name == "cap-v2"
    assert events_cap[-1] == {"action": "restore", "version": "cap-v2"}
    assert installer._adoption_blocks_old_resume(prefix_cap, OSError(5, "cap-v3 failed")) is False


def test_historical_completed_receipt_distinguishes_settled_vs_unsettled_current(tmp_path: Path) -> None:
    """历史无 activation 字段回执：current 已一致则放行，current 仍停旧版则阻断。"""
    prefix = tmp_path / "install"
    releases = prefix / "releases"
    (releases / "old-unfenced").mkdir(parents=True)
    (releases / "old-unfenced/release.json").write_text(
        json.dumps({"schema": installer.SCHEMA, "version": "old-unfenced", "files": {}}), encoding="utf-8"
    )
    (releases / "wave2-e5").mkdir(parents=True)
    (releases / "wave2-e5/release.json").write_text(
        json.dumps({"schema": installer.SCHEMA, "version": "wave2-e5", "files": {}}), encoding="utf-8"
    )

    state_path = prefix / adoption.ADOPTION_RECEIPT_FILENAME
    historical = {
        "schema": adoption.ADOPTION_RECEIPT_SCHEMA,
        "phase": "completed",
        "state": "completed",
        "release_version": "wave2-e5",
        "home_root": str(prefix / "data"),
        "effect_outcome": "committed",
        "error_code": "",
        "next_action": "",
        "counts": {"total_owners": 1, "total_databases": 1, "adopted": 1},
        "owners": [{"owner": "local/alice", "status": "adopted"}],
    }
    state_path.write_text(json.dumps(historical, ensure_ascii=False), encoding="utf-8")

    # current 已切到 wave2-e5：历史已完成回执不得被误判为不安全。
    current = prefix / "current"
    current.symlink_to(Path("releases/wave2-e5"))
    assert adoption.adoption_state_blocks_old_resume(state_path, current_link_path=current) is False

    # current 仍停在 old-unfenced：说明历史提交了升代但未发布 current，必须阻断恢复。
    current.unlink()
    current.symlink_to(Path("releases/old-unfenced"))
    assert adoption.adoption_state_blocks_old_resume(state_path, current_link_path=current) is True


def test_inaccessible_configured_root_preserves_errno_and_blocks_switch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    unfenced_7e9_src: Path,  # noqa: F811
    legacy_3db_src: Path,  # noqa: F811
) -> None:
    """Astra P1-01-ROOT：显式配置数据根或其父目录 EACCES 时阻止切换，恢复权限后完成升代。"""
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        pytest.skip("root bypasses chmod 0o000 permissions")

    monkeypatch.setattr(installer, "active_processes", lambda _: [])
    prefix = tmp_path / "install"
    installer.install(_bundle(tmp_path / "old-bundle", "prior-3db"), prefix)

    ancestor = tmp_path / "mounted-volume"
    data_root = ancestor / "tenants"
    owner_home = data_root / "owners/local/finance"
    seed = _seed_owner_with_source(unfenced_7e9_src, owner_home, externalized=True, work_dir=tmp_path / "seed_7e9")

    # 同时在默认根放置无害/空目录，确认不会因为默认根可访问就跳过不可访问的配置根。
    (prefix / "data/owners/local/fallback-empty").mkdir(parents=True, exist_ok=True)
    RuntimeRepository(prefix / "data/owners/local/fallback-empty/runtime.db")

    config_path = prefix / "data/config/agent_config.yaml"
    config_path.write_text(config_path.read_text(encoding="utf-8") + f"\nmy_agent_home: {data_root}\n", encoding="utf-8")

    configured_roots, _ = installer._resolve_adoption_roots(prefix)
    assert data_root in configured_roots
    before_sha = _sha256_file(owner_home / "runtime.db")

    new_bundle = _bundle(tmp_path / "new-bundle", "candidate-618")
    ancestor.chmod(0o000)
    try:
        with pytest.raises(adoption.RuntimeGenerationAdoptionError) as caught:
            installer.install(new_bundle, prefix)
    finally:
        ancestor.chmod(0o700)

    assert caught.value.error_code == "OWNER_SCOPE_UNAVAILABLE"
    assert caught.value.error_code in ERROR_CONTRACTS
    assert caught.value.receipt["state"] == "refused"
    assert caught.value.receipt["effect_outcome"] == "not_started"
    assert (prefix / "current").resolve().name == "prior-3db"
    assert _sha256_file(owner_home / "runtime.db") == before_sha

    # 恢复父目录权限后重试：正确发现并接管配置根下的冷 owner。
    result = installer.install(new_bundle, prefix)
    assert (prefix / "current").resolve().name == "candidate-618"
    assert result["runtime_db_generation_adoption"]["state"] == "completed"
    assert result["runtime_db_generation_adoption"]["counts"]["adopted"] == 1
    assert _metadata(owner_home / "runtime.db")["schema_generation"] == "2"

    legacy_res = _probe_legacy_3db(
        legacy_3db_src,
        owner_home,
        seed["attempt_id"],
        "op-ok",
        action="read",
        mode="ro",
        work_dir=tmp_path / "legacy_ro",
    )
    assert legacy_res["kind"] == "error" and legacy_res["code"] == "STORE_SCHEMA_NEWER"
    assert legacy_res["handler_calls"] == 0


def test_discover_root_distinguishes_absent_vs_eacces_and_unreadable_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """真正缺失的可选根返回 []；根或配置不可读时保留真实权限错误并阻断切换。"""
    assert adoption.discover_runtime_db_targets(tmp_path / "genuinely-absent-root") == []

    if hasattr(os, "geteuid") and os.geteuid() == 0:
        return

    unreadable_root = tmp_path / "locked-root"
    unreadable_root.mkdir()
    unreadable_root.chmod(0o000)
    try:
        with pytest.raises(adoption._AdoptionFailure) as exc_info:
            adoption.discover_runtime_db_targets(unreadable_root)
        assert exc_info.value.error_code == "OWNER_SCOPE_UNAVAILABLE"
    finally:
        unreadable_root.chmod(0o700)

    monkeypatch.setattr(installer, "active_processes", lambda _: [])
    prefix = tmp_path / "install-cfg-perm"
    installer.install(_bundle(tmp_path / "old-cfg", "v1"), prefix)
    cfg = prefix / "data/config/agent_config.yaml"
    cfg.chmod(0o000)
    try:
        with pytest.raises(adoption.RuntimeGenerationAdoptionError) as cfg_err:
            installer.reconcile_runtime_db_generations_for_install(prefix, version="v2")
        assert cfg_err.value.error_code == "OWNER_SCOPE_UNAVAILABLE"
        assert cfg_err.value.receipt["state"] == "refused"
    finally:
        cfg.chmod(0o600)


def test_publication_failure_downgrade_requires_complete_offline_rollback_converter(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    legacy_3db_src: Path,  # noqa: F811
) -> None:
    """发布失败后若需回退不兼容旧版，必须经既有离线回退转换工具完整还原后再读取。"""
    monkeypatch.setattr(installer, "active_processes", lambda _: [])
    prefix = tmp_path / "install"
    installer.install(_bundle(tmp_path / "old-bundle", "prior-3db"), prefix)

    owner_home = prefix / "data/owners/local/alice"
    owner_home.mkdir(parents=True, exist_ok=True)
    repo = RuntimeRepository(owner_home / "runtime.db")
    chain = repo.record_run_creation(
        owner_id="owner-cold",
        goal="rollback-after-publish-fail",
        conversation_task_id="task-cold",
        thread_id="thread-cold",
        run_id="run-cold",
        role="assistant",
    )
    attempt_id = str(chain["attempt_id"])
    big_text = "W2回退校验-" * 900
    expected_envelope = {"rows": list(range(16)), "op": "op-ok"}
    expected_input = {"name": "op-ok"}
    res = execute_tool_operation(
        ToolOperationExecutionRequest(
            store=ManagedOperationStore(repo),
            store_required=True,
            owner_id="owner-cold",
            run_id="run-cold",
            task_id="task-cold",
            operation_id="op-ok",
            tool_name="synthetic_write",
            args_hash="args-op-ok",
            idempotency_key="key-op-ok",
            idempotency_scope="operation",
            idempotency_namespace="ns-cold",
            timeout_seconds=30,
            invoke=lambda: ToolHandlerOutcome(
                "synthetic_write",
                True,
                big_text,
                effect_source_ref="test://op-ok",
                result_envelope=dict(expected_envelope),
            ),
            attempt_id=attempt_id,
            redacted_input=dict(expected_input),
        )
    )
    assert res.ok
    with closing(sqlite3.connect(repo.db_path)) as conn:
        conn.execute(
            "DELETE FROM metadata WHERE key IN ('schema_generation', ?, ?)",
            (rt_schema.TOOL_RESULT_BLOB_GENERATION_OWNER_KEY, rt_schema.TOOL_RESULT_BLOB_PRIOR_GENERATION_KEY),
        )
        conn.commit()

    actual_replace = os.replace

    def fail_current(src, dst, *, src_dir_fd=None, dst_dir_fd=None):
        if _publishes(prefix / "current", dst, dst_dir_fd):
            raise OSError(5, "simulated I/O error")
        return actual_replace(src, dst, src_dir_fd=src_dir_fd, dst_dir_fd=dst_dir_fd)

    with pytest.raises(OSError, match="simulated I/O error"):
        with patch.object(installer.os, "replace", side_effect=fail_current):
            installer.install(_bundle(tmp_path / "new-bundle", "candidate"), prefix)

    # 此时 owner 已升至 gen=2，旧版 3db 必须拒绝。
    blocked = _probe_legacy_3db(
        legacy_3db_src,
        owner_home,
        attempt_id,
        "op-ok",
        action="replay",
        mode="rw",
        work_dir=tmp_path / "legacy_blocked",
    )
    assert blocked["kind"] == "error" and blocked["code"] == "STORE_SCHEMA_NEWER"
    assert blocked["handler_calls"] == 0

    # 制作独立离线副本并通过既有离线回退转换器完整还原。
    rollback_copy = tmp_path / "rollback-copy"
    shutil.copytree(owner_home, rollback_copy)
    rb_receipt = prepare_runtime_db_rollback(rollback_copy, apply=True)
    assert rb_receipt["state"] == "ready"
    assert rb_receipt["remaining"] == 0

    replayed = _probe_legacy_3db(
        legacy_3db_src,
        rollback_copy,
        attempt_id,
        "op-ok",
        action="replay",
        mode="rw",
        work_dir=tmp_path / "legacy_ready",
    )
    assert replayed["kind"] == "replay_result"
    assert replayed["ok"] is True
    assert replayed["handler_calls"] == 0
    assert hashlib.sha256(replayed["output"].encode("utf-8")).hexdigest() == hashlib.sha256(big_text.encode("utf-8")).hexdigest()
    for key, value in expected_envelope.items():
        assert replayed["result_envelope"][key] == value

    ro_legacy = _probe_legacy_3db(
        legacy_3db_src,
        rollback_copy,
        attempt_id,
        "op-ok",
        action="read",
        mode="ro",
        work_dir=tmp_path / "legacy_ro_ready",
    )
    assert ro_legacy["kind"] == "ok" and ro_legacy["found"] is True
    assert ro_legacy["output_sha256"] == hashlib.sha256(big_text.encode("utf-8")).hexdigest()
