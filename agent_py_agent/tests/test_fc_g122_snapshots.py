"""g122: 每句话的快照（任务事实、上下文包、工具清单）与任务调用遥测并入 runtime.db。

双向覆盖普通 TUI（local/main）与飞书（providers/feishu/users/ou_g122）：
① 一句话新增文件 0、.lock 0（不写 .md、不写 latest_context_bundle.*、不写 locator 旁文件、不建 task_calls.sqlite3）；
② Python 层文件系统调用次数上限 ≤ 20，工具清单内容未变时 0 次重复写库，月段打包跳过已入库行且老月段照旧可读；
③ 首次切换在提交前、提交后（删旧件前）各强杀（os._exit）一次，恢复后不丢不重（含未封段开放代、未补发表、水位与主账）；
④ 导回后按 1208 读法（含 1208 原样源码子进程及离线磁盘读口）完整读回，再升级后按 mtime 接管新改动；
⑤ 双进程并发修改同一条快照/任务事实时按 revision 冲突抛 BlockingIOError，不发生静默覆盖；
以及坏行隔离报错、保留期按 key 翻页清理、runtime.db 损坏按 rowid 抢救全部新表。
"""
from __future__ import annotations

import builtins
import errno
import hashlib
import importlib.util
import json
import os
import sqlite3
import subprocess
import sys
import time
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.common.json_io import (
    locked_json_path,
    read_json_object_report,
    write_json_file_atomic_unlocked,
)
from agent_py_agent.agent.io.sqlite_scope import sqlite_connection_scope
from agent_py_agent.agent.memory_archive.runtime_fact_source import (
    RuntimeFactSourceRequest,
    RuntimeFactTerminalRequest,
    update_runtime_fact_terminal,
    write_runtime_fact_source,
)
from agent_py_agent.agent.memory_archive.tool_output_retention import (
    maintain_owner_tool_outputs_lane,
)
from agent_py_agent.agent.memory_store.candidates import CandidateService
from agent_py_agent.agent.memory_store.retention import MemoryRetentionService
from agent_py_agent.agent.observability import task_call_retention as tc_pack
from agent_py_agent.agent.observability.task_call_inspector import TaskCallInspector
from agent_py_agent.agent.run_intent import latest_run_intent
from agent_py_agent.agent.runtime_db.salvage import recover_runtime_database
from agent_py_agent.agent.runtime_db.schema import runtime_db_identity
from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.agent.user_space.context_bundle import (
    MainContextBundleRequest,
    build_main_context_bundle,
    latest_main_context_bundle_path,
    read_context_bundle_markdown,
)
from agent_py_agent.agent.user_space.context_bundle_tool_manifest import (
    ToolManifestLoadError,
    build_tool_manifest_summary,
    load_bundle_tool_manifest,
)
from agent_py_agent.agent.user_space.home_layout import ensure_my_agent_home
from agent_py_agent.agent.user_space.owner_resolver import (
    OwnerIdentity,
    ensure_owner_home,
    home_paths_with_owner,
)
from agent_py_agent.agent.user_space.storage_lanes import (
    StorageLaneBudget,
    StorageLaneRequest,
)
from agent_py_agent.agent.user_space.turn_file_pack import (
    pack_turn_files_slice,
    read_turn_file,
)
from agent_py_agent.tests._old_release_trees import release_1208
from agent_py_agent.tests._tool_runtime_harness import (
    make_test_model_spec,
    runtime_snapshot_for_model_specs,
)

CHANNELS = ("local_main", "feishu")
FEISHU_USER = "ou_g122_snapshot"


def _make_home(tmp_path: Path, channel: str):
    base_home = ensure_my_agent_home(tmp_path / f"home-{channel}")
    if channel == "local_main":
        return base_home, "local/main"
    identity = OwnerIdentity.provider_user("feishu", FEISHU_USER)
    owner_home = ensure_owner_home(base_home.root, identity)
    return home_paths_with_owner(base_home, owner_home), f"providers/feishu/users/{FEISHU_USER}"


def _snapshot():
    specs = (
        make_test_model_spec(
            "read_file",
            category="filesystem",
            input_schema={
                "type": "object",
                "properties": {"path": {"type": "string"}},
                "required": ["path"],
                "additionalProperties": False,
            },
        ),
        make_test_model_spec(
            "write_file",
            category="filesystem",
            input_schema={
                "type": "object",
                "properties": {"path": {"type": "string"}},
                "required": ["path"],
                "additionalProperties": False,
            },
        ),
    )
    return runtime_snapshot_for_model_specs(
        specs,
        run_id="run-g122",
        allowed_tools=["read_file", "write_file"],
    )


