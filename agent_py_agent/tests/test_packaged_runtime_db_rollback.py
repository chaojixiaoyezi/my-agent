"""C2 打包合同回归测试：验证无源码私有发行包内 CLI 入口执行离线转换与旧版重放一致性。"""

from __future__ import annotations

import errno
import hashlib
import importlib.util
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import sysconfig
import tarfile
import uuid
import zipfile
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.common.nofollow_fs import write_chunks_atomic_beneath
from agent_py_agent.agent.observability import task_call_retention
from agent_py_agent.agent.observability.task_call_inspector import TaskCallInspector
from agent_py_agent.agent.runtime_db.managed_operation_store import ManagedOperationStore
from agent_py_agent.agent.runtime_db.recovery_guard import RuntimeDatabaseDeferred
from agent_py_agent.agent.runtime_db.repository import RuntimeRepository
from agent_py_agent.agent.tooling.models import ToolHandlerOutcome
from agent_py_agent.agent.tooling.tool_operation_coordinator import (
    ToolOperationExecutionRequest,
    execute_tool_operation,
)
from agent_py_agent.agent.workflows.datasource_runtime import sdk_preload_bootstrap
from agent_py_agent.cli import prepare_runtime_db_rollback as rollback_cli
from scripts.private_release import build, installer

_WORKTREE_ROOT = Path(__file__).resolve().parents[2]
_ROLLBACK_SRC = Path(os.environ.get("MY_AGENT_ROLLBACK_SRC", "/private/tmp/upgrade_probe_astra/old_src"))
_SOURCE_CLI_PATH = _WORKTREE_ROOT / "scripts" / "prepare_runtime_db_rollback.py"
_RECEIPT_KEYS = (
    "state",
    "owner",
    "prior_generation",
    "checked",
    "converted",
    "remaining",
    "cursor",
    "error_code",
    "effect_outcome",
    "next_action",
    "gateway_projections",
)


@pytest.mark.parametrize("owner_id", ["local/main", "providers/feishu/users/ou_rollback"])
@pytest.mark.parametrize(
    ("error", "prior_effect", "expected_effect", "reason"),
    [
        (BlockingIOError(), "not_started", "not_started", "BlockingIOError"),
        (ValueError("TASK_PACK_INDEX_REPLACED"), "not_started", "not_started", "TASK_PACK_INDEX_REPLACED"),
        (RuntimeDatabaseDeferred("lock_busy"), "committed", "partial", "lock_busy"),
    ],
)
def test_task_call_pack_prewrite_failure_reports_actual_effect(
    tmp_path, monkeypatch, owner_id, error, prior_effect, expected_effect, reason,
):
    owner = tmp_path / "owners" / owner_id
    monkeypatch.setattr(rollback_cli, "_task_call_pack_present", lambda *_args, **_kwargs: True)

    def reject_pack(_owner, **_kwargs):
        raise error

    monkeypatch.setattr(rollback_cli, "downgrade_task_call_pack_for_rollback", reject_pack)
    receipt = {"state": "ready", "effect_outcome": prior_effect, "next_action": ""}
    rollback_cli._prepare_task_call_pack(owner, receipt, apply=True)
    assert receipt["state"] == "refused"
    assert receipt["error_code"] == "TASK_CALL_PACK_ROLLBACK_BLOCKED"
    assert receipt["effect_outcome"] == expected_effect
    assert reason in receipt["next_action"]


@pytest.mark.parametrize("owner_id", ["local/main", "providers/feishu/users/ou_rollback"])
@pytest.mark.parametrize("error", [BlockingIOError(), ValueError("TASK_PACK_INDEX_REPLACED")])
def test_task_call_pack_late_failure_reports_published_loose_file(tmp_path, monkeypatch, owner_id, error):
    owner = tmp_path / "owners" / owner_id
    parts = ("data", "telemetry", "task_calls", "task.json")
    target = owner.joinpath(*parts)
    target.parent.mkdir(parents=True)
    target.write_bytes(b'{"revision": 1}')
    monkeypatch.setattr(rollback_cli, "_task_call_pack_present", lambda *_args, **_kwargs: True)

    def reject_after_restore(owner_home):
        write_chunks_atomic_beneath(owner_home, parts, [b'{"revision": 2}'])
        raise error

    monkeypatch.setattr(rollback_cli, "downgrade_task_call_pack_for_rollback", reject_after_restore)
    receipt = {"state": "ready", "effect_outcome": "not_started", "next_action": ""}
    rollback_cli._prepare_task_call_pack(owner, receipt, apply=True)
    assert receipt["state"] == "refused"
    assert receipt["effect_outcome"] == "partial"
    assert target.read_bytes() == b'{"revision": 2}'


