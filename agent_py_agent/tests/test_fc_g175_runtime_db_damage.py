"""G175 场景 1-4：运行中甲的 runtime.db 被写坏、截断、删除或被外进程占锁 20 秒。"""

from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from agent_py_agent.tests.support.g175_damage_running import (
    G175GatewayHarness,
    G175MockLLMServer,
    corrupt_middle_pages,
    current_log_size,
    default_three_users,
)

pytestmark = pytest.mark.slow  # 真网关边跑边弄坏库，一条半分钟以上


def _run_scenario(tmp_path: Path, scenario: str, damage_fn, *, post_damage_cleanup=None) -> None:
    mock_llm = G175MockLLMServer()
    mock_llm.start()
    harness = G175GatewayHarness(
        tmp_path=tmp_path,
        scenario=scenario,
        mock_llm=mock_llm,
        users=default_three_users(scenario),
    )
    try:
        harness.start()
        harness.seed_two_questions_each()
        log_offset = current_log_size(harness)
        damage_fn(harness)
        live_report = harness.verify_post_damage_while_running(log_offset=log_offset)
        if post_damage_cleanup is not None:
            post_damage_cleanup()
        restart_report = harness.restart_and_verify_all_users(check_monitor=True)
        print(f"[G175:{scenario}] live={live_report} restart={restart_report}")
    finally:
        if post_damage_cleanup is not None:
            post_damage_cleanup()
        harness.stop_gracefully()
        mock_llm.close()


def test_1_runtime_db_zero_middle_4_pages(tmp_path: Path) -> None:
    """场景 1：运行中把甲的 runtime.db 中间 4 个页写成 0。"""

    def _damage(harness: G175GatewayHarness) -> None:
        db_path = harness.owner_runtime_db(harness.jia)
        assert db_path.is_file(), f"缺少甲的 runtime.db: {db_path}"
        corrupt_middle_pages(db_path, page_size=4096, num_pages=4)

    _run_scenario(tmp_path, "s1_zero4pages", _damage)


def test_2_runtime_db_truncated_zero_bytes(tmp_path: Path) -> None:
    """场景 2：运行中把甲的 runtime.db 截成 0 字节。"""

    def _damage(harness: G175GatewayHarness) -> None:
        db_path = harness.owner_runtime_db(harness.jia)
        assert db_path.is_file(), f"缺少甲的 runtime.db: {db_path}"
        os.truncate(db_path, 0)
        assert db_path.stat().st_size == 0

    _run_scenario(tmp_path, "s2_truncate0", _damage)


def test_3_runtime_db_and_wal_shm_deleted(tmp_path: Path) -> None:
    """场景 3：运行中把甲的 runtime.db 及 -wal、-shm 全部删掉。"""

    def _damage(harness: G175GatewayHarness) -> None:
        db_path = harness.owner_runtime_db(harness.jia)
        assert db_path.is_file(), f"缺少甲的 runtime.db: {db_path}"
        for suffix in ("", "-wal", "-shm"):
            target = Path(f"{db_path}{suffix}")
            target.unlink(missing_ok=True)
        assert not db_path.exists()

    _run_scenario(tmp_path, "s3_delete_db", _damage)


def test_4_runtime_db_write_locked_20s(tmp_path: Path) -> None:
    """场景 4：运行中甲的 runtime.db 被另一个进程占着写锁 20 秒。"""
    locker_holder: list[subprocess.Popen] = []

    def _damage(harness: G175GatewayHarness) -> None:
        db_path = harness.owner_runtime_db(harness.jia)
        assert db_path.is_file(), f"缺少甲的 runtime.db: {db_path}"
        ready_file = tmp_path / "lock_ready.txt"
        locker_script = (
            "import pathlib, sqlite3, sys, time\n"
            "db_path, ready_path, hold_sec = sys.argv[1], sys.argv[2], float(sys.argv[3])\n"
            "conn = sqlite3.connect(db_path, timeout=30.0, isolation_level=None)\n"
            "conn.execute('BEGIN EXCLUSIVE')\n"
            "pathlib.Path(ready_path).write_text('locked', encoding='utf-8')\n"
            "time.sleep(hold_sec)\n"
            "conn.execute('ROLLBACK')\n"
            "conn.close()\n"
        )
        proc = subprocess.Popen(
            [sys.executable, "-c", locker_script, str(db_path), str(ready_file), "20.0"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        locker_holder.append(proc)
        deadline = time.monotonic() + 15.0
        while time.monotonic() < deadline:
            if ready_file.is_file():
                return
            if proc.poll() is not None:
                err = proc.stderr.read().decode("utf-8", errors="replace") if proc.stderr else ""
                raise AssertionError(f"占锁子进程提前退出 code={proc.returncode}: {err}")
            time.sleep(0.05)
        raise AssertionError("等待占锁子进程拿到 BEGIN EXCLUSIVE 超时")

    def _cleanup() -> None:
        while locker_holder:
            proc = locker_holder.pop()
            if proc.poll() is None:
                try:
                    proc.wait(timeout=90.0)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=5.0)

    _run_scenario(tmp_path, "s4_lock20s", _damage, post_damage_cleanup=_cleanup)