def _disk_files_under(owner: Path) -> set[Path]:
    found: set[Path] = set()
    for p in owner.rglob("*"):
        if p.is_file() or p.is_symlink():
            rel = p.relative_to(owner)
            # SQLite 自身的 -wal/-shm 随连接生命周期由引擎管理，不是业务新增文件
            if rel.as_posix() in {"runtime.db-wal", "runtime.db-shm"}:
                continue
            found.add(rel)
    return found


def _run_one_turn(home, owner: Path, owner_id: str, workspace: Path, snapshot, idx: int) -> tuple[str, str]:
    req_id = f"req-turn-{idx}"
    run_id = f"run-turn-{idx}"
    task_id = f"task-turn-{idx}"
    bundle_res = build_main_context_bundle(
        MainContextBundleRequest(
            root=workspace,
            home_paths=home,
            user_prompt=f"处理第 {idx} 句话并输出结论",
            request_id=req_id,
            run_id=run_id,
            task_id=task_id,
            tool_runtime_snapshot=snapshot,
            save=True,
        )
    )
    write_runtime_fact_source(
        RuntimeFactSourceRequest(
            root=owner,
            request_id=req_id,
            run_id=run_id,
            task_id=task_id,
            user_prompt=f"处理第 {idx} 句话并输出结论",
            phase="start",
            status="running",
            durable=False,
        )
    )
    fact_dir = write_runtime_fact_source(
        RuntimeFactSourceRequest(
            root=owner,
            request_id=req_id,
            run_id=run_id,
            task_id=task_id,
            user_prompt=f"处理第 {idx} 句话并输出结论",
            response_text=f"第 {idx} 句话完成",
            phase="final",
            status="completed",
            delivery_contract={"artifacts": [{"path": str(workspace / f"out-{idx}.md")}]},
            durable=True,
        )
    )
    inspector = TaskCallInspector(owner, owner_id=owner_id)
    inspector.upsert_task_call({"task_id": task_id, "title": f"任务-{idx}", "started_at": float(idx)})
    inspector.append_round(
        task_id,
        {"round_id": f"round-{idx}-1", "prompt_tokens": 20 + idx, "completion_tokens": 10},
        include_rounds=False,
    )
    return bundle_res.json_path, fact_dir


@pytest.mark.parametrize("channel", CHANNELS)
def test_1_zero_new_files_zero_locks_dedup_manifest_and_on_demand_md(tmp_path: Path, channel: str):
    """① 一句话这几类新增文件 0、.lock 0；只存 JSON 一行、现场渲染 md、latest 取时间倒序首行、清单未变 0 写。"""
    home, owner_id = _make_home(tmp_path, channel)
    owner = Path(home.owner_home_dir)
    workspace = tmp_path / f"ws-{channel}"
    workspace.mkdir()
    snapshot = _snapshot()

    try:
        # 预热首轮（建 runtime.db 和当日遥测冷段）
        first_json, _ = _run_one_turn(home, owner, owner_id, workspace, snapshot, 1)
        manifest_ref = Path(
            json.loads(kept_files.read(Path(first_json)).decode("utf-8"))["tool_manifest"]["manifest_ref"]
        )
        manifest_rev_1 = kept_files.stat(manifest_ref).revision
        assert manifest_rev_1 == 1

        before_files = _disk_files_under(owner)

        # 正式测量一句话
        second_json, second_fact_dir = _run_one_turn(home, owner, owner_id, workspace, snapshot, 2)
        after_files = _disk_files_under(owner)

        # 新增文件 == 0，memory_archive 下 0 个 .lock / .tmp / .md，无 latest_context_bundle 与 task_calls.sqlite3
        new_files = after_files - before_files
        assert new_files == set(), f"expected 0 new files per turn, got {new_files}"
        assert not any(p.name.endswith(".tmp") for p in after_files)
        assert not any(
            p.parts[0] == "memory_archive" and p.name.endswith((".lock", ".tmp", ".md"))
            for p in after_files
        )
        assert not any("latest_context_bundle" in p.name for p in after_files)
        assert not (owner / "memory_archive" / ".runtime_facts.latest-run-intent.json").exists()
        assert not (owner / "memory_archive" / "runtime_facts").exists()
        assert not (owner / "memory_archive" / "snapshots").exists()
        assert not (owner / "data" / "telemetry" / "task_calls.sqlite3").exists()

        # 工具清单内容未变时 0 次重复写库（revision 保持 1）
        assert kept_files.stat(manifest_ref).revision == manifest_rev_1

        # latest 就是按时间倒序第一行；md 现场渲染完整可读；工具清单按 sha 读回；意图定位与遥测正常可读
        assert latest_main_context_bundle_path(home) == second_json
        md_text = read_context_bundle_markdown(Path(second_json).with_suffix(".md"))
        assert "# Main Agent Context Bundle v1" in md_text
        assert "req-turn-2" in md_text and "## Tool Manifest" in md_text
        bundle_doc = json.loads(read_turn_file(second_json).data.decode("utf-8"))
        loaded_manifest = load_bundle_tool_manifest(bundle_doc, snapshot_path=second_json)
        assert len(loaded_manifest["tools"]) == 2

        intent = latest_run_intent(workspace, fact_roots=[owner])
        assert intent and str(workspace / "out-2.md") in intent["desired_outputs"]["items"]

        detail = TaskCallInspector(owner, owner_id=owner_id).get_task_call("task-turn-2")
        assert detail["title"] == "任务-2"
        assert detail["rounds"][0]["round_id"] == "round-2-1"

        # turn_file_pack 月段打包：行已在库里不再打包，不建 turns-*.seg
        pack_receipt = pack_turn_files_slice(home, {}, now=time.time() + 86400)
        assert pack_receipt["pending"] is False and pack_receipt["packed"] == 0
        assert not (owner / "archive" / "segments").exists()
    finally:
        kept_files.close_connections(owner, scope="user")