@pytest.mark.parametrize("owner_id", ["local/main", "providers/feishu/users/ou_rollback"])
@pytest.mark.parametrize(
    ("fault", "expected_effect"),
    [("temp-write", "not_started"), ("temp-fsync", "not_started"), ("directory-fsync", "partial")],
)
def test_task_call_pack_restore_reports_only_published_loose_file(tmp_path, monkeypatch, owner_id, fault, expected_effect):
    owner = tmp_path / "owners" / owner_id
    owner.mkdir(parents=True)
    task_id = "rollback-publication"
    inspector = TaskCallInspector(owner, owner_id=owner_id)
    inspector.upsert_task_call({"task_id": task_id, "started_at": 1})

    loose = owner.joinpath(*task_call_retention._LEGACY)
    loose.mkdir(parents=True, exist_ok=True)
    os.utime(loose, (1, 1))
    loose_stat = loose.stat()
    initial_mtime = loose_stat.st_mtime_ns
    loose_identity = (loose_stat.st_dev, loose_stat.st_ino)
    target = loose / f"{task_id}.json"
    temp_pattern = f".{target.name}.tmp-*"
    index = owner.joinpath(*task_call_retention._PACK_INDEX)
    segments = owner.joinpath(*task_call_retention._SEGMENTS)
    assert task_call_retention._has_pack_index(owner)
    task_before = task_call_retention.read_task_metadata(owner, task_id, owner_id=owner_id)
    segments_before = {p.name: p.read_bytes() for p in segments.glob("*.jsonl")}
    assert segments_before and not target.exists()

    def file_identity(fd):
        info = os.fstat(fd)
        return info.st_dev, info.st_ino

    def is_temp(fd):
        temporary = next(loose.glob(temp_pattern), None)
        if temporary is None:
            return False
        info = temporary.stat()
        return file_identity(fd) == (info.st_dev, info.st_ino)

    faults = []
    original_write, original_fsync = os.write, os.fsync

    def fail_write(fd, data):
        if fault == "temp-write" and is_temp(fd):
            faults.append(fault)
            raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))
        return original_write(fd, data)

    def fail_fsync(fd):
        if fault == "temp-fsync" and is_temp(fd):
            faults.append(fault)
            raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))
        if fault == "directory-fsync" and file_identity(fd) == loose_identity and target.is_file():
            faults.append(fault)
            raise OSError(errno.EIO, os.strerror(errno.EIO))
        return original_fsync(fd)

    with monkeypatch.context() as patch:
        patch.setattr(os, "write", fail_write)
        patch.setattr(os, "fsync", fail_fsync)
        receipt = {"state": "ready", "effect_outcome": "not_started", "next_action": ""}
        rollback_cli._prepare_task_call_pack(owner, receipt, apply=True)

    assert faults == [fault]
    assert receipt["state"] == "refused"
    assert receipt["error_code"] == "TASK_CALL_PACK_ROLLBACK_BLOCKED"
    assert receipt["effect_outcome"] == expected_effect
    assert receipt["task_call_pack"]["restored"] == 0
    assert receipt["task_call_pack"]["complete"] is False
    assert loose.stat().st_mtime_ns != initial_mtime
    assert not list(loose.glob(temp_pattern))
    if expected_effect == "partial":
        restored = json.loads(target.read_bytes())
        assert (restored["owner_id"], restored["task_id"]) == (owner_id, task_id)
    else:
        assert not target.exists()
    assert task_call_retention._has_pack_index(owner)
    assert task_call_retention.read_task_metadata(owner, task_id, owner_id=owner_id) == task_before
    assert {p.name: p.read_bytes() for p in segments.glob("*.jsonl")} == segments_before
    assert not list(index.parent.glob("task_calls_rollback.*"))


@pytest.mark.parametrize("owner_id", ["local/main", "providers/feishu/users/ou_rollback"])
@pytest.mark.parametrize("remove", [False, True], ids=["replaced", "removed"])
def test_task_call_pack_index_change_before_any_write(tmp_path, monkeypatch, owner_id, remove):
    owner = tmp_path / "owners" / owner_id
    parts = ("data", "telemetry", "task_calls.sqlite3")
    index = owner.joinpath(*parts)
    index.parent.mkdir(parents=True)
    index.write_bytes(b"original index")
    monkeypatch.setattr(rollback_cli, "_task_call_pack_present", lambda *_args, **_kwargs: True)

    def reject_after_substitution(owner_home):
        if remove:
            index.unlink()
        else:
            write_chunks_atomic_beneath(owner_home, parts, [b"external replacement"])
        raise ValueError("TASK_PACK_INDEX_REPLACED")

    monkeypatch.setattr(rollback_cli, "downgrade_task_call_pack_for_rollback", reject_after_substitution)
    receipt = {"state": "ready", "effect_outcome": "not_started", "next_action": ""}
    rollback_cli._prepare_task_call_pack(owner, receipt, apply=True)
    assert receipt["state"] == "refused"
    assert receipt["effect_outcome"] == "not_started"
    assert "TASK_PACK_INDEX_REPLACED" in receipt["next_action"]


@pytest.mark.parametrize("owner_id", ["local/main", "providers/feishu/users/ou_rollback"])
def test_task_call_pack_postwrite_probe_failure_reports_partial(tmp_path, monkeypatch, owner_id):
    owner = tmp_path / "owners" / owner_id

    def probe(_owner, *, apply):
        if not apply:
            raise RuntimeDatabaseDeferred("connection_generation_conflict")
        return True

    monkeypatch.setattr(rollback_cli, "_task_call_pack_present", probe)
    monkeypatch.setattr(
        rollback_cli, "downgrade_task_call_pack_for_rollback",
        lambda _owner, **_kwargs: {"restored": 0, "complete": True, "archived_pack": "archive"},
    )
    receipt = {"state": "ready", "effect_outcome": "not_started", "next_action": ""}
    rollback_cli._prepare_task_call_pack(owner, receipt, apply=True)
    assert receipt["state"] == "refused"
    assert receipt["effect_outcome"] == "partial"
    assert "connection_generation_conflict" in receipt["next_action"]


@pytest.mark.parametrize("owner_id", ["local/main", "providers/feishu/users/ou_rollback"])
@pytest.mark.parametrize("has_index", [True, False], ids=["prepared-index", "no-index"])
def test_task_call_pack_archive_directory_survives_sync_failure(tmp_path, monkeypatch, owner_id, has_index):
    owner = tmp_path / "owners" / owner_id
    index_path = owner.joinpath(*task_call_retention._PACK_INDEX)
    owner.joinpath(*task_call_retention._SEGMENTS).mkdir(parents=True)
    if has_index:
        with task_call_retention._pack_db(owner, write=True) as index:
            index.execute(
                "INSERT INTO progress VALUES (?,?)",
                (task_call_retention._ROLLBACK_PREPARED,
                 json.dumps(["task_calls_rollback." + "a" * 32, True, {"complete": True}])),
            )
    original_fsync = os.fsync
    telemetry_inode = index_path.parent.stat().st_ino

    def refuse_archive_sync(fd):
        if (os.fstat(fd).st_ino == telemetry_inode
                and next(index_path.parent.glob("task_calls_rollback.*"), None) is not None):
            raise OSError("interrupted after archive directory creation")
        original_fsync(fd)

    monkeypatch.setattr(task_call_retention.os, "fsync", refuse_archive_sync)
    receipt = {"state": "ready", "effect_outcome": "not_started", "next_action": ""}
    rollback_cli._prepare_task_call_pack(owner, receipt, apply=True)
    assert receipt["state"] == "refused"
    assert receipt["effect_outcome"] == "partial"
    [archive] = index_path.parent.glob("task_calls_rollback.*")
    assert archive.is_dir()
    assert not next(archive.iterdir(), None)
    assert task_call_retention._has_pack_index(owner) == has_index
    assert owner.joinpath(*task_call_retention._SEGMENTS).is_dir()


