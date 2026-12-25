"""G175 场景 7a、7b 与 8：网关库终态行/排队历史行损坏，及甲家目录不可写（disk I/O error 打桩）。"""

from __future__ import annotations

import logging
import sqlite3
import time
from pathlib import Path

import pytest

from agent_py_agent.agent.runtime_db.repository import RuntimeRepository
from agent_py_agent.agent.scheduler.repository import (
    SchedulerJobCreateRequest,
    SchedulerRepository,
)
from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity, resolve_owner_home
from agent_py_agent.tests.support.g175_damage_running import (
    G175GatewayHarness,
    G175MockLLMServer,
    current_log_size,
    default_three_users,
    run_sqlite_sql,
)

pytestmark = pytest.mark.slow  # 真网关边跑边弄坏库，一条半分钟以上


def _run_gateway_scenario(tmp_path: Path, scenario: str, damage_fn) -> None:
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
        restart_report = harness.restart_and_verify_all_users(check_monitor=True)
        print(f"[G175:{scenario}] live={live_report} restart={restart_report}")
    finally:
        harness.stop_gracefully()
        mock_llm.close()


def test_7a_gateway_db_corrupt_jia_terminal_row(tmp_path: Path) -> None:
    """场景 7a：运行中把网关库里甲的一条终态行改坏。"""

    def _damage(harness: G175GatewayHarness) -> None:
        gw_db = harness.gateway_state_db()
        assert gw_db.is_file(), f"缺少 gateway_state.sqlite3: {gw_db}"
        jia_records = [r for r in harness.baseline_records if r.user.name == "jia"]
        assert jia_records, "缺少甲的基线请求记录"
        req_id = jia_records[0].request_id
        changed = run_sqlite_sql(
            gw_db,
            "UPDATE kept_files SET body = ? WHERE family = 'gateway_request_terminal' AND key = ?",
            (b"\xca\xfeCORRUPT_GATEWAY_TERMINAL_ROW", f"{req_id}.json"),
        )
        assert changed == 1, f"未在 gateway_state.sqlite3 找到甲的终态行 {req_id}.json"

    _run_gateway_scenario(tmp_path, "s7a_gw_terminal", _damage)


def test_7b_gateway_history_waiting_dangling_request(tmp_path: Path) -> None:
    """场景 7b：运行中往网关库 gateway_history_waiting 插入一条指向不存在请求的排队行。"""

    def _damage(harness: G175GatewayHarness) -> None:
        gw_db = harness.gateway_state_db()
        assert gw_db.is_file(), f"缺少 gateway_state.sqlite3: {gw_db}"
        changed = run_sqlite_sql(
            gw_db,
            "INSERT INTO gateway_history_waiting(request_id) VALUES (?)",
            ("req-g175-nonexistent-999999",),
        )
        assert changed == 1

    _run_gateway_scenario(tmp_path, "s7b_gw_history_waiting", _damage)


def test_8_jia_home_disk_io_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    """场景 8：甲的库抛 sqlite3.OperationalError: disk I/O error（打桩）；乙丙照常，甲收到清楚错误且不刷屏，恢复后监控照常。"""
    agent_home = tmp_path / "agent_home"
    jia_id = OwnerIdentity(provider="feishu", owner_kind="user", owner_id="feishu_jia")
    yi_id = OwnerIdentity(provider="feishu", owner_kind="user", owner_id="feishu_yi")
    bing_id = OwnerIdentity.local_main()

    jia_home = resolve_owner_home(agent_home, jia_id)
    yi_home = resolve_owner_home(agent_home, yi_id)
    bing_home = resolve_owner_home(agent_home, bing_id)

    kept_files.declare_writable_process()
    # 基线：甲乙丙各写入两条会话记录
    for owner_home, label in ((jia_home, "jia"), (yi_home, "yi"), (bing_home, "bing")):
        for idx in (1, 2):
            target = owner_home.home_dir / "conversations" / "threads" / f"thread-{label}-{idx}.json"
            kept_files.write(target, f'{{"thread_id":"thread-{label}-{idx}","seq":{idx}}}'.encode())

    # 给甲建一条监控
    sched_repo = SchedulerRepository(
        jia_home.scheduler_dir,
        owner_provider=jia_id.provider,
        owner_kind=jia_id.owner_kind,
        owner_id=jia_id.owner_id,
        default_timezone="UTC",
    )
    now = time.time()
    job, _ = sched_repo.create_job(
        SchedulerJobCreateRequest(
            name="g175-s8-monitor",
            prompt="巡检 TOK_G175_S8_MON",
            schedule={"kind": "every", "every_seconds": 60, "anchor_at": now + 60, "timezone": "UTC"},
            thread_id="thread-jia-1",
            delivery={"mode": "none"},
            now=now,
            source_request_id="g175-s8-mon",
        )
    )

    # 关闭旧连接，打桩让甲的 runtime.db 打开即抛 disk I/O error
    kept_files.close_connections(jia_home.home_dir, scope="user")
    jia_db_str = str((jia_home.home_dir / "runtime.db").resolve())
    orig_connect = RuntimeRepository._runtime_connect
    fault_active = [True]

    def _faulty_connect(self: RuntimeRepository):
        if fault_active[0] and str(Path(self.db_path).resolve()) == jia_db_str:
            raise sqlite3.OperationalError("disk I/O error")
        return orig_connect(self)

    monkeypatch.setattr(RuntimeRepository, "_runtime_connect", _faulty_connect)

    caplog.set_level(logging.ERROR)
    # 乙和丙各正常读写 3 次，不受甲影响
    for owner_home, label in ((yi_home, "yi"), (bing_home, "bing")):
        for idx in (3, 4, 5):
            t0 = time.monotonic()
            target = owner_home.home_dir / "conversations" / "threads" / f"thread-{label}-{idx}.json"
            kept_files.write(target, f'{{"thread_id":"thread-{label}-{idx}","seq":{idx}}}'.encode())
            data = kept_files.read(target)
            assert f"thread-{label}-{idx}".encode() in data
            assert time.monotonic() - t0 < 5.0

    # 甲再写一句：立刻收到清楚的 disk I/O error，不卡死、不吞异常
    t0 = time.monotonic()
    with pytest.raises(sqlite3.OperationalError, match="disk I/O error"):
        kept_files.write(
            jia_home.home_dir / "conversations" / "threads" / "thread-jia-3.json",
            b'{"thread_id":"thread-jia-3","seq":3}',
        )
    assert time.monotonic() - t0 < 5.0

    # 不刷屏：同一错误不超过 10 次
    error_messages = [rec.getMessage() for rec in caplog.records if rec.levelno >= logging.ERROR]
    assert len(error_messages) <= 10, f"错误日志超过 10 条: {error_messages}"

    # 故障恢复（相当于目录恢复可写 + 重启）：甲恢复正常读写，先前 2 条基线都在，监控按时预留
    fault_active[0] = False
    kept_files.close_connections(jia_home.home_dir, scope="user")
    for idx in (1, 2):
        old_target = jia_home.home_dir / "conversations" / "threads" / f"thread-jia-{idx}.json"
        assert f"thread-jia-{idx}".encode() in kept_files.read(old_target)
    recovered_target = jia_home.home_dir / "conversations" / "threads" / "thread-jia-3.json"
    kept_files.write(recovered_target, b'{"thread_id":"thread-jia-3","seq":3}')
    assert b"thread-jia-3" in kept_files.read(recovered_target)

    due_runs = sched_repo.reserve_due_runs(now=now + 60)
    assert any(r["job_id"] == job["job_id"] for r in due_runs), f"甲的监控未能按时预留: {due_runs}"