@pytest.mark.parametrize("channel", CHANNELS)
def test_2_python_layer_filesystem_call_ceiling(tmp_path: Path, monkeypatch, channel: str):
    """② 这一组文件类（上下文包 + 工具清单复用 + 任务事实起止 + 意图定位 + latest 查询）每句话 Python 层文件调用 ≤ 20 次。"""
    home, _owner_id = _make_home(tmp_path, channel)
    owner = Path(home.owner_home_dir)
    # workspace 建在 owner_workspace_dir 内（与真实回合一致，避免测试深层 tmp_path 双重根解析）
    workspace = Path(home.owner_workspace_dir)
    workspace.mkdir(parents=True, exist_ok=True)
    snapshot = _snapshot()

    try:
        with sqlite_connection_scope():
            # 首轮热身建好库连接与固定清单
            build_main_context_bundle(
                MainContextBundleRequest(
                    root=workspace,
                    home_paths=home,
                    user_prompt="warmup",
                    request_id="req-warm",
                    run_id="run-warm",
                    task_id="task-warm",
                    tool_runtime_snapshot=snapshot,
                    save=True,
                )
            )
            write_runtime_fact_source(
                RuntimeFactSourceRequest(
                    root=owner,
                    request_id="req-warm",
                    run_id="run-warm",
                    task_id="task-warm",
                    user_prompt="warmup",
                    phase="final",
                    status="completed",
                    durable=True,
                )
            )

            calls: list[tuple[str, str]] = []
            orig_open = builtins.open
            orig_os_open = os.open
            orig_stat = os.stat
            orig_lstat = os.lstat
            orig_scandir = os.scandir
            orig_listdir = os.listdir
            orig_replace = os.replace
            orig_unlink = os.unlink
            orig_mkdir = os.mkdir

            def _is_runtime_db_guard(path_str: str) -> bool:
                leaf = os.path.basename(path_str)
                # 已经开着的描述符换个方式再拿一次，不碰文件系统
                return leaf.startswith("runtime.db") or path_str == str(owner) or path_str.startswith("/proc/self/fd/")

            def _wrap(name, fn):
                def _wrapped(first, *args, **kwargs):
                    target_str = str(first)
                    if not _is_runtime_db_guard(target_str):
                        calls.append((name, target_str))
                    return fn(first, *args, **kwargs)
                return _wrapped

            with monkeypatch.context() as mp:
                mp.setattr(builtins, "open", _wrap("open", orig_open))
                mp.setattr(os, "open", _wrap("os.open", orig_os_open))
                mp.setattr(os, "stat", _wrap("os.stat", orig_stat))
                mp.setattr(os, "lstat", _wrap("os.lstat", orig_lstat))
                mp.setattr(os, "scandir", _wrap("os.scandir", orig_scandir))
                mp.setattr(os, "listdir", _wrap("os.listdir", orig_listdir))
                mp.setattr(os, "replace", _wrap("os.replace", orig_replace))
                mp.setattr(os, "unlink", _wrap("os.unlink", orig_unlink))
                mp.setattr(os, "mkdir", _wrap("os.mkdir", orig_mkdir))

                res = build_main_context_bundle(
                    MainContextBundleRequest(
                        root=workspace,
                        home_paths=home,
                        user_prompt="实测调用预算",
                        request_id="req-measured",
                        run_id="run-measured",
                        task_id="task-measured",
                        tool_runtime_snapshot=snapshot,
                        save=True,
                    )
                )
                write_runtime_fact_source(
                    RuntimeFactSourceRequest(
                        root=owner,
                        request_id="req-measured",
                        run_id="run-measured",
                        task_id="task-measured",
                        user_prompt="实测调用预算",
                        phase="start",
                        status="running",
                        durable=False,
                    )
                )
                write_runtime_fact_source(
                    RuntimeFactSourceRequest(
                        root=owner,
                        request_id="req-measured",
                        run_id="run-measured",
                        task_id="task-measured",
                        user_prompt="实测调用预算",
                        response_text="done",
                        phase="final",
                        status="completed",
                        delivery_contract={"artifacts": [{"path": str(workspace / "out-measured.md")}]},
                        durable=True,
                    )
                )
                assert latest_main_context_bundle_path(home) == res.json_path
                intent = latest_run_intent(workspace, fact_roots=[owner])
                assert intent and str(workspace / "out-measured.md") in intent["desired_outputs"]["items"]

        assert len(calls) <= 20, f"expected <= 20 Python FS calls for group 122, got {len(calls)}: {calls}"
    finally:
        kept_files.close_connections(owner, scope="user")