@pytest.mark.parametrize("owner_id", ["local/main", "providers/feishu/users/ou_rollback"])
def test_task_call_pack_pending_segment_inplace_write_survives_sync_failure(tmp_path, monkeypatch, owner_id):
    owner = tmp_path / "owners" / owner_id
    segment_name = "day-2026-12-04-0000000000000001.jsonl"
    segment = owner.joinpath(*task_call_retention._SEGMENTS, segment_name)
    segment.parent.mkdir(parents=True)
    with task_call_retention._pack_db(owner, write=True) as index:
        index.execute(
            "INSERT INTO progress VALUES (?,?)",
            (task_call_retention._PENDING_PUBLICATION, json.dumps([segment_name, 0, 1])),
        )
    segment.write_bytes(b"0")

    def refuse_after_marking_publication(_owner):
        with segment.open("r+b") as handle:
            os.pwrite(handle.fileno(), b"1", 0)
        raise OSError("interrupted during segment fsync")

    monkeypatch.setattr(rollback_cli, "downgrade_task_call_pack_for_rollback", refuse_after_marking_publication)
    receipt = {"state": "ready", "effect_outcome": "not_started", "next_action": ""}
    rollback_cli._prepare_task_call_pack(owner, receipt, apply=True)
    assert receipt["state"] == "refused"
    assert receipt["effect_outcome"] == "partial"
    assert segment.read_bytes() == b"1"


@pytest.mark.parametrize("owner_id", ["local/main", "providers/feishu/users/ou_rollback"])
@pytest.mark.parametrize("apply", [False, True])
@pytest.mark.parametrize(
    ("has_index", "suffix"),
    [
        (True, "-journal"), (True, "-wal"), (True, "-shm"),
        (False, "-journal"), (False, "-wal"), (False, "-shm"), (False, ""),
    ],
)
def test_task_call_pack_refusal_explains_recovery(tmp_path, owner_id, apply, suffix, has_index):
    owner = tmp_path / "owners" / owner_id
    owner.mkdir(parents=True)
    inspector = TaskCallInspector(owner, owner_id=owner_id)
    inspector.upsert_task_call({"task_id": "rollback-sidecar", "started_at": 1})
    task_call_retention.export_task_calls_sqlite_for_rollback(owner)
    index = owner.joinpath(*task_call_retention._PACK_INDEX)
    index_before = index.read_bytes()
    assert index_before.startswith(b"SQLite format 3\x00")
    if not has_index:
        index.unlink()
    sidecar = index.with_name(index.name + suffix) if suffix else None
    if sidecar is not None:
        sidecar.write_bytes(b"retained sidecar")
    segments = owner.joinpath(*task_call_retention._SEGMENTS)
    segments_before = {p.name: p.read_bytes() for p in segments.glob("*.jsonl")}
    assert segments_before

    receipt = {"state": "ready", "effect_outcome": "not_started", "next_action": ""}
    rollback_cli._prepare_task_call_pack(owner, receipt, apply=apply)
    assert receipt["state"] == "refused"
    assert receipt["error_code"] == "TASK_CALL_PACK_ROLLBACK_BLOCKED"
    assert receipt["effect_outcome"] == "not_started"
    action = receipt["next_action"]
    if has_index:
        assert "task_pack_index_sidecar_present" in action
        assert "mode=rw" in action
        assert index.read_bytes() == index_before
    else:
        assert "task_pack_index_missing" in action
        assert "同一代" in action
        assert "一致备份" in action
        assert not index.exists()
    assert "离线" in action
    if sidecar is not None:
        assert sidecar.read_bytes() == b"retained sidecar"
    assert {p.name: p.read_bytes() for p in segments.glob("*.jsonl")} == segments_before


def _isolated_env(
    base_dir: Path,
    *,
    home_name: str = "subproc_home",
    pythonpath: Path | None = None,
) -> dict[str, str]:
    sub_home = base_dir / home_name
    sub_tmp = base_dir / f"{home_name}_tmp"
    sub_home.mkdir(parents=True, exist_ok=True)
    sub_tmp.mkdir(parents=True, exist_ok=True)
    env = {
        key: value
        for key, value in os.environ.items()
        if key not in {"PYTHONPATH", "PYTHON_GIL", "HOME", "MY_AGENT_HOME", "TMPDIR"}
    }
    env["HOME"] = str(sub_home)
    env["MY_AGENT_HOME"] = str(sub_home)
    env["TMPDIR"] = str(sub_tmp)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    if pythonpath is not None:
        env["PYTHONPATH"] = str(pythonpath)
    return env


def _sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _copy_checkout_for_wheel(dst: Path) -> None:
    """将当前工作树源码与脚本复制到隔离临时目录，避免在源目录生成构建产物。"""
    dst.mkdir(parents=True, exist_ok=True)
    for filename in ("pyproject.toml", "setup.py", "package_boundary_policy.py", "README.md", "LICENSE", "NOTICE"):
        src = _WORKTREE_ROOT / filename
        if src.is_file():
            shutil.copy2(src, dst / filename)

    def _ignore_agent(directory: str, names: list[str]) -> set[str]:
        rel = Path(directory).relative_to(_WORKTREE_ROOT)
        ignored: set[str] = set()
        for name in names:
            if (
                name in {"__pycache__", ".pytest_cache", ".ruff_cache"}
                or name.endswith((".pyc", ".pyo"))
                or (rel == Path("agent_py_agent") and name in {"tests", "data", "memory", "memory_archive"})
            ):
                ignored.add(name)
        return ignored

    shutil.copytree(_WORKTREE_ROOT / "agent_py_agent", dst / "agent_py_agent", ignore=_ignore_agent)
    shutil.copytree(
        _WORKTREE_ROOT / "scripts",
        dst / "scripts",
        ignore=lambda _dir, names: {
            n for n in names if n in {"__pycache__", ".pytest_cache"} or n.endswith((".pyc", ".pyo"))
        },
    )


