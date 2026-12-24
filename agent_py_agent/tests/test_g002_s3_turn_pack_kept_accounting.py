"""任务 002 子代理 3 红测试（提交 4b7a57153 / fb2ef94f5 P1）：
turn_file_pack 保留计数失真（单件 .json 不可读在扫伴随 .md 时被重复计数、_write_page 早退丢弃发现阶段 page.kept），
且回执仅返回无类型裸整数 kept，未给出任何带类型的保留原因码。
"""
from __future__ import annotations

import errno
import os
import sqlite3
import time
from pathlib import Path

from agent_py_agent.agent.user_space import turn_file_pack
from agent_py_agent.agent.user_space.turn_file_pack import pack_turn_files_slice
from agent_py_agent.tests.test_fr_pack_bundles_facts import GRACE, _env, _turn


def _enforce_mode0_if_root(monkeypatch, target: Path) -> None:
    """root 进程默认绕过 chmod 000；在 root 环境下仅对 turn_file_pack 读取该 mode 000 目标显式返回 EACCES。"""
    if getattr(os, "geteuid", lambda: -1)() != 0:
        return
    resolved_target = target.resolve()
    real_read_leaf = turn_file_pack._read_leaf
    real_read_turn_file = turn_file_pack.read_turn_file

    def _is_unreadable() -> bool:
        try:
            return (os.stat(resolved_target).st_mode & 0o444) == 0
        except FileNotFoundError:
            return False

    def guarded_read_leaf(root, parts, name, *args, **kwargs):
        candidate = Path(root).joinpath(*parts, name).resolve()
        if candidate == resolved_target and _is_unreadable():
            raise PermissionError(errno.EACCES, "Permission denied", str(resolved_target))
        return real_read_leaf(root, parts, name, *args, **kwargs)

    def guarded_read_turn_file(path):
        if Path(path).resolve() == resolved_target and _is_unreadable():
            raise PermissionError(errno.EACCES, "Permission denied", str(resolved_target))
        return real_read_turn_file(path)

    monkeypatch.setattr(turn_file_pack, "_read_leaf", guarded_read_leaf)
    monkeypatch.setattr(turn_file_pack, "read_turn_file", guarded_read_turn_file)


def test_single_unreadable_bundle_json_not_double_counted_and_has_typed_reason(tmp_path, monkeypatch):
    from agent_py_agent.agent.user_space import kept_files

    with kept_files.writable_process_scope(False):
        env = _env(tmp_path, "local_main")
        bundle, markdown, _ = _turn(env, 0)
        assert bundle.is_file() and markdown.is_file()
        _enforce_mode0_if_root(monkeypatch, bundle)
        bundle.chmod(0)
        try:
            step = pack_turn_files_slice(env.home, {}, now=time.time() + GRACE + 60)
        finally:
            bundle.chmod(0o600)
        assert bundle.exists() and markdown.exists()
        # 仅 1 个原件不可读（bundle.json chmod 000），不应因伴随 .md 再次打开同一个 .json 而计为 2；且回执必须给带类型原因码
        has_typed_reason = (
            isinstance(step.get("kept"), dict)
            or bool(step.get("reason"))
            or bool(step.get("errors"))
            or bool(step.get("kept_reasons"))
        )
        kept_total = sum(step["kept"].values()) if isinstance(step.get("kept"), dict) else step.get("kept")
        assert kept_total == 1 and has_typed_reason, step


def test_export_pending_early_return_does_not_drop_discovery_kept_count(tmp_path, monkeypatch):
    from agent_py_agent.agent.user_space import kept_files

    with kept_files.writable_process_scope(False):
        env = _env(tmp_path, "local_main")
        bundle0, markdown0, _ = _turn(env, 0)
        markdown0.unlink()
        bundle1, _, _ = _turn(env, 1)
        now = time.time() + GRACE + 60
        # 先跑一次空片初始化 cursor['activated_ns']，再在 owner_state 中挂起 exporting 状态
        with sqlite3.connect(env.root / "owner_state.sqlite3") as db:
            activated_ns = int(db.execute("SELECT MIN(imported_at) FROM meta").fetchone()[0] * 1_000_000_000)
            db.execute("UPDATE meta SET state='exporting'")
            db.commit()
        _enforce_mode0_if_root(monkeypatch, bundle0)
        bundle0.chmod(0)
        try:
            step = pack_turn_files_slice(env.home, {"activated_ns": activated_ns}, now=now)
        finally:
            bundle0.chmod(0o600)
        assert step.get("reason") == "export_pending"
        assert bundle0.exists() and bundle1.exists()
        kept_val = step.get("kept", 0)
        kept_count = sum(kept_val.values()) if isinstance(kept_val, dict) else kept_val
        assert kept_count >= 1, f"写页早退丢弃了发现阶段已观测到的保留计数: {step}"