@pytest.mark.parametrize("kill_stage", ["before_commit", "after_commit"])
def test_3_crash_before_and_after_commit_migrates_files_and_mixed_telemetry(tmp_path: Path, kill_stage: str):
    """③ 提交前、提交后（删旧文件/旧库前）各强杀一次，不丢不重；遥测开放代、未补发表、水位全数保留。"""
    home, owner_id = _make_home(tmp_path, "feishu")
    owner = Path(home.owner_home_dir)

    # 先用旧落盘模式造齐：3 个文件类散件 + locator 旁文件 + 含开放代与未补发表(_PENDING_PUBLICATION)的 task_calls.sqlite3
    with kept_files.writable_process_scope(False):
        fact_dir = owner / "memory_archive" / "runtime_facts" / "req-legacy-1"
        fact_dir.mkdir(parents=True)
        fact_bytes = json.dumps(
            {
                "schema_version": "runtime_fact_source.v1",
                "request_id": "req-legacy-1",
                "run_id": "run-legacy-1",
                "task_id": "task-legacy-1",
                "run_status": {"status": "completed"},
            },
            ensure_ascii=False,
        ).encode("utf-8")
        (fact_dir / "task.json").write_bytes(fact_bytes)
        locator_file = owner / "memory_archive" / ".runtime_facts.latest-run-intent.json"
        locator_file.write_text(
            json.dumps(
                {
                    "schema_version": "run_intent_locator.v1",
                    "entries": [
                        {
                            "directory": "req-legacy-1",
                            "request_id": "req-legacy-1",
                            "run_id": "run-legacy-1",
                            "updated_at_ns": 12345,
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )

        bundle_dir = owner / "memory_archive" / "snapshots" / "context_bundles" / "2026-12-20"
        bundle_dir.mkdir(parents=True)
        sha = "a" * 64
        manifest_dir = owner / "memory_archive" / "snapshots" / "tool_manifests"
        manifest_dir.mkdir(parents=True)
        manifest_file = manifest_dir / f"{sha}.json"
        manifest_raw = json.dumps({"schema": "tool_manifest_file.v1", "visible_tools": []}).encode("utf-8")
        manifest_file.write_bytes(manifest_raw)
        bundle_file = bundle_dir / "20261220T010101Z-req-legacy-1.json"
        bundle_raw = json.dumps(
            {
                "schema": "main_context_bundle.v1",
                "scope": {"request_id": "req-legacy-1", "run_id": "run-legacy-1", "task_id": "task-legacy-1"},
                "tool_manifest": {"manifest_sha256": sha, "manifest_ref": str(manifest_file)},
            }
        ).encode("utf-8")
        bundle_file.write_bytes(bundle_raw)

        # 造带开放代、稀疏头水位以及一条尚未原位确认发表(_PENDING_PUBLICATION)的 task_calls.sqlite3
        inspector = TaskCallInspector(owner, owner_id=owner_id)
        inspector.append_round(
            "task-mixed",
            {"round_id": "r1", "prompt_tokens": 11},
            create_if_missing=True,
            include_rounds=False,
        )
        orig_pwrite = tc_pack.os.pwrite
        tc_pack.os.pwrite = lambda *_a, **_kw: (_ for _ in ()).throw(OSError("simulated crash before pwrite"))
        try:
            with pytest.raises(OSError, match="TASK_PACK_ROUND_COMMITTED_PUBLICATION_PENDING"):
                inspector.append_round(
                    "task-mixed",
                    {"round_id": "r2-pending", "prompt_tokens": 29},
                    include_rounds=False,
                )
        finally:
            tc_pack.os.pwrite = orig_pwrite

    legacy_db = owner / "data" / "telemetry" / "task_calls.sqlite3"
    assert legacy_db.is_file()

    script = """
import os, sys
from pathlib import Path
from agent_py_agent.agent.observability import task_call_retention as tc_pack
from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.agent.user_space.kept_file_families import FAMILIES

owner = Path(sys.argv[1])
stage = sys.argv[2]

with kept_files.writable_process_scope():
    if stage == "before_commit":
        # 切换文件类在打标后提交前强杀
        try:
            kept_files.switch_family(
                owner,
                FAMILIES["user_context_bundle"],
                _crash_hook=lambda step: os._exit(99) if step == "after_marker" else None,
            )
        except BaseException:
            os._exit(99)
    else:
        # 文件类与遥测库都已提交进 runtime.db，但在删旧文件/旧库前强杀
        kept_files.switch_family(owner, FAMILIES["user_context_bundle"])
        kept_files.switch_family(owner, FAMILIES["user_runtime_fact_task"])
        kept_files.switch_family(owner, FAMILIES["user_tool_manifest"])
        kept_files.OlderFiles.retire = lambda _self: os._exit(99)
        tc_pack._migrate_legacy_pack_index_if_present(owner, timeout=1.0)
"""
    repo_root = Path(__file__).resolve().parents[2]
    kept_files.close_connections()
    proc = subprocess.run([sys.executable, "-c", script, str(owner), kill_stage], cwd=repo_root, check=False)
    assert proc.returncode == 99

    # 崩溃后新进程恢复运行：不丢行、不重复、旧散件与旧 task_calls.sqlite3 全部清理干净、未补发表在下次写时自动补齐
    try:
        with kept_files.writable_process_scope():
            assert kept_files.active_ref(bundle_file) is not None
            assert kept_files.active_ref(fact_dir / "task.json") is not None
            assert kept_files.active_ref(manifest_file) is not None
            assert kept_files.read(bundle_file) == bundle_raw
            assert kept_files.read(fact_dir / "task.json") == fact_bytes
            assert kept_files.read(manifest_file) == manifest_raw
            assert kept_files.listing(bundle_dir, "*.json") == (bundle_file.name,)

            inspector = TaskCallInspector(owner, owner_id=owner_id)
            inspector.append_round(
                "task-mixed",
                {"round_id": "r3-after-recovery", "prompt_tokens": 17},
                include_rounds=False,
            )
            detail = inspector.get_task_call("task-mixed")
            assert [r["round_id"] for r in detail["rounds"]] == ["r1", "r2-pending", "r3-after-recovery"]
            assert detail["token_usage"]["prompt_tokens"] == 11 + 29 + 17
            assert not legacy_db.exists()
            assert not bundle_file.exists()
            assert not (fact_dir / "task.json").exists()
            assert not manifest_file.exists()
    finally:
        kept_files.close_connections(owner, scope="user")


@pytest.mark.parametrize("channel", CHANNELS)
def test_4_rollback_export_readable_by_1208_and_reupgrade(tmp_path: Path, channel: str):
    """④ 退回 1208：文件类通用导回 + task_calls 导回（SQLite 原格式与解包散件双验），1208 读法完整读回且再升级生效。"""
    home, owner_id = _make_home(tmp_path, channel)
    owner = Path(home.owner_home_dir)
    workspace = tmp_path / f"ws-1208-{channel}"
    workspace.mkdir()
    snapshot = _snapshot()

    try:
        json_path_str, fact_dir_str = _run_one_turn(home, owner, owner_id, workspace, snapshot, 1)
        json_path = Path(json_path_str)
        fact_path = Path(fact_dir_str) / "task.json"
        bundle_bytes = kept_files.read(json_path)
        manifest_ref = Path(json.loads(bundle_bytes.decode("utf-8"))["tool_manifest"]["manifest_ref"])
        manifest_bytes = kept_files.read(manifest_ref)
        fact_bytes = kept_files.read(fact_path)

        # 追加第二轮开放代轮次，产生稀疏头水位
        inspector = TaskCallInspector(owner, owner_id=owner_id)
        inspector.append_round(
            "task-turn-1",
            {"round_id": "round-1-2", "prompt_tokens": 33, "completion_tokens": 7},
            include_rounds=False,
        )
        kept_files.close_connections(owner, scope="user")

        # 导出文件类 + 导出 1208 原生 task_calls.sqlite3
        exported_files = kept_files.export_all(owner, scope="user")
        exported_db = tc_pack.export_task_calls_sqlite_for_rollback(owner)
        assert {json_path, fact_path, manifest_ref} <= set(exported_files)
        assert exported_db == owner / "data" / "telemetry" / "task_calls.sqlite3"
        assert exported_db.is_file()
        with closing(sqlite3.connect(exported_db)) as raw_db:
            assert raw_db.execute("PRAGMA journal_mode").fetchone()[0].lower() == "delete"
            assert raw_db.execute("PRAGMA user_version").fetchone()[0] == 2

        # 用 1208 只读环境验证原路径、原字节与全部任务/轮次
        with kept_files.writable_process_scope(False):
            assert json_path.read_bytes() == bundle_bytes
            assert manifest_ref.read_bytes() == manifest_bytes
            assert fact_path.read_bytes() == fact_bytes
            assert latest_main_context_bundle_path(home) == str(json_path)
            loaded_manifest = load_bundle_tool_manifest(
                json.loads(json_path.read_text(encoding="utf-8")),
                snapshot_path=str(json_path),
            )
            assert len(loaded_manifest["tools"]) == 2
            old_inspector = TaskCallInspector(owner, owner_id=owner_id)
            old_detail = old_inspector.get_task_call("task-turn-1")
            assert [r["round_id"] for r in old_detail["rounds"]] == ["round-1-1", "round-1-2"]
            assert old_detail["token_usage"]["prompt_tokens"] == 21 + 33

            # 用 1208 原样源码在独立子进程里读导出的快照（不把旧模块载入本进程）
            tree_1208 = release_1208()
            probe = (
                "import json, sys\n"
                "from pathlib import Path\n"
                "from agent_py_agent.agent.user_space import context_bundle_tool_manifest as m\n"
                "assert Path(m.__file__).resolve().is_relative_to(Path(sys.argv[1]).resolve())\n"
                "p = Path(sys.argv[2])\n"
                "data = json.loads(p.read_text(encoding='utf-8'))\n"
                "print(len(m.load_bundle_tool_manifest(data, snapshot_path=str(p))['tools']))\n"
            )
            proc = subprocess.run(
                [sys.executable, "-B", "-c", probe, str(tree_1208), str(json_path)], cwd=tree_1208,
                env={**os.environ, "PYTHONPATH": str(tree_1208)}, capture_output=True, text=True, timeout=60,
            )
            assert proc.returncode == 0, proc.stderr
            assert proc.stdout.strip() == "2"

            # 模拟 1208 运行期间改写了 task.json（更新 mtime）
            updated_fact = json.loads(fact_bytes.decode("utf-8"))
            updated_fact["final_output"] = "1208 期间的新回复"
            fact_path.write_text(json.dumps(updated_fact, ensure_ascii=False), encoding="utf-8")
            future_ns = time.time_ns() + 5_000_000_000
            os.utime(fact_path, ns=(future_ns, future_ns))

        # 再次升级回新版：自动迁回 runtime.db，1208 新改的 task.json 与原遥测全数接管，磁盘散件与旧库清除
        with kept_files.writable_process_scope():
            assert kept_files.active_ref(fact_path) is not None
            reimported = json.loads(kept_files.read(fact_path).decode("utf-8"))
            assert reimported["final_output"] == "1208 期间的新回复"
            assert not fact_path.exists()
            re_detail = TaskCallInspector(owner, owner_id=owner_id).get_task_call("task-turn-1")
            assert [r["round_id"] for r in re_detail["rounds"]] == ["round-1-1", "round-1-2"]
            assert not exported_db.exists()

            # 同时验证彻底解包降级 downgrade_task_call_pack_for_rollback 到散件目录
            downgraded = tc_pack.downgrade_task_call_pack_for_rollback(owner)
            assert downgraded["complete"] is True and downgraded["restored"] == 2
            assert (owner / "data" / "telemetry" / "task_calls" / "task-turn-1.json").is_file()
            assert (owner / "data" / "telemetry" / "task_calls" / "task-turn-1.rounds.jsonl").is_file()
    finally:
        kept_files.close_connections(owner, scope="user")


def test_5_two_processes_concurrent_revision_conflict(tmp_path: Path):
    """⑤ 两个进程同时改同一条快照/事实时，后提交方因 revision 不匹配抛 BlockingIOError，不覆盖先提交结果。"""
    home, _ = _make_home(tmp_path, "local_main")
    owner = Path(home.owner_home_dir)
    fact_path = owner / "memory_archive" / "runtime_facts" / "req-race" / "task.json"

    try:
        write_runtime_fact_source(
            RuntimeFactSourceRequest(
                root=owner,
                request_id="req-race",
                run_id="run-race",
                task_id="task-race",
                user_prompt="initial",
                phase="start",
                status="running",
                durable=True,
            )
        )
        first = kept_files.stat(fact_path).revision
        kept_files.close_connections(owner, scope="user")

        ready_flag = tmp_path / "proc_a_read_rev1"
        go_flag = tmp_path / "proc_b_committed_rev2"

        script = """
import errno, json, sys, time
from pathlib import Path
from agent_py_agent.agent.common.json_io import (
    locked_json_path,
    read_json_object_report,
    write_json_file_atomic_unlocked,
)
from agent_py_agent.agent.io.sqlite_scope import sqlite_connection_scope
from agent_py_agent.agent.user_space import kept_files

fact_path = Path(sys.argv[1])
ready_flag = Path(sys.argv[2])
go_flag = Path(sys.argv[3])

with kept_files.writable_process_scope():
    with locked_json_path(fact_path, blocking=False):
        doc = dict(read_json_object_report(fact_path).payload)
        ready_flag.write_text("1", encoding="utf-8")
        deadline = time.monotonic() + 10.0
        while not go_flag.exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        doc["final_output"] = "stale-writer-A"
        try:
            write_json_file_atomic_unlocked(fact_path, doc)
        except BlockingIOError as exc:
            sys.exit(42 if exc.errno == errno.EAGAIN else 43)
sys.exit(0)
"""
        repo_root = Path(__file__).resolve().parents[2]
        proc = subprocess.Popen(
            [sys.executable, "-c", script, str(fact_path), str(ready_flag), str(go_flag)],
            cwd=repo_root,
        )
        try:
            deadline = time.monotonic() + 10.0
            while not ready_flag.exists() and time.monotonic() < deadline:
                assert proc.poll() is None
                time.sleep(0.01)
            assert ready_flag.exists()

            # 进程 B 抢先提交终止态，把 revision 推到 2
            update_runtime_fact_terminal(
                RuntimeFactTerminalRequest(
                    root=owner,
                    request_id="req-race",
                    status="cancelled",
                    error={"code": "USER_STOP", "message": "cancelled by winner B"},
                )
            )
            kept_files.close_connections(owner, scope="user")
            go_flag.write_text("1", encoding="utf-8")
            rc = proc.wait(timeout=10.0)
            assert rc == 42, f"expected BlockingIOError(EAGAIN) exit 42, got {rc}"
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait()

        final_doc = json.loads(kept_files.read(fact_path).decode("utf-8"))
        assert final_doc["run_status"]["status"] == "cancelled"
        assert final_doc.get("final_output") != "stale-writer-A"
        assert kept_files.stat(fact_path).revision > first
    finally:
        kept_files.close_connections(owner, scope="user")


def test_corrupt_row_isolation_key_paginated_retention_and_rowid_salvage(tmp_path: Path):
    """坏行只报错不影响旁行；保留期按 key 分页清理三类行；runtime.db 索引损坏时按 rowid 抢救所有新增表。"""
    home, owner_id = _make_home(tmp_path, "feishu")
    owner = Path(home.owner_home_dir)
    workspace = tmp_path / "ws-maint"
    workspace.mkdir()
    snapshot = _snapshot()

    try:
        # 1. 坏行隔离：损坏一个清单行只报 tool_manifest_file_invalid，好快照和好清单照常读
        good_summary = build_tool_manifest_summary(
            {"schema_name": "ok", "tools": [{"name": "read_file"}], "tool_load_errors": []},
            home,
            save=True,
        )
        probe_snapshot = owner / "memory_archive" / "snapshots" / "context_bundles" / "2026-12-23" / "probe.json"
        bad_raw = b"{corrupt-json"
        bad_sha = hashlib.sha256(bad_raw).hexdigest()
        bad_manifest = owner / "memory_archive" / "snapshots" / "tool_manifests" / f"{bad_sha}.json"
        kept_files.write(bad_manifest, bad_raw)
        with pytest.raises(ToolManifestLoadError) as exc_info:
            load_bundle_tool_manifest(
                {"tool_manifest": {"manifest_sha256": bad_sha, "manifest_ref": str(bad_manifest)}},
                snapshot_path=probe_snapshot,
            )
        assert exc_info.value.code == "tool_manifest_file_invalid"
        kept_files.remove(bad_manifest)
        assert load_bundle_tool_manifest({"tool_manifest": good_summary}, snapshot_path=probe_snapshot)["tools"] == [
            {"name": "read_file"}
        ]

        # 2. 保留期按 key 翻页清理：旧 runtime_fact、旧 context_bundle、无引用的旧 tool_manifest 全数清理，新行保留
        old_ts = 1_700_000_000.0
        now_ts = 1_710_000_000.0
        old_ns = int(old_ts * 1_000_000_000)
        fresh_ns = int((now_ts - 60) * 1_000_000_000)

        # 写入 15 条事实（前 3 条过期且在最近 12 条 locator 保护窗口之外，后 12 条为近期保留）
        for idx in range(15):
            stamp_ns = old_ns if idx < 3 else fresh_ns + idx
            write_runtime_fact_source(
                RuntimeFactSourceRequest(
                    root=owner,
                    request_id=f"fact-{idx:02d}",
                    run_id=f"run-{idx:02d}",
                    task_id=f"task-{idx:02d}",
                    user_prompt="retire test",
                    phase="final",
                    status="completed",
                )
            )
            p = owner / "memory_archive" / "runtime_facts" / f"fact-{idx:02d}" / "task.json"
            kept_files.write(p, kept_files.read(p), mtime_ns=stamp_ns)

        lane_cursor: dict = {}
        for _ in range(10):
            lane_req = StorageLaneRequest(
                kind="tool_outputs",
                home=home,
                now=now_ts,
                cursor=lane_cursor,
                budget=StorageLaneBudget(max_items=4, max_bytes=1_000_000, deadline=time.monotonic() + 5.0),
                legal_hold=False,
                include_global_indexes=False,
                pressure=None,
                commit=None,
                config=SimpleNamespace(
                    tool_output_completed_retention_days=7,
                    retention_scan_slice_entries=2,
                ),
            )
            rep = maintain_owner_tool_outputs_lane(lane_req)
            lane_cursor = rep["cursor"]
            if rep["complete"]:
                break
        assert not kept_files.exists(owner / "memory_archive" / "runtime_facts" / "fact-00" / "task.json")
        assert not kept_files.exists(owner / "memory_archive" / "runtime_facts" / "fact-01" / "task.json")
        assert not kept_files.exists(owner / "memory_archive" / "runtime_facts" / "fact-02" / "task.json")
        assert kept_files.exists(owner / "memory_archive" / "runtime_facts" / "fact-14" / "task.json")

        old_bundle_res = build_main_context_bundle(
            MainContextBundleRequest(
                root=workspace,
                home_paths=home,
                user_prompt="old bundle",
                request_id="old-b",
                tool_runtime_snapshot=snapshot,
                save=True,
            )
        )
        old_bundle_path = Path(old_bundle_res.json_path)
        kept_files.write(old_bundle_path, kept_files.read(old_bundle_path), mtime_ns=old_ns)
        orphan_manifest = owner / "memory_archive" / "snapshots" / "tool_manifests" / ("e" * 64 + ".json")
        kept_files.write(orphan_manifest, b"{}", mtime_ns=old_ns)

        fresh_bundle_res = build_main_context_bundle(
            MainContextBundleRequest(
                root=workspace,
                home_paths=home,
                user_prompt="fresh bundle",
                request_id="fresh-b",
                tool_runtime_snapshot=snapshot,
                save=True,
            )
        )
        fresh_bundle_path = Path(fresh_bundle_res.json_path)
        kept_files.write(fresh_bundle_path, kept_files.read(fresh_bundle_path), mtime_ns=fresh_ns)

        ret_service = MemoryRetentionService(
            home_paths=home,
            candidates=CandidateService(home.owner_memory_candidates_jsonl),
        )
        for _ in range(3):  # 清理分片做，快照和清单不一定在同一片里
            applied = ret_service.apply(now=datetime.fromtimestamp(now_ts, tz=timezone.utc))
            assert applied.ok is True
        assert not kept_files.exists(old_bundle_path)
        assert not kept_files.exists(orphan_manifest)
        assert kept_files.exists(fresh_bundle_path)

        # 3. 写入遥测后破坏 runtime.db 的二级索引页，验证按 rowid 抢救后 runtime_fact_locators 与 telemetry_* 零丢失
        inspector = TaskCallInspector(owner, owner_id=owner_id)
        inspector.upsert_task_call({"task_id": "salvage-task", "title": "按rowid抢救", "started_at": 9.0})
        inspector.append_round("salvage-task", {"round_id": "salvage-r1", "prompt_tokens": 42}, include_rounds=False)
        kept_files.close_connections(owner, scope="user")

        db_path = owner / "runtime.db"
        with closing(sqlite3.connect(db_path)) as raw_conn:
            raw_conn.execute(
                "INSERT INTO tasks(task_id, owner_id, created_at, updated_at) VALUES ('t-salvage', ?, 1.0, 1.0)",
                (owner_id,),
            )
            raw_conn.commit()
            raw_conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            idx_page = raw_conn.execute(
                "SELECT rootpage FROM sqlite_master WHERE type='index' AND rootpage > 0 LIMIT 1"
            ).fetchone()[0]
            page_size = raw_conn.execute("PRAGMA page_size").fetchone()[0]

        corrupted = bytearray(db_path.read_bytes())
        offset = (int(idx_page) - 1) * int(page_size)
        corrupted[offset : offset + 64] = b"\xff" * 64
        db_path.write_bytes(bytes(corrupted))

        report = recover_runtime_database(db_path, expected_identity=runtime_db_identity(db_path))
        assert report["status"] in {"recovered", "healthy"}
        assert kept_files.exists(fresh_bundle_path)
        rescued = TaskCallInspector(owner, owner_id=owner_id).get_task_call("salvage-task")
        assert rescued["title"] == "按rowid抢救"
        assert rescued["rounds"][0]["prompt_tokens"] == 42
    finally:
        kept_files.close_connections(owner, scope="user")