def _find_wheel_builder() -> tuple[list[str], dict[str, str]]:
    """查找可用于构建纯 Python wheel 的解释器与环境变量（兼容无 setuptools 的 3.14t venv）。"""
    probe_code = "import setuptools, wheel; print('ok')"
    candidates: list[list[str]] = [[sys.executable]]
    for candidate_name in ("python3.14", "python3", "/opt/homebrew/bin/python3"):
        resolved = shutil.which(candidate_name) if not candidate_name.startswith("/") else candidate_name
        if resolved and Path(resolved).is_file():
            candidates.append([resolved])

    for cmd in candidates:
        env = {
            k: v
            for k, v in os.environ.items()
            if k not in {"PYTHONPATH", "PYTHONHOME", "PYTHON_GIL"}
        }
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        if cmd[0] == sys.executable and "PYTHONPATH" in os.environ:
            env["PYTHONPATH"] = os.environ["PYTHONPATH"]
        proc = subprocess.run(
            [*cmd, "-c", probe_code],
            capture_output=True,
            text=True,
            env=env,
            timeout=15,
            check=False,
        )
        if proc.returncode == 0:
            return cmd, env
    pytest.fail("未找到带 setuptools 与 wheel 的 Python 解释器来构建测试 wheel")


def _install_wheel_into_bundle_runtime(wheel_path: Path, runtime_dir: Path, python_layout: str) -> Path:
    """将构建好的 wheel 隔离安装到 bundle/runtime（不修改宿主 venv）。"""
    site_packages = runtime_dir / "lib" / python_layout / "site-packages"
    site_packages.mkdir(parents=True, exist_ok=True)
    env = _isolated_env(runtime_dir.parent, home_name="pip_install_home")
    if "PYTHONPATH" in os.environ:
        env["PYTHONPATH"] = os.environ["PYTHONPATH"]
    if importlib.util.find_spec("pip") is not None:
        proc = subprocess.run(
            [
                sys.executable,
                "-m",
                "pip",
                "install",
                "--ignore-installed",
                "--no-compile",
                "--no-deps",
                "--prefix",
                str(runtime_dir),
                str(wheel_path),
            ],
            capture_output=True,
            text=True,
            env=env,
            timeout=60,
            check=False,
        )
        if proc.returncode == 0 and (site_packages / "agent_py_agent").is_dir():
            return site_packages / "agent_py_agent"

    # 若运行环境未带 pip，按标准 wheel 结构解包纯 Python 载荷与发行元数据。
    with zipfile.ZipFile(wheel_path) as zf:
        for member in zf.infolist():
            if member.is_dir():
                continue
            rel = Path(member.filename)
            if rel.parts and rel.parts[0].endswith(".data") and len(rel.parts) >= 3 and rel.parts[1] == "data":
                target = runtime_dir.joinpath(*rel.parts[2:])
            else:
                target = site_packages / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(zf.read(member))
    return site_packages / "agent_py_agent"


def _prepare_isolated_runtime_interpreter(runtime_dir: Path, probe_dir: Path) -> None:
    """准备不带外链且满足 build.py 与 -I -B 隔离导入的随包 python3。"""
    base_exe = Path(getattr(sys, "_base_executable", "") or sys.executable).resolve()
    bin_dir = runtime_dir / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    target_py = bin_dir / "python3"
    shutil.copy2(base_exe, target_py)
    target_py.chmod(0o755)
    (runtime_dir / "pyvenv.cfg").write_text(
        f"home = {base_exe.parent}\ninclude-system-site-packages = false\n",
        encoding="utf-8",
    )
    probe = subprocess.run(
        [str(target_py), "-I", "-B", "-c", "import sys; print(sys.prefix)"],
        cwd=str(probe_dir),
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    if probe.returncode == 0 and Path(probe.stdout.strip()).resolve() == runtime_dir.resolve():
        return
    # 动态链接的解释器迁移后需要在包内找到同源 libpython。
    lib_dir = runtime_dir / "lib"
    lib_dir.mkdir(parents=True, exist_ok=True)
    base_lib = base_exe.parent.parent / "lib"
    if base_lib.is_dir():
        shared_pattern = "libpython*.dylib" if sys.platform == "darwin" else "libpython*.so*"
        for shared in base_lib.glob(shared_pattern):
            dest = lib_dir / shared.name
            if not dest.exists() and shared.is_file():
                shutil.copy2(shared, dest)
    reprobe = subprocess.run(
        [str(target_py), "-I", "-B", "-c", "import sys; print(sys.prefix)"],
        cwd=str(probe_dir),
        capture_output=True,
        text=True,
        timeout=15,
        check=True,
    )
    assert Path(reprobe.stdout.strip()).resolve() == runtime_dir.resolve()


def _build_sourceless_private_bundle(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[Path, Path, str, str]:
    """从工作树隔离构建 production wheel 与无源码离线归档，返回 (wheel, archive, wheel_sha, archive_sha)。"""
    checkout = tmp_path / "checkout"
    _copy_checkout_for_wheel(checkout)
    assert (checkout / "scripts" / "prepare_runtime_db_rollback.py").is_file()
    assert (checkout / "agent_py_agent" / "cli" / "prepare_runtime_db_rollback.py").is_file()

    commit = "e5b2fd4f08708560a3b85d2e50bbedac320ddb1f"
    builder_cmd, builder_env = _find_wheel_builder()
    builder_env["MY_AGENT_GIT_SHA"] = commit
    dist_dir = tmp_path / "wheel_dist"
    subprocess.run(
        [*builder_cmd, "setup.py", "bdist_wheel", "--dist-dir", str(dist_dir)],
        cwd=str(checkout),
        env=builder_env,
        capture_output=True,
        text=True,
        timeout=90,
        check=True,
    )
    wheel_path, = dist_dir.glob("*.whl")
    wheel_sha = _sha256_file(wheel_path)
    with zipfile.ZipFile(wheel_path) as zf:
        wheel_names = set(zf.namelist())
    assert "agent_py_agent/cli/prepare_runtime_db_rollback.py" in wheel_names
    assert "agent_py_agent/agent/runtime_db/rollback_tool_results.py" in wheel_names
    assert "scripts/prepare_runtime_db_rollback.py" not in wheel_names

    python_layout = "python3.14t" if sysconfig.get_config_var("Py_GIL_DISABLED") else "python3.14"
    bundle_root = tmp_path / "stage" / "bundle"
    runtime_dir = bundle_root / "runtime"
    package_dir = _install_wheel_into_bundle_runtime(wheel_path, runtime_dir, python_layout)
    probe_dir = tmp_path / "interpreter_probe"
    probe_dir.mkdir(parents=True, exist_ok=True)
    _prepare_isolated_runtime_interpreter(runtime_dir, probe_dir)

    (bundle_root / "native" / "lib").mkdir(parents=True, exist_ok=True)
    (bundle_root / "native" / "bwrap").write_bytes(b"synthetic bwrap")
    (bundle_root / "native" / "lib" / "libfixture.so").write_bytes(b"synthetic library")
    (bundle_root / "native" / "PROVENANCE.txt").write_text("synthetic provenance", encoding="utf-8")
    helper = bytearray(64)
    helper[:7] = b"\x7fELF\x02\x01\x01"
    helper[18:20] = (62).to_bytes(2, "little")
    (bundle_root / "native" / "my-agent-sandbox-helper.linux-x86_64").write_bytes(helper)
    (bundle_root / "native" / "feishu-cli-host.linux-x86_64").write_bytes(b"synthetic backend")
    lark_dir = bundle_root / "native" / "lark_cli"
    lark_dir.mkdir(parents=True, exist_ok=True)
    (lark_dir / "release.json").write_text('{"version":"fixture"}', encoding="utf-8")

    output_dir = tmp_path / "archive_out"
    # 测试解释器没装 SQLite/JSON 修复模块；这道门由 test_native_repairs.py 单独验证。
    monkeypatch.setattr(build, "require_repaired_modules", lambda root: None)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "build",
            "--bundle",
            str(bundle_root),
            "--helpers",
            str(checkout / "scripts" / "private_release"),
            "--output",
            str(output_dir),
            "--version",
            "0.3.0-pkg-c2.1",
            "--base-commit",
            commit,
            "--commit",
            commit,
            "--source-sha256",
            "0" * 64,
        ],
    )
    assert build.main() == 0
    assert (package_dir / "cli" / "prepare_runtime_db_rollback.pyc").is_file()
    assert not (package_dir / "cli" / "prepare_runtime_db_rollback.py").exists()

    archive_path = output_dir / "my-agent-0.3.0-pkg-c2.1-linux-x86_64.tar.gz"
    assert archive_path.is_file()
    archive_sha = _sha256_file(archive_path)
    return wheel_path, archive_path, wheel_sha, archive_sha


def _seed_owner(base: Path, name: str, *, prior_gen: str = "0") -> tuple[Path, RuntimeRepository, ManagedOperationStore, str]:
    owner_home = base / name
    owner_home.mkdir(parents=True, exist_ok=True)
    repo = RuntimeRepository(owner_home / "runtime.db")
    if prior_gen in {"0", "1"}:
        with repo._runtime_connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                "INSERT INTO metadata(key, value) VALUES ('schema_generation', ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (prior_gen,),
            )
            conn.commit()
    chain = repo.record_run_creation(
        owner_id="owner-a",
        goal="c2-packaged-rollback",
        conversation_task_id="task-a",
        thread_id="thread-a",
        run_id="run-a",
        role="assistant",
    )
    return owner_home, repo, ManagedOperationStore(repo), str(chain["attempt_id"])


def _run_big_op(
    store: ManagedOperationStore,
    attempt_id: str,
    operation_id: str,
    *,
    output: str,
    result_envelope: dict,
    redacted_input: dict,
    ok: bool = True,
    effect_outcome: str = "",
    effect_source_ref: str = "tx://pkg/1",
) -> None:
    def invoke():
        return ToolHandlerOutcome(
            tool="synthetic_write",
            ok=ok,
            output=output,
            result_envelope=dict(result_envelope),
            effect_outcome=effect_outcome,
            effect_source_ref=effect_source_ref,
            error_code="" if ok else "TOOL_FAILED",
        )

    res = execute_tool_operation(
        ToolOperationExecutionRequest(
            store=store,
            store_required=True,
            owner_id="owner-a",
            run_id="run-a",
            task_id="task-a",
            operation_id=operation_id,
            tool_name="synthetic_write",
            args_hash=f"args-{operation_id}",
            idempotency_key=f"key-{operation_id}",
            idempotency_scope="operation",
            idempotency_namespace="ns",
            timeout_seconds=30,
            invoke=invoke,
            attempt_id=attempt_id,
            redacted_input=dict(redacted_input),
            resource_scopes=("workspace:/tmp/file.txt",),
        )
    )
    assert res.ok is ok


def _apply_r1_fence(db_path: Path, *, prior: str) -> None:
    with closing(sqlite3.connect(db_path)) as conn:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            "INSERT INTO metadata(key, value) VALUES ('tool_result_blob_prior_schema_generation', ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (prior,),
        )
        conn.execute(
            "INSERT INTO metadata(key, value) VALUES ('tool_result_blob_generation_owner', 'tool_result_blob.v1') "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value"
        )
        conn.execute(
            "INSERT INTO metadata(key, value) VALUES ('schema_generation', '2') "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value"
        )
        conn.commit()
    with closing(sqlite3.connect(db_path)) as conn:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchall()


def _legacy_probe(owner_home: Path, attempt_id: str, operation_id: str, *, mode: str) -> dict:
    if not (_ROLLBACK_SRC / "agent_py_agent").is_dir():
        pytest.skip(f"MY_AGENT_ROLLBACK_SRC 不可用: {_ROLLBACK_SRC}")
    script = """
import json, sys
from pathlib import Path

rollback_src = Path(sys.argv[5]).resolve()
sys.path[:] = [
    p for p in sys.path
    if p not in ("", ".") and not ((Path(p).resolve() / "agent_py_agent").is_dir() and Path(p).resolve() != rollback_src)
]
sys.path.insert(0, str(rollback_src))

import agent_py_agent
assert Path(agent_py_agent.__file__).resolve().is_relative_to(rollback_src), (
    f"agent_py_agent shadowed: {agent_py_agent.__file__} != {rollback_src}"
)

from agent_py_agent.agent.runtime_db.repository import RuntimeRepository
from agent_py_agent.agent.runtime_db.managed_operation_store import ManagedOperationStore
from agent_py_agent.agent.tooling.models import ToolHandlerOutcome
from agent_py_agent.agent.tooling.tool_operation_coordinator import (
    ToolOperationExecutionRequest, execute_tool_operation,
)

owner_home = Path(sys.argv[1])
attempt_id = sys.argv[2]
operation_id = sys.argv[3]
mode = sys.argv[4]

handler_calls = 0
def fail_if_invoked():
    global handler_calls
    handler_calls += 1
    raise AssertionError("legacy replay must never invoke tool handler")

try:
    repo = RuntimeRepository(owner_home / "runtime.db")
    store = ManagedOperationStore(repo)
    if mode == "get":
        rec = store.get_tool_operation(owner_id="owner-a", run_id="run-a", operation_id=operation_id)
        print(json.dumps({
            "kind": "ok",
            "status": rec.status,
            "result": rec.result,
            "error_code": rec.error_code,
            "handler_calls": handler_calls,
        }, ensure_ascii=False))
    else:
        rec = store.get_tool_operation(owner_id="owner-a", run_id="run-a", operation_id=operation_id)
        out = execute_tool_operation(ToolOperationExecutionRequest(
            store=store,
            store_required=True,
            owner_id="owner-a",
            run_id="run-a",
            task_id="task-a",
            operation_id=operation_id,
            tool_name="synthetic_write",
            args_hash=f"args-{operation_id}",
            idempotency_key=f"key-{operation_id}",
            idempotency_scope="operation",
            idempotency_namespace="ns",
            timeout_seconds=30,
            invoke=fail_if_invoked,
            attempt_id=attempt_id,
            redacted_input=rec.result.get("redacted_input"),
        ))
        print(json.dumps({
            "kind": "ok",
            "ok": out.ok,
            "output": out.output,
            "result_envelope": out.result_envelope,
            "redacted_input": rec.result.get("redacted_input"),
            "error_code": out.error_code,
            "effect_outcome": out.effect_outcome,
            "effect_source_ref": out.effect_source_ref,
            "handler_executed": out.handler_executed,
            "handler_calls": handler_calls,
            "stored_status": rec.status,
        }, ensure_ascii=False))
except BaseException as exc:
    print(json.dumps({
        "kind": "error",
        "error_type": type(exc).__name__,
        "code": getattr(exc, "code", ""),
        "detail": str(exc),
        "handler_calls": handler_calls,
    }, ensure_ascii=False))
"""
    env = _isolated_env(owner_home.parent, home_name=f"legacy_{uuid.uuid4().hex[:6]}", pythonpath=_ROLLBACK_SRC)
    py_args = [sys.executable]
    if hasattr(sys, "_is_gil_enabled") and not sys._is_gil_enabled():
        py_args.extend(["-X", "gil=0"])
    proc = subprocess.run(
        [*py_args, "-c", script, str(owner_home), attempt_id, operation_id, mode, str(_ROLLBACK_SRC)],
        capture_output=True,
        text=True,
        cwd=str(owner_home),
        env=env,
        timeout=30,
        check=True,
    )
    lines = [line for line in proc.stdout.splitlines() if line.strip()]
    return json.loads(lines[-1])


def test_cli_module_and_source_script_share_exact_entrypoint(tmp_path):
    from agent_py_agent.cli import prepare_runtime_db_rollback as cli_mod
    from scripts import prepare_runtime_db_rollback as script_mod

    assert cli_mod.main is script_mod.main
    assert cli_mod.build_parser is script_mod.build_parser
    assert cli_mod.prepare_runtime_db_rollback is script_mod.prepare_runtime_db_rollback

    cli_opts = {opt for action in cli_mod.build_parser()._actions for opt in action.option_strings}
    assert {"--owner-home", "--apply", "--max-pages", "--page-size", "--max-bytes", "--gateway-root", "--skip-gateway"} <= cli_opts

    owner_home, repo, store, attempt = _seed_owner(tmp_path, "shared_owner", prior_gen="1")
    _run_big_op(
        store,
        attempt,
        "op-shared-1",
        output="shared-entry-" * 2000,
        result_envelope={"shared": True},
        redacted_input={"target": "shared"},
    )
    _apply_r1_fence(repo.db_path, prior="1")

    unrelated_cwd = tmp_path / "unrelated_cwd"
    unrelated_cwd.mkdir()
    gateway_root = tmp_path / "gateway"
    gateway_root.mkdir(mode=0o700)
    env = _isolated_env(tmp_path, home_name="script_env", pythonpath=_WORKTREE_ROOT)

    preview_proc = subprocess.run(
        [sys.executable, str(_SOURCE_CLI_PATH), "--owner-home", str(owner_home), "--gateway-root", str(gateway_root)],
        cwd=str(unrelated_cwd),
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert preview_proc.returncode == 0
    preview = json.loads(preview_proc.stdout)
    assert tuple(preview.keys()) == _RECEIPT_KEYS
    assert preview["state"] == "preview"
    assert preview["remaining"] == 1
    assert set(preview["gateway_projections"]) == {"root", "checked", "state"}
    assert preview["gateway_projections"]["root"] == str(gateway_root)

    refused_proc = subprocess.run(
        [sys.executable, str(_SOURCE_CLI_PATH), "--owner-home", str(tmp_path / "missing_owner")],
        cwd=str(unrelated_cwd),
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert refused_proc.returncode == 2
    refused = json.loads(refused_proc.stdout)
    assert tuple(refused.keys()) == _RECEIPT_KEYS
    assert refused["state"] == "refused"
    assert refused["error_code"] == "OWNER_HOME_INVALID"
    assert set(refused["gateway_projections"]) == {"root", "checked", "state"}


def test_packaged_sourceless_archive_executes_guide_rollback_and_legacy_replay(tmp_path, monkeypatch):
    _wheel_path, archive_path, _wheel_sha, _archive_sha = _build_sourceless_private_bundle(tmp_path, monkeypatch)

    extracted = tmp_path / "unpacked"
    with tarfile.open(archive_path) as tar:
        tar.extractall(extracted, filter="data")
    bundle = extracted / "bundle"
    manifest = json.loads((bundle / "release.json").read_text(encoding="utf-8"))
    python_layout = manifest["python_layout"]
    cli_pyc_rel = f"runtime/lib/{python_layout}/site-packages/agent_py_agent/cli/prepare_runtime_db_rollback.pyc"
    assert cli_pyc_rel in manifest["files"]
    assert not any(
        name.startswith(f"runtime/lib/{python_layout}/site-packages/agent_py_agent/cli/") and name.endswith(".py")
        for name in manifest["files"]
    )

    monkeypatch.setattr(installer.os, "uname", lambda: SimpleNamespace(machine="x86_64"))
    monkeypatch.setattr(installer, "active_processes", lambda _: [])
    install_prefix = tmp_path / "installed_prefix"
    installer.install(bundle, install_prefix)

    bundled_python = install_prefix / "current" / "runtime" / "bin" / "python3"
    assert bundled_python.is_file()
    ops_cwd = tmp_path / "non_checkout_ops_cwd"
    ops_cwd.mkdir()
    isolated_ops_env = _isolated_env(tmp_path, home_name="ops_env")

    # 1. 验证随包解释器在无 checkout 目录 + -I -B 下加载的是安装后的字节码模块。
    origin_proc = subprocess.run(
        [
            str(bundled_python),
            "-I",
            "-B",
            "-c",
            (
                "import json; "
                "from agent_py_agent.cli import prepare_runtime_db_rollback as cli; "
                "from agent_py_agent.agent.runtime_db import rollback_tool_results as lib; "
                "print(json.dumps({'cli': cli.__file__, 'lib': lib.__file__}))"
            ),
        ],
        cwd=str(ops_cwd),
        env=isolated_ops_env,
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
    )
    origins = json.loads(origin_proc.stdout)
    releases_root = (install_prefix / "releases").resolve()
    for mod_path_str in (origins["cli"], origins["lib"]):
        mod_path = Path(mod_path_str).resolve()
        assert mod_path.is_relative_to(releases_root)
        assert not mod_path.is_relative_to(_WORKTREE_ROOT.resolve())
        assert mod_path.suffix == ".pyc"

    # 固定脚本的启动代码在同一份安装里也要能用：包里没有 __init__.py，按名字找源码会让所有 Python 脚本起不来。
    script = ops_cwd / "check.py"
    script.write_text("from agent_py_agent.agent.workflows.runtime_sdk import emit_delivery_request\n"
                      "print(emit_delivery_request('库存只剩 3 件', request_key='low').message)\n", encoding="utf-8")
    ran = subprocess.run(
        [str(bundled_python), "-I", "-B", "-c", sdk_preload_bootstrap() + 'runpy.run_path(sys.argv.pop(1),run_name="__main__")',
         str(Path(origins["cli"]).resolve().parents[2]), str(script)],
        cwd=str(ops_cwd), env=isolated_ops_env, capture_output=True, text=True, timeout=30, check=False,
    )
    assert (ran.returncode, ran.stdout.strip()) == (0, "库存只剩 3 件"), ran.stderr

    # 2. 构造含两条外置大结果的升级盘，并复制独立离线副本。
    upgrade_owner, repo, store, attempt = _seed_owner(tmp_path, "upgrade_owner", prior_gen="0")
    out_ok = "packaged-ok-" * 3000
    env_ok = {"rows": [1, 2, 3], "meta": {"mode": "packaged"}}
    inp_ok = {"path": "a.txt", "secret": "[REDACTED]"}
    out_err = "packaged-err-" * 2500
    env_err = {"reason": "synthetic", "items": [4, 5]}
    inp_err = {"path": "b.txt", "secret": "[REDACTED]"}

    _run_big_op(
        store,
        attempt,
        "op-pkg-1",
        output=out_ok,
        result_envelope=env_ok,
        redacted_input=inp_ok,
        ok=True,
        effect_source_ref="tx://pkg/1",
    )
    _run_big_op(
        store,
        attempt,
        "op-pkg-2",
        output=out_err,
        result_envelope=env_err,
        redacted_input=inp_err,
        ok=False,
        effect_outcome="not_started",
        effect_source_ref="tx://pkg/2",
    )
    expected_ok_rec = store.get_tool_operation(owner_id="owner-a", run_id="run-a", operation_id="op-pkg-1")
    expected_err_rec = store.get_tool_operation(owner_id="owner-a", run_id="run-a", operation_id="op-pkg-2")
    _apply_r1_fence(repo.db_path, prior="0")

    upgrade_db_sha_before = _sha256_file(upgrade_owner / "runtime.db")
    segment_dir = upgrade_owner / "data" / "tool_operation_results" / "segments"
    with closing(sqlite3.connect(segment_dir / "index.sqlite3")) as index:
        assert index.execute("SELECT COUNT(DISTINCT sha256) FROM blobs").fetchone()[0] == 2
    upgrade_blob_shas_before = {
        p.relative_to(upgrade_owner).as_posix(): _sha256_file(p)
        for p in [segment_dir / "index.sqlite3", *segment_dir.glob("*.pack")]
    }
    assert any(name.endswith(".pack") for name in upgrade_blob_shas_before)

    offline_owner = tmp_path / "offline_owner"
    shutil.copytree(upgrade_owner, offline_owner)
    gateway_root = tmp_path / "offline_gateway"
    gateway_root.mkdir(mode=0o700)

    # 3. 转换前，真实旧版 3db9d1300 读取必须被代际门拒绝。
    pre_blocked = _legacy_probe(offline_owner, attempt, "op-pkg-1", mode="replay")
    assert pre_blocked["kind"] == "error" and pre_blocked["code"] == "STORE_SCHEMA_NEWER"
    assert pre_blocked["handler_calls"] == 0

    # 4. 使用指南原命令执行默认只读预览：必须输出 JSON 且不改盘。
    offline_db_before = _sha256_file(offline_owner / "runtime.db")
    preview_proc = subprocess.run(
        [
            str(bundled_python),
            "-I",
            "-B",
            "-m",
            "agent_py_agent.cli.prepare_runtime_db_rollback",
            "--owner-home",
            str(offline_owner),
            "--gateway-root",
            str(gateway_root),
        ],
        cwd=str(ops_cwd),
        env=isolated_ops_env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert preview_proc.returncode == 0
    preview = json.loads(preview_proc.stdout)
    assert tuple(preview.keys()) == _RECEIPT_KEYS
    assert preview["state"] == "preview"
    assert preview["prior_generation"] == "0"
    assert preview["checked"] == 2
    assert preview["converted"] == 0
    assert preview["remaining"] == 2
    assert preview["effect_outcome"] == "not_started"
    assert preview["error_code"] == ""
    assert set(preview["gateway_projections"]) == {"root", "checked", "state"}
    assert preview["gateway_projections"]["root"] == str(gateway_root)
    assert _sha256_file(offline_owner / "runtime.db") == offline_db_before

    # 5. 限页执行（partial）：转换 1 条、仍余 1 条，真实旧读者仍被代际门阻挡。
    partial_proc = subprocess.run(
        [
            str(bundled_python),
            "-I",
            "-B",
            "-m",
            "agent_py_agent.cli.prepare_runtime_db_rollback",
            "--owner-home",
            str(offline_owner),
            "--gateway-root",
            str(gateway_root),
            "--apply",
            "--page-size",
            "1",
            "--max-pages",
            "1",
        ],
        cwd=str(ops_cwd),
        env=isolated_ops_env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert partial_proc.returncode == 0
    partial = json.loads(partial_proc.stdout)
    assert tuple(partial.keys()) == _RECEIPT_KEYS
    assert partial["state"] == "partial"
    assert partial["converted"] == 1
    assert partial["remaining"] == 1
    assert partial["cursor"] != ""
    assert partial["effect_outcome"] == "partial"

    for op_id in ("op-pkg-1", "op-pkg-2"):
        mid_blocked = _legacy_probe(offline_owner, attempt, op_id, mode="replay")
        assert mid_blocked["kind"] == "error" and mid_blocked["code"] == "STORE_SCHEMA_NEWER"
        assert mid_blocked["handler_calls"] == 0

    # 6. 续跑完成（ready）：remaining==0 且恢复原 schema_generation=0。
    ready_proc = subprocess.run(
        [
            str(bundled_python),
            "-I",
            "-B",
            "-m",
            "agent_py_agent.cli.prepare_runtime_db_rollback",
            "--owner-home",
            str(offline_owner),
            "--gateway-root",
            str(gateway_root),
            "--apply",
            "--page-size",
            "1",
            "--max-bytes",
            "10485760",
        ],
        cwd=str(ops_cwd),
        env=isolated_ops_env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert ready_proc.returncode == 0
    ready = json.loads(ready_proc.stdout)
    assert tuple(ready.keys()) == _RECEIPT_KEYS
    assert ready["state"] == "ready"
    assert ready["prior_generation"] == "0"
    assert ready["converted"] == 1
    assert ready["remaining"] == 0
    assert ready["cursor"] == ""
    assert ready["effect_outcome"] == "committed"
    assert ready["error_code"] == ""
    assert set(ready["gateway_projections"]) == {"root", "checked", "state"}
    assert ready["gateway_projections"]["root"] == str(gateway_root)

    # 7. 真实旧版 3db9d1300 读取与重放：四字段完整一致且 handler_calls=0。
    for op_id, exp_rec, exp_out, exp_inp, exp_ref, exp_ok in (
        ("op-pkg-1", expected_ok_rec, out_ok, inp_ok, "tx://pkg/1", True),
        ("op-pkg-2", expected_err_rec, out_err, inp_err, "tx://pkg/2", False),
    ):
        got = _legacy_probe(offline_owner, attempt, op_id, mode="get")
        assert got["kind"] == "ok" and got["handler_calls"] == 0
        assert got["result"]["output"] == exp_out
        assert got["result"]["result_envelope"] == exp_rec.result["result_envelope"]
        assert got["result"]["redacted_input"] == exp_inp
        assert got["result"]["effect_source_ref"] == exp_ref
        assert "externalized" not in got["result"]

        replay = _legacy_probe(offline_owner, attempt, op_id, mode="replay")
        assert replay["kind"] == "ok" and replay["handler_calls"] == 0
        assert replay["handler_executed"] is False
        assert replay["ok"] is exp_ok
        assert replay["output"] == exp_out
        assert replay["redacted_input"] == exp_inp
        assert replay["effect_source_ref"] == exp_ref
        replayed_env = dict(replay["result_envelope"])
        assert replayed_env["tool_operation"]["action"] == "replay"
        assert replayed_env["tool_operation"]["replayed"] is True
        replayed_env.pop("tool_operation", None)
        expected_env = dict(exp_rec.result["result_envelope"])
        expected_env.pop("tool_operation", None)
        assert replayed_env == expected_env

    # 8. 错误目录返回退出码 2 与结构化 refused JSON；原升级盘摘要保持完全不变。
    refused_proc = subprocess.run(
        [
            str(bundled_python),
            "-I",
            "-B",
            "-m",
            "agent_py_agent.cli.prepare_runtime_db_rollback",
            "--owner-home",
            str(tmp_path / "does_not_exist"),
        ],
        cwd=str(ops_cwd),
        env=isolated_ops_env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert refused_proc.returncode == 2
    refused = json.loads(refused_proc.stdout)
    assert tuple(refused.keys()) == _RECEIPT_KEYS
    assert refused["state"] == "refused"
    assert refused["error_code"] == "OWNER_HOME_INVALID"
    assert set(refused["gateway_projections"]) == {"root", "checked", "state"}

    assert _sha256_file(upgrade_owner / "runtime.db") == upgrade_db_sha_before
    upgrade_blob_shas_after = {
        p.relative_to(upgrade_owner).as_posix(): _sha256_file(p)
        for p in [segment_dir / "index.sqlite3", *segment_dir.glob("*.pack")]
    }
    assert upgrade_blob_shas_after == upgrade_blob_shas_before
