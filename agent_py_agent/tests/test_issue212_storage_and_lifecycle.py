"""GitHub #212（H17C-01/07/08/09、H17D-01/03/04/05/07）存储迁移、配额对账、准入、离线回退与生命周期回归。"""
from __future__ import annotations

import collections
import json
import os
import sqlite3
import subprocess
import sys
import threading
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.memory_store.retention_models import MemoryRetentionPolicy
from agent_py_agent.agent.user_space import owner_quota as quota
from agent_py_agent.agent.user_space import storage_migration as sm

# TUI 本机主 owner 与飞书 owner（单聊用户、群）在同一 owners 根下的规范布局。
_TUI_MAIN = ("owners", "local", "main")
_FEISHU_USER = ("owners", "providers", "feishu", "users", "ou_i212")
_FEISHU_GROUP = ("owners", "providers", "feishu", "groups", "oc_i212")
_LAYOUTS = {"tui_local_main": _TUI_MAIN, "feishu_user": _FEISHU_USER, "feishu_group": _FEISHU_GROUP}

_T0 = 1_796_000_000.0  # 2026-11-30 UTC
_DAY = 86400.0
_BUDGET = {"max_rows": 64, "max_bytes": 32 * 1024, "slice_seconds": 30.0, "cpu_budget": 1.0}
_MIGRATION_STATE = ("_STARTED", "_SOURCE_SIGNATURES", "_PAUSED", "_QUIET", "_MANIFEST_CACHE", "_CAUGHT_UP",
                    "_OWNER_FACTS", "_RESUME")


@pytest.fixture
def migration_state(monkeypatch):
    for name, value in (("_STARTED", set()), ("_SOURCE_SIGNATURES", {}), ("_PAUSED", {}), ("_QUIET", {}),
                        ("_MANIFEST_CACHE", {}), ("_CAUGHT_UP", {}), ("_FOREGROUND", {"active": 0, "arrivals": 0}),
                        ("_OWNER_FACTS", collections.OrderedDict()), ("_RESUME", {})):
        monkeypatch.setattr(sm, name, value, raising=False)


# 函数用途: 模拟进程重启：清空迁移编排器的进程内状态。
def _restart_migration():
    for name in _MIGRATION_STATE:
        getattr(sm, name, set()).clear()


# 函数用途: 建一个带真实运行库（run -> task_run -> task 身份链完整）、审计热源与留存策略的 owner。
def _migration_owner(root: Path, **policy) -> Path:
    from agent_py_agent.agent.runtime_db.repository import RuntimeRepository

    root.mkdir(parents=True)
    _write_policy(root, **policy)
    RuntimeRepository(root / "runtime.db")
    conn = sqlite3.connect(root / "runtime.db")
    task = {row[1]: "" for row in conn.execute("PRAGMA table_info(tasks)") if row[3] and row[4] is None}
    task.update(task_id="task", owner_id="owner", thread_id="")
    conn.execute(f"INSERT INTO tasks({','.join(task)}) VALUES({','.join('?' * len(task))})", tuple(task.values()))
    conn.execute("INSERT INTO task_runs(task_run_id,task_id,status,created_at,updated_at) VALUES('tr','task','done',1,2)")
    conn.execute("INSERT INTO agent_runs(agent_run_id,task_run_id,status,current_attempt_id,created_at,updated_at)"
                 " VALUES('run','tr','done','attempt-run',1,2)")
    start = _T0 - 400 * _DAY
    conn.executemany(
        "INSERT INTO tool_operations(operation_id,agent_run_id,attempt_id,attempt_generation,tool_operation_generation,"
        "operation_type,canonical_scope,status,handler_started_at,settled_at,outcome_json,created_at,updated_at) "
        "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
        ((f"op-{i:04d}", "run", "attempt-run", 1, i, "shell", "", "SUCCEEDED", start + i * 3 * _DAY,
          start + i * 3 * _DAY, json.dumps({"result": {"ok": True, "output": "o" * 300}}), start + i * 3 * _DAY,
          start + i * 3 * _DAY + 1) for i in range(1, 41)))
    conn.commit()
    conn.close()
    audit = root / "logs" / "audit" / "audit.jsonl"
    audit.parent.mkdir(parents=True)
    audit.write_text("".join(json.dumps({"entry_id": f"e{i}", "timestamp": start + i * _DAY}) + "\n" for i in range(30)))
    return root


def _write_policy(root: Path, **policy) -> None:
    (root / "retention.json").write_text(json.dumps({**MemoryRetentionPolicy().to_dict(), **policy}), encoding="utf-8")


def _visit(root: Path, now: float, slices: int = 20) -> list[dict]:
    return [sm.run_storage_migration_slice(root, now=now, **_BUDGET) for _ in range(slices)]


# 函数用途: 在 T0 把 owner 全部封存到 verified，返回运行域段记录。
def _seal(root: Path) -> list[dict]:
    _visit(root, _T0, 40)
    manifest = sm.read_manifest(root)
    assert {manifest["domains"][domain]["state"] for domain in sm.DOMAIN_ORDER} == {"verified"}
    runtime = manifest["domains"]["runtime"]["sealed_segments"]
    assert len(runtime) >= 2 and all(item["sealed_at"] == _T0 for item in runtime)
    return runtime


def _runtime_segments(root: Path) -> list[dict]:
    return sm.read_manifest(root)["domains"]["runtime"]["sealed_segments"]


# 函数用途: 建 Gateway 迁移车道：本机主 owner 先、发现的飞书 owner 后，迁移片按给定时刻推进。
def _gateway_migration_lane(monkeypatch, owners_dir: Path, base: Path, discovered: list[Path], clock: list[float]):
    from agent_py_agent.agent.owner_wake_discovery import (
        OwnerHomeDiscoveryPage,
        OwnerHomeDiscoveryTarget,
    )
    from agent_py_agent.cli import gateway_loops

    pages = {None: 0}
    for index, home in enumerate(discovered):
        pages[f"o{index}"] = index + 1

    def discover(owners, *, limit, after_cursor):
        index = pages[after_cursor]
        if index >= len(discovered):
            return OwnerHomeDiscoveryPage(targets=(), next_cursor=None, scanned=0)
        cursor = f"o{index}"
        return OwnerHomeDiscoveryPage(targets=(OwnerHomeDiscoveryTarget(identity=cursor, home_dir=discovered[index]),),
                                      next_cursor=cursor if index + 1 < len(discovered) else None, scanned=1)

    real_slice = sm.run_storage_migration_slice
    monkeypatch.setattr(sm, "run_storage_migration_slice",
                        lambda owner_root, **options: real_slice(owner_root, now=clock[0], **options))
    monkeypatch.setattr(gateway_loops, "discover_owner_home_page", discover)
    # 只替换本车道调度钟；磁盘写入、四域迁移、策略重读与退役仍走原实现。
    monkeypatch.setattr(gateway_loops, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    config = SimpleNamespace(storage_migration_cpu_budget_percent=100, retention_scan_slice_entries=64,
                             retention_scan_slice_bytes=32 * 1024, retention_scan_slice_ms=30_000,
                             owner_maintenance_scan_interval_seconds=60.0)
    agent = SimpleNamespace(config=config, home_paths=SimpleNamespace(owners_dir=owners_dir, owner_home_dir=base))
    monkeypatch.setattr(gateway_loops, "_gateway_agent_from_context", lambda context: agent)
    return gateway_loops._GatewayStorageMigrationController(SimpleNamespace(cold_start_ready_event=None)), config


# LLM: H17C-01：maintenance_enabled=false 时 Gateway 独立迁移车道（本机主 owner 与飞书群 owner）和 CLI 维护入口都照常封存，
#   但一个段也不退役；打开维护后同一车道照常退役两个 owner 的到期段（证明测试本身不空转）。
# 函数用途: 验证关闭维护的 owner 不被迁移车道退役冷段。
def test_h17c01_disabled_maintenance_never_retires_on_gateway_lane_or_cli_for_tui_and_feishu(
        tmp_path, monkeypatch, migration_state):
    from agent_py_agent.agent.user_space import owner_maintenance

    base = _migration_owner(tmp_path.joinpath(*_TUI_MAIN))
    group = _migration_owner(tmp_path.joinpath(*_FEISHU_GROUP))
    sealed = {root: _seal(root) for root in (base, group)}
    for root in sealed:
        _write_policy(root, maintenance_enabled=False)
    clock = [_T0 + 184 * _DAY]
    lane, config = _gateway_migration_lane(monkeypatch, tmp_path / "owners", base, [group], clock)
    for _ in range(200):
        if not lane.tick():
            clock[0] += config.owner_maintenance_scan_interval_seconds
    for _ in range(6):
        owner_maintenance._advance_cli_storage_migration(SimpleNamespace(owner_home_dir=base), now=clock[0],
                                                          config=config)
    for root, runtime in sealed.items():
        assert _runtime_segments(root) == runtime
        assert all((root / item["relative_path"]).is_file() for item in runtime)
        assert "retired" not in sm.read_manifest(root)["domains"]["runtime"]
    for root in sealed:
        _write_policy(root, maintenance_enabled=True)
    for _ in range(200):
        if not lane.tick():
            clock[0] += config.owner_maintenance_scan_interval_seconds
    for root, runtime in sealed.items():
        assert _runtime_segments(root) == []
        assert sm.read_manifest(root)["domains"]["runtime"]["retired"]["segments"] == len(runtime)
        assert not any((root / item["relative_path"]).exists() for item in runtime)


# LLM: H17C-08：段目录列着、磁盘上已不在的到期段仍保留记录并报告一次完整性错误码，其余到期段照常退役；之后的空闲片
#   （同进程与新进程）既不再整份读清单，也不再跑退役扫描。
# 函数用途: 验证缺失的到期冷段不会让每个退役判定都整份重扫清单。
@pytest.mark.parametrize("layout", ["tui_local_main", "feishu_user"])
def test_h17c08_missing_expired_segment_is_reported_then_settles_without_manifest_rescans(
        tmp_path, monkeypatch, migration_state, layout):
    root = _migration_owner(tmp_path.joinpath(*_LAYOUTS[layout]))
    runtime = _seal(root)
    (root / runtime[0]["relative_path"]).unlink()
    receipts = _visit(root, _T0 + 184 * _DAY)
    assert "STORAGE_MIGRATION_SEGMENT_MISSING" in [receipt.get("error") for receipt in receipts]
    assert sum(receipt.get("retired", 0) for receipt in receipts) == len(runtime) - 1
    assert _runtime_segments(root) == runtime[:1]  # 完整性事实保留，不冒充正式退役
    reads, passes = [], []
    real_read, real_pass = sm.read_manifest, sm._retire_runtime_slice
    monkeypatch.setattr(sm, "read_manifest", lambda owner: (reads.append(owner), real_read(owner))[1])
    monkeypatch.setattr(sm, "_retire_runtime_slice", lambda *args: (passes.append(args[0]), real_pass(*args))[1])
    for day in (185, 186, 188):  # 同一月份内的空闲片
        sm._MANIFEST_CACHE.clear()
        assert not any(receipt.get("error") for receipt in _visit(root, _T0 + day * _DAY))
    assert reads == [] and passes == []
    _restart_migration()  # 新进程：下次检查时刻来自小检查点
    _visit(root, _T0 + 190 * _DAY)
    assert reads == [] and passes == []
    monkeypatch.setattr(sm, "read_manifest", real_read)
    assert _runtime_segments(root) == runtime[:1]


# ---------------------------------------------------------------- H17C-07 配额宽目录对账

def _counting_scandir(monkeypatch):
    original = quota._quota_scandir
    count = [0]

    class Counting:
        def __init__(self, descriptor):
            self.scan = original(descriptor)

        def __enter__(self):
            self.scan.__enter__()
            return self

        def __exit__(self, *args):
            return self.scan.__exit__(*args)

        def __iter__(self):
            return self

        def __next__(self):
            entry = next(self.scan)
            count[0] += 1
            return entry

        def __getattr__(self, name):
            return getattr(self.scan, name)

    monkeypatch.setattr(quota, "_quota_scandir", Counting)
    return count


def _clear_quota_scans():
    for scan in quota._QUOTA_SCANS.values():
        scan["iterator"].close()
    quota._QUOTA_SCANS.clear()


def _wide_owner(root: Path, entries: int) -> Path:
    wide = root / "workspace" / "wide"
    wide.mkdir(parents=True)
    for index in range(entries):
        os.close(os.open(wide / f"f{index:07d}", os.O_CREAT | os.O_WRONLY, 0o600))
    (root / "notes.txt").write_bytes(b"abc")
    return wide


def _finish_quota_pass(root: Path) -> dict:
    for _ in range(10_000):
        report = quota.reconcile_owner_quota_slice(root, max_entries=4096, max_ms=5000)
        if report["complete"]:
            return report
    pytest.fail("baseline quota pass did not finish")


# LLM: 受控写：追加一个新文件，并按节奏受控删除一个尚未走到的旧文件（覆盖窗口插入与移出两条修补路径）。
def _admitted_churn(root: Path, wide: Path, step: int, entries: int) -> None:
    created = wide / f"f{(step * 7919) % entries:07d}-n{step}"
    with quota.OwnerQuotaEnforcer(root, max_bytes=1 << 40).reserve([quota.OwnerQuotaChange(created, 1, append=True)]):
        with created.open("ab") as stream:
            stream.write(b"y")
    victim = wide / f"f{(step * 104729 + 13) % entries:07d}"
    if step % 3 == 0 and victim.exists():
        with quota.OwnerQuotaEnforcer(root, max_bytes=1 << 40).reserve([quota.OwnerQuotaChange(victim, None)]):
            victim.unlink()


def _churned_pass(root: Path, wide: Path, entries: int, *, every: int, max_windows: int, out_of_band: bool = False):
    windows = 0
    for step in range(max_windows):
        report = quota.reconcile_owner_quota_slice(root, max_entries=128, max_ms=50)
        windows += 1
        if report["complete"]:
            return report, windows
        if step % every == 0:
            if out_of_band:
                (wide / f"oob-{step}").write_bytes(b"zz")
            else:
                _admitted_churn(root, wide, step, entries)
    return None, windows


# LLM: H17C-07：每个对账窗口之间都有受控新建/删除落在宽目录里，旧实现每次都作废该目录的排序准备与名称窗口、从偏移0重枚举，
#   永远走不完；现在窗口与准备就地修补、枚举续点保留，本轮按有限窗口数收敛，发布的字节与inode和实际一致且账本干净。
# 函数用途: 验证宽目录在持续受控增删下对账单调前进并准确收敛（TUI 与飞书 owner）。
@pytest.mark.parametrize("layout", ["tui_local_main", "feishu_group"])
def test_h17c07_wide_directory_converges_under_admitted_churn_between_windows(tmp_path, monkeypatch, layout):
    _clear_quota_scans()
    root = tmp_path.joinpath(*_LAYOUTS[layout])
    entries = 5000  # 超过持久名称窗口（4096），冷续片必须多次补窗口
    wide = _wide_owner(root, entries)
    _finish_quota_pass(root)
    enumerated = _counting_scandir(monkeypatch)
    try:
        report, windows = _churned_pass(root, wide, entries, every=1, max_windows=400)
    finally:
        _clear_quota_scans()
    assert report is not None, f"pass did not converge in {windows} windows ({enumerated[0]} entries enumerated)"
    assert report["used_bytes"] == quota.owner_logical_usage_bytes(root, exact=True)
    ledger = json.loads((root / ".owner-quota-ledger.json").read_text())
    assert ledger["dirty_since"] is None and ledger["usage_authoritative"] is True
    assert enumerated[0] <= 4 * entries  # 只有补窗口的整目录枚举，没有逐窗口从偏移0重来


# LLM: H17C-07 真实规模（TUI 与飞书群 owner）：宽目录超过 65,536 项（进程内名称窗口上限，约为生产最大目录——Gateway 热
#   输入回执 7,611 项——的 9 倍）、每 16 个窗口一次受控增删；旧实现每次增删都从偏移0重枚举，
#   一次整目录枚举需要约 70 个窗口，永远走不到目录尾。现在有界收敛，结果准确、账本干净。
# 函数用途: 验证超过 65,536 项的宽目录在受控写间隔下对账收敛（真实规模）。
@pytest.mark.parametrize("layout", ["tui_local_main", "feishu_group"])
def test_h17c07_real_scale_wide_directory_over_65536_entries_converges(tmp_path, monkeypatch, layout):
    _clear_quota_scans()
    root = tmp_path.joinpath(*_LAYOUTS[layout])
    entries = 70_000
    assert entries > quota._QUOTA_MAX_CACHED_DIR_ENTRIES
    wide = _wide_owner(root, entries)
    _finish_quota_pass(root)
    enumerated = _counting_scandir(monkeypatch)
    try:
        report, windows = _churned_pass(root, wide, entries, every=16, max_windows=5000)
    finally:
        _clear_quota_scans()
    assert report is not None, f"pass did not converge in {windows} windows ({enumerated[0]} entries enumerated)"
    assert report["used_bytes"] == quota.owner_logical_usage_bytes(root, exact=True)
    ledger = json.loads((root / ".owner-quota-ledger.json").read_text())
    assert ledger["dirty_since"] is None
    # 持久窗口 4096 名：约 entries/4096 次补窗口枚举，再留一倍余量；从偏移0逐窗口重来的实现远超此界。
    assert enumerated[0] <= 2 * (entries // quota._QUOTA_MAX_PERSISTED_DIR_ENTRIES + 2) * entries


# LLM: 准入外（非受控）新增让宽目录时间戳在窗口之间变化：只认目录身份续用窗口与续点，不再从偏移0重枚举；
#   与基线相同，枚举走过之后的准入外新增在本轮漂移清点里补正，轮次结束前最后几个窗口的新增留给下一轮。
# 函数用途: 验证准入外写入不再让宽目录每个窗口重枚举。
def test_h17c07_out_of_band_writes_do_not_restart_wide_directory_enumeration(tmp_path, monkeypatch):
    _clear_quota_scans()
    root = tmp_path.joinpath(*_FEISHU_USER)
    entries = 5000
    wide = _wide_owner(root, entries)
    _finish_quota_pass(root)
    enumerated = _counting_scandir(monkeypatch)
    try:
        report, windows = _churned_pass(root, wide, entries, every=1, max_windows=400, out_of_band=True)
    finally:
        _clear_quota_scans()
    assert report is not None and windows <= 120
    assert enumerated[0] <= 2 * entries
    final = _finish_quota_pass(root)  # 下一轮补齐最后几个窗口里的准入外新增
    assert final["used_bytes"] == quota.owner_logical_usage_bytes(root, exact=True)


# 函数用途: 验证受控增删就地修补窗口与排序准备：区间内插入、移出、超限裁剪收紧上界、原生缓冲中的删除记入 gone。
def test_h17c07_patch_windows_inserts_removes_trims_and_records_gone_names():
    names = [f"n{i:05d}" for i in range(0, 4096, 2)]
    cursor = {
        "last_relpath": "w/n00000",
        "dir_batch": {"w": {"parts": ["w"], "dir_id": [1, 2, 3, 4], "names": list(names[1:]), "overflow": True,
                            "control_names": []}},
        "prep": {"parts": ["w"], "after": "n04094", "enumerated": 10, "dir_offset": 7, "block_skip": 0,
                 "names": ["n05000", "n05002"], "dir_id": [1, 2, 3, 4], "control_names": [],
                 "overflow": False, "bound": None, "native_pending": "AAAA"},
    }
    quota._patch_quota_dir_windows(cursor, "w", (("n00003", True), ("n00004", False), ("n09999", True),
                                                 ("n05001", True), ("n05002", False), ("sub/", True)))
    batch = cursor["dir_batch"]["w"]["names"]
    assert "n00003" in batch and "n00004" not in batch and "n09999" not in batch  # 溢出窗口只收到原末名为止
    assert batch == sorted(set(batch))
    prep = cursor["prep"]
    assert prep["names"] == ["n05000", "n05001", "n09999", "sub/"]  # 未溢出的准备收任意续点之后的新名
    assert prep["gone"] == ["n05002"]  # 原生块缓冲可能仍带着它，恢复枚举时跳过
    assert quota._valid_quota_prep_cursor(prep)
    # 超出持久名称上限时裁掉最大的名字，标记溢出并收紧上界。
    crowded = {"last_relpath": "", "prep": {**prep, "after": "l", "names": [f"m{i:05d}" for i in range(4096)],
                                            "gone": []}}
    quota._patch_quota_dir_windows(crowded, "w", (("m00000x", True),))
    assert len(crowded["prep"]["names"]) == 4096 and crowded["prep"]["overflow"] is True
    assert crowded["prep"]["bound"] == crowded["prep"]["names"][-1] == "m04094"
    assert quota._valid_quota_prep_cursor(crowded["prep"])
    # 逐项计数重放的准备（非原生后端）在目录变化后不可靠：退回作废。
    replay = {"last_relpath": "", "prep": {**prep, "block_skip": 3}}
    quota._patch_quota_dir_windows(replay, "w", (("n05003", True),))
    assert replay["prep"] is None


# ---------------------------------------------------------------- H17C-09 owner 容量按冻结 owner 计

def _payload(user_id, owner, *, channel="", conversation=""):
    payload = {"user_id": user_id, "host_request_owner.v1": {"provider": owner[0], "owner_kind": owner[1],
                                                              "owner_id": owner[2]}}
    if channel:
        payload["conversation"] = {"channel": channel, "channel_conversation_id": conversation,
                                   "channel_user_id": user_id}
    return payload


def _acquire(admission, payload, *, owner_limit, user_limit=4):
    from agent_py_agent.agent.gateway_parts import request_worker as worker

    return admission.try_acquire_report(worker.request_user_key(payload), user_limit, 64,
                                        conversation_key=worker.request_conversation_key(payload),
                                        owner_key=worker.request_owner_key(payload), owner_limit=owner_limit)


# LLM: 同一飞书群两名发言人只占一个 owner 名额；本机 TUI 用户与飞书单聊用户同名 user_id 是两个 owner；
#   归还按原占位扣回，旧载荷（无冻结 owner）沿用发送者键。
# 函数用途: 验证 owner 容量按冻结的规范 owner 身份计数。
def test_h17c09_owner_capacity_counts_frozen_owners_not_senders():
    from agent_py_agent.agent.gateway_parts import request_worker as worker

    admission = worker.GatewayAdmission()
    group = ("feishu", "group", "oc_i212")
    first = _payload("ou_a", group, channel="feishu", conversation="oc_i212")
    second = _payload("ou_b", group, channel="feishu", conversation="oc_i212")
    assert _acquire(admission, first, owner_limit=1) == ""
    assert _acquire(admission, second, owner_limit=1) == ""  # 同群同一 owner：不是第二个 owner
    tui = _payload("alice", ("local", "user", "alice"))
    feishu_direct = _payload("alice", ("feishu", "user", "alice"), channel="feishu", conversation="p2p-alice")
    assert _acquire(admission, tui, owner_limit=2) == ""
    assert _acquire(admission, feishu_direct, owner_limit=2) == "owner_capacity"  # 同名发送者、不同 owner
    admission.release(worker.request_user_key(first), conversation_key=worker.request_conversation_key(first))
    assert _acquire(admission, feishu_direct, owner_limit=2) == "owner_capacity"  # 群 owner 仍有 ou_b 在飞
    admission.release(worker.request_user_key(second), conversation_key=worker.request_conversation_key(second))
    assert _acquire(admission, feishu_direct, owner_limit=2) == ""
    assert worker.request_owner_key({"user_id": "legacy"}) == worker.request_user_key({"user_id": "legacy"})
    corrupt = {"user_id": "legacy", "host_request_owner.v1": {"provider": "feishu"}}
    assert worker.request_owner_key(corrupt) == "legacy"
    for payload in (tui, feishu_direct):
        admission.release(worker.request_user_key(payload), conversation_key=worker.request_conversation_key(payload))
    assert admission.snapshot()["total"] == 0
    assert admission._per_owner == {} and admission._owner_of == {}


# 函数用途: 验证派发路径把冻结 owner 键交给准入（飞书群、TUI 本机主 owner 与无冻结字段的旧载荷）。
@pytest.mark.parametrize("payload,expected", [
    (_payload("ou_a", ("feishu", "group", "oc_i212"), channel="feishu", conversation="oc_i212"),
     "owner\x1ffeishu\x1fgroup\x1foc_i212"),
    (_payload("local-agent", ("local", "main", "main")), "owner\x1flocal\x1fmain\x1fmain"),
    ({"user_id": "legacy-user"}, "legacy-user"),
], ids=["feishu_group", "tui_local_main", "legacy_sender"])
def test_h17c09_dispatch_passes_frozen_owner_key_to_admission(monkeypatch, payload, expected):
    from agent_py_agent.agent.gateway_parts import request_worker as worker

    seen = {}

    class Recorder:
        def try_acquire_report(self, user_key, user_limit, global_limit, **options):
            seen.update(options, user_key=user_key)
            return "global_inflight"

    monkeypatch.setattr(worker, "admission", Recorder())
    monkeypatch.setattr(worker.queued_steer_expiry, "queued_steer_pre_acquire", lambda paths, request: "")
    monkeypatch.setattr(worker, "_record_admission_wait", lambda request, *, reason: None)
    request = SimpleNamespace(payload={"id": "req-i212", "kind": "ask", **payload}, path=Path("/nonexistent/req-i212.json"))
    limits = worker.AdmissionLimits(user_inflight=1, global_inflight=1, owner_inflight=1)
    assert worker._admit_and_submit(None, request, (limits, None)) == "blocked"
    assert seen["owner_key"] == expected and seen["user_key"] == worker.request_user_key(payload)


# ---------------------------------------------------------------- H17D-01 离线回退两个中途退出点

_RB_NOW = 1770000000


class _Exit(BaseException):
    """A process exit in the middle of a gateway terminal transition."""


@pytest.fixture(params=["local/main", "providers/feishu/users/i212-user"])
def gateway_paths(tmp_path, request):
    from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
    from agent_py_agent.agent.gateway_parts.runtime_file_retention import (
        compact_legacy_gateway_terminal_slice,
    )
    from agent_py_agent.agent.user_space import kept_files

    root = tmp_path / "owners" / request.param / "workspace/runtime/services/gateway"
    (root / "input_receipts").mkdir(parents=True, mode=0o700)
    paths = gateway_paths_from_root(root)
    # H17D-01 测的是旧版留下的散文件：两阶段封段与离线回退都按旧布局跑。
    with kept_files.writable_process_scope(False):
        for _ in range(100):  # 维护片发表该 owner 的分桶与切段策略后，结算写者才直接写段
            if compact_legacy_gateway_terminal_slice(paths, now=_RB_NOW, max_entries=31, max_ms=400, period="day",
                                                     max_bytes=50 * 1024 * 1024, unlink_grace_seconds=7 * 86400)["complete"]:
                break
        else:
            pytest.fail("gateway terminal packing policy was not published")
        yield paths


def _consumed_receipt(paths, key):
    from agent_py_agent.agent.gateway_parts import input_delivery_service as delivery

    channel = "feishu" if "feishu" in paths.root.parts else "local"
    submitted = {"id": key, "kind": "ask", "user_id": "i212-user", "prompt": "回退",
                 "metadata": {"channel": channel, "client_input_digest": key}}
    return delivery.GatewayInputReceipt(
        request_id=key, client_input_digest=delivery._prepared_request_digest(submitted),
        client_message_id=key, state="consumed", prepared_request=submitted,
        prepared_payload_digest=delivery._prepared_payload_digest(submitted),
        guidance_dedupe_key=key, target_turn_id=key, updated_at=_RB_NOW,
    )


# 函数用途: 以生产结算写者发表 consumed 输入回执，并在给定步骤模拟进程退出。
def _settle_with_exit(paths, receipt, monkeypatch, step, *, hot_state=None):
    from agent_py_agent.agent.common.json_io import serialize_private_json_no_newline
    from agent_py_agent.agent.gateway_parts import input_delivery_service as delivery
    from agent_py_agent.agent.gateway_parts import runtime_file_retention as segments
    from agent_py_agent.agent.gateway_parts.io import gateway_turn_transition

    path = delivery.gateway_input_receipt_path(paths, receipt.request_id)
    if hot_state is not None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(serialize_private_json_no_newline(replace(receipt, state=hot_state).to_dict()).encode("utf-8"))

    def leave(*args, **kwargs):
        raise _Exit

    with monkeypatch.context() as fault:
        fault.setattr(segments, step, leave)
        with pytest.raises(_Exit), gateway_turn_transition(paths, receipt.request_id):
            delivery._commit_consumed_input_locked(paths, receipt)
    return path


# 函数用途: 运行离线回退 CLI 的 Gateway 终态封段通道（--apply）。
def _offline_rollback(paths) -> dict:
    from agent_py_agent.cli import prepare_runtime_db_rollback as rollback

    receipt = {"state": "ready", "effect_outcome": "not_started", "next_action": ""}
    rollback._prepare_gateway_terminal_pack(paths.root, receipt, apply=True)
    return receipt


# LLM: 第一个退出点：SQLite 索引已提交、段帧提交位尚未置 1 时进程退出（此时没有旧热件可删）。旧离线展开只认提交位，
#   跳过这帧，覆盖数少于索引行数而拒绝回退；现在以索引定位器为提交证明展开该帧，回退就绪且散件与段一致。
# 函数用途: 验证索引已提交、提交位未置位的段帧离线回退不被误拒。
def test_h17d01_rollback_accepts_index_committed_frame_with_unset_publish_bit(gateway_paths, monkeypatch):
    from agent_py_agent.agent.gateway_parts import runtime_file_retention as segments

    receipt = _consumed_receipt(gateway_paths, "exit-a")
    path = _settle_with_exit(gateway_paths, receipt, monkeypatch, "_confirm_frame")
    published = segments.lookup_gateway_terminal_segment(gateway_paths, "input_receipts", path.name)
    assert published is not None and not path.exists()
    folder = gateway_paths.root / "archive" / "segments"
    assert all(b'{"published":0,' in item.read_bytes() for item in folder.iterdir())
    result = _offline_rollback(gateway_paths)
    assert result["state"] == "ready", result
    assert result["gateway_terminal_pack"]["restored"] == 1
    assert path.read_bytes() == published


# LLM: 第二个退出点：consumed 段帧已提交并置位、旧热前像（queued）尚未删除时进程退出。旧离线展开把它算作内容冲突而拒绝；
#   现在核实是同一请求、同一预备载荷摘要的未 consumed 前像后按已发表正文覆盖。两个退出点叠加（提交位也未置）同样就绪。
# 函数用途: 验证 consumed 段帧与旧热前像并存时离线回退就绪且散件为已发表正文。
@pytest.mark.parametrize("step", ["_remove_verified", "_confirm_frame"])
def test_h17d01_rollback_reconciles_stale_queued_preimage_behind_consumed_segment(gateway_paths, monkeypatch, step):
    from agent_py_agent.agent.gateway_parts import runtime_file_retention as segments

    receipt = _consumed_receipt(gateway_paths, f"exit-b{step}")
    path = _settle_with_exit(gateway_paths, receipt, monkeypatch, step, hot_state="queued")
    assert json.loads(path.read_bytes())["state"] == "queued"
    published = segments.lookup_gateway_terminal_segment(gateway_paths, "input_receipts", path.name)
    assert json.loads(published)["state"] == "consumed"
    result = _offline_rollback(gateway_paths)
    assert result["state"] == "ready", result
    assert path.read_bytes() == published


# LLM: 严格保护不放松（修复前后同样成立）：热件换了预备载荷（不同请求内容）仍是冲突而拒绝；索引里没有的 0 位尾帧
#   （事务回滚遗留）仍不展开。
# 函数用途: 验证真正的冲突与未提交尾帧照旧被拒或跳过。
def test_h17d01_rollback_still_refuses_true_conflicts_and_skips_rolled_back_tails(gateway_paths, monkeypatch):
    from agent_py_agent.agent.common.json_io import serialize_private_json_no_newline
    from agent_py_agent.agent.gateway_parts import runtime_file_retention as segments

    receipt = _consumed_receipt(gateway_paths, "conflict")
    path = _settle_with_exit(gateway_paths, receipt, monkeypatch, "_remove_verified", hot_state="queued")
    tampered = replace(receipt, state="queued", prepared_payload_digest="0" * 64)
    path.write_bytes(serialize_private_json_no_newline(tampered.to_dict()).encode("utf-8"))
    refused = _offline_rollback(gateway_paths)
    assert refused["state"] == "refused" and refused["gateway_terminal_pack"]["conflicts"] == 1
    assert json.loads(path.read_bytes())["prepared_payload_digest"] == "0" * 64
    path.unlink()  # 操作员移走被改动的热件后，单看回滚遗留的尾帧
    tail_receipt = _consumed_receipt(gateway_paths, "rolled-back")
    raw = serialize_private_json_no_newline(tail_receipt.to_dict()).encode("utf-8")
    directory, relative, _digest, _raw, frame = segments._frame(
        "input_receipts", "rolled-back.json", raw, 1, False, float(_RB_NOW), 0)
    segments._append(gateway_paths, segments.cold_segment_bucket("day", _RB_NOW), None, frame, 0)
    result = _offline_rollback(gateway_paths)
    assert result["state"] == "ready", result
    assert not (gateway_paths.root / "input_receipts" / "rolled-back.json").exists()


# ---------------------------------------------------------------- H17D-03 SQLite 记录锁

_LOCK_PROBE = """
import sqlite3, sys
connection = sqlite3.connect(sys.argv[1], timeout=0, isolation_level=None)
try:
    connection.execute("BEGIN IMMEDIATE")
except sqlite3.OperationalError:
    print("locked")
else:
    connection.execute("ROLLBACK")
    print("acquired")
"""


class _Opened(Exception):
    """The obligation connection reached the SQLite open after its private-birth step."""


# LLM: 本进程另一连接正持有回复欠账库的写锁（POSIX fcntl 记录锁）时，另一线程打开欠账连接。旧实现在真正打开 SQLite 之前
#   用原始 FD 打开再关闭库文件，关闭即释放本进程在该 inode 上的全部记录锁，别的进程随即拿到写锁；现在走 SQLite 出生原语，
#   已存在的库只做身份检查、不打开。在打开 SQLite 这一步截停（之后的 PRAGMA 会正常等待持锁者），探测外部进程仍拿不到锁。
# 函数用途: 验证欠账库连接的预建步骤不会释放同进程持有的 SQLite 记录锁。
@pytest.mark.skipif(os.name == "nt", reason="POSIX record-lock semantics")
@pytest.mark.parametrize("layout", ["tui_local_main", "feishu_user"])
def test_h17d03_obligation_connection_keeps_same_process_sqlite_record_locks(tmp_path, monkeypatch, layout):
    from agent_py_agent.agent.conversation import guidance_reply_obligations as obligations
    from agent_py_agent.agent.io import sqlite_pool

    root = tmp_path.joinpath(*_LAYOUTS[layout], "conversations")
    root.mkdir(parents=True)
    storage = SimpleNamespace(
        root=root,
        guidance_dir=root / "guidance",
        guidance_dedupe_dir=root / "guidance_dedupe",
        guidance_turn_index_dir=root / "guidance_turn_index",
        observations_dir=root / "observations",
        guidance_reply_obligations_path=root / "guidance_reply_obligations.sqlite3",
        guidance_delivered_path=root / "guidance_delivered.sqlite3",
    )
    obligations._connection(storage).close()  # 私有新建 + 建表
    assert (storage.guidance_reply_obligations_path.stat().st_mode & 0o077) == 0
    holder = sqlite3.connect(storage.guidance_reply_obligations_path, isolation_level=None)
    try:
        holder.execute("BEGIN IMMEDIATE")
        with monkeypatch.context() as patch:
            patch.setattr(sqlite_pool, "open_budgeted_sqlite", lambda *args, **kwargs: (_ for _ in ()).throw(_Opened))
            with pytest.raises(_Opened):
                obligations._connection(storage)
        probe = subprocess.run([sys.executable, "-I", "-c", _LOCK_PROBE, str(storage.guidance_reply_obligations_path)],
                               capture_output=True, text=True, timeout=60, check=True)
        assert probe.stdout.strip() == "locked"
    finally:
        holder.execute("ROLLBACK")
        holder.close()
    assert obligations.pending(storage, "thread", "task") == ()


# ---------------------------------------------------------------- H17D-04 租约心跳

def _heartbeat():
    stop = threading.Event()
    thread = threading.Thread(target=stop.wait, name="i212-lease-heartbeat", daemon=True)
    thread.start()
    return stop, thread


# LLM: 租约心跳已启动后，打开分块流、构造写者、turn_started 或审批退休观察进入任何一步失败，心跳都要停掉、写者要关闭，
#   不能留下一个持续续租的心跳线程让恢复永远认领不到这条请求。
# 函数用途: 验证进入执行 try/finally 之前的失败出口都停掉租约心跳。
@pytest.mark.parametrize("failing", ["open_chunk_stream", "turn_started", "approval_retirement_request_observation"])
def test_h17d04_setup_failure_after_heartbeat_start_stops_heartbeat(tmp_path, monkeypatch, failing):
    from agent_py_agent.agent.gateway_parts import request_execution as execution

    stop, thread = _heartbeat()
    closed = []

    class Writer:
        def __init__(self, *args, **kwargs):
            self.im_approval_agent = None

        def close(self):
            closed.append(True)

    def fail(*args, **kwargs):
        raise OSError(f"{failing} failed")

    request_id = "req-h17d04"
    monkeypatch.setattr(execution, "_prepare_gateway_request_context", lambda agent, path: {
        "request_id": request_id, "request": {"id": request_id}, "response": {}, "started_at": 0.0,
        "index_rows": execution.RequestIndexRows(agent, request_id)})
    monkeypatch.setattr(execution.request_binding, "gateway_cancel_requested", lambda *args: False)
    monkeypatch.setattr(execution, "_executing_owner_id", lambda agent: "")
    monkeypatch.setattr(execution, "_start_gateway_request_lease", lambda context: (stop, thread))
    monkeypatch.setattr(execution, "BufferedChunkStreamWriter", Writer)
    monkeypatch.setattr(execution, "_gateway_request_interactive_approvals", lambda agent, request: False)
    monkeypatch.setattr(execution, "_gateway_client_supports_rich_transcript", lambda request: False)
    monkeypatch.setattr(execution.request_history, "gateway_request_channel", lambda request: "local")
    monkeypatch.setattr(execution.request_history, "gateway_request_preserves_host_paths", lambda request: False)
    monkeypatch.setattr(execution, "open_chunk_stream", fail if failing == "open_chunk_stream"
                        else (lambda path: (Path(path), None)))
    monkeypatch.setattr(execution, "turn_started", fail if failing == "turn_started" else (lambda *a, **k: None))
    if failing == "approval_retirement_request_observation":
        monkeypatch.setattr(execution.agent_tool_approval, failing, fail)
    request_path = tmp_path / "processing" / f"{request_id}.json"
    with pytest.raises(OSError, match=failing):
        execution._handle_gateway_request(SimpleNamespace(), request_path)
    assert stop.is_set()
    thread.join(timeout=5)
    assert not thread.is_alive()
    assert closed == ([] if failing == "open_chunk_stream" else [True])


# ---------------------------------------------------------------- H17D-05 PTY 空闲巡检

@pytest.fixture(params=["local/main", "providers/feishu/users/i212-pty"])
def pty_owner(request, tmp_path, monkeypatch):
    from agent_py_agent.agent.capability.agents_source_repository import AgentsSourceRepository
    from agent_py_agent.agent.path_access_policy import PathAccessPolicy
    from agent_py_agent.agent.tooling import pty_sessions as pty

    root = tmp_path.resolve() / "data"
    home = root / "owners" / request.param
    home.mkdir(parents=True)
    (home / "AGENTS.md").write_text("# 工作约定\n", encoding="utf-8")
    AgentsSourceRepository(owner=request.param, owner_home=home,
                           path_policy=PathAccessPolicy.from_values(mode="full", agent_home_root=root))
    monkeypatch.setattr(pty, "_sandbox_exec", lambda *args, **kwargs: (["/bin/cat"], False))
    registry = pty.PtySessionRegistry()
    try:
        yield registry, home
    finally:
        registry.clear()


# LLM: 空闲巡检线程起不来（RuntimeError: can't start new thread）时，已登记、已在排空的会话随登记收口一起关闭再上抛，
#   不留下调用方不知道、也没有空闲兜底的终端进程。
# 函数用途: 验证巡检线程启动失败时 PTY 会话不泄漏。
@pytest.mark.skipif(os.name == "nt", reason="stdlib pty is POSIX-only")
def test_h17d05_sweeper_start_failure_closes_the_registered_session(pty_owner, monkeypatch):
    from agent_py_agent.agent.tooling import pty_sessions as pty

    registry, home = pty_owner

    def refuse(target):
        raise RuntimeError("can't start new thread")

    monkeypatch.setattr(pty, "_ensure_sweeper_started", refuse)
    with pytest.raises(RuntimeError, match="can't start new thread"):
        registry.start("cat", home, home)
    sessions = list(registry._sessions.values())
    assert sessions and all(session.closed for session in sessions)
    assert all(session.termination is not None for session in sessions)
    assert not registry._pending_starts


class _FakeThread:
    started = 0
    lock = threading.Lock()
    fail = False

    def __init__(self, *args, **kwargs):
        self.alive = False

    def start(self):
        if _FakeThread.fail:
            raise RuntimeError("can't start new thread")
        with _FakeThread.lock:
            _FakeThread.started += 1
        self.alive = True

    def is_alive(self):
        return self.alive


# LLM: 启动失败不在注册表里留下从未运行的线程对象；自由线程下多个登记并发触发巡检时只启动一个线程。
# 函数用途: 验证巡检线程只在启动成功后记入注册表，且并发触发只启动一次。
def test_h17d05_sweeper_is_recorded_only_after_start_and_starts_once_under_concurrency(monkeypatch):
    from agent_py_agent.agent.tooling import pty_sessions as pty

    session = SimpleNamespace(idle_timeout_seconds=60.0, closed=False, termination=None)
    registry = SimpleNamespace(_lock=threading.RLock(), _sessions={"s": session}, idle_timeout_seconds=0.0,
                               _idle_thread=None)
    monkeypatch.setattr(pty, "threading", SimpleNamespace(Thread=_FakeThread))
    monkeypatch.setattr(_FakeThread, "started", 0)
    monkeypatch.setattr(_FakeThread, "fail", True)
    with pytest.raises(RuntimeError):
        pty._ensure_sweeper_started(registry)
    assert registry._idle_thread is None
    monkeypatch.setattr(_FakeThread, "fail", False)
    barrier = threading.Barrier(16)

    def race():
        barrier.wait()
        pty._ensure_sweeper_started(registry)

    workers = [threading.Thread(target=race) for _ in range(16)]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join()
    assert _FakeThread.started == 1 and registry._idle_thread.is_alive()


# ---------------------------------------------------------------- H17D-07 TUI 思考流

def _sequencer():
    from agent_py_agent.cli.chat_parts.tui_events import TuiEventSequencer

    return TuiEventSequencer("i212:turn", session_id="session-i212", request_id="request-i212", clock=lambda: 10.0)


# LLM: 长思考块的每个 delta 不再在状态锁内复制整段正文：活动块 text 在两次快照之间保持同一对象，待并入片段压实成
#   O(log N) 段；快照、完成冻结与中途快照看到的正文逐字等于全部 delta 依序拼接。
# 函数用途: 验证 thinking_delta 追加为均摊 O(1) 且公开 block.text 逐字不变。
def test_h17d07_thinking_delta_appends_without_full_copies_and_text_stays_exact():
    from agent_py_agent.cli.chat_parts.tui_view_model import TuiStateStore

    store, seq = TuiStateStore(), _sequencer()
    store.publish(seq.emit("thinking_started", "started", "think"))
    chunks = [f"思考{i:05d}·" * (1 + i % 7) for i in range(20_000)]
    baseline = store.reducer.active_blocks["think"].text
    expected = []
    for index, chunk in enumerate(chunks):
        store.publish(seq.emit("thinking_delta", "delta", "think", {"text": chunk}))
        expected.append(chunk)
        if index == 9_999:
            assert store.snapshot().active_blocks[0].text == "".join(expected)  # 中途快照逐字一致
            baseline = store.reducer.active_blocks["think"].text
    assert store.reducer.active_blocks["think"].text is baseline  # 两次快照之间不复制整段正文
    assert len(store.reducer._pending_text["think"]) <= 20
    assert store.snapshot().active_blocks[0].text == "".join(expected)
    store.publish(seq.emit("thinking_completed", "completed", "think"))
    final = store.snapshot()
    assert final.active_blocks == () and final.stable_blocks[-1].text == "".join(expected)


# LLM: 语义守护（修复前后同样成立）：replace_text 覆盖此前全部片段、交错块各自拼接、discard 丢弃未并入片段。
# 函数用途: 验证 assistant replace_text、discard 与非 delta 事件对待并入片段的处理与旧语义一致。
def test_h17d07_replace_discard_and_interleaved_blocks_keep_exact_semantics():
    from agent_py_agent.cli.chat_parts.tui_view_model import TuiStateStore

    store, seq = TuiStateStore(), _sequencer()
    store.publish(seq.emit("assistant_started", "started", "answer"))
    store.publish(seq.emit("thinking_started", "started", "think"))
    for text in ("甲", "乙乙", "丙丙丙"):
        store.publish(seq.emit("assistant_delta", "delta", "answer", {"text": text}))
        store.publish(seq.emit("thinking_delta", "delta", "think", {"text": text * 2}))
    store.publish(seq.emit("assistant_delta", "delta", "answer", {"text": "完整候选", "replace_text": True}))
    store.publish(seq.emit("assistant_delta", "delta", "answer", {"text": "+尾"}))
    blocks = {block.block_id: block for block in store.snapshot().active_blocks}
    assert blocks["answer"].text == "完整候选+尾"
    assert blocks["think"].text == "甲甲乙乙乙乙丙丙丙丙丙丙"
    store.publish(seq.emit("thinking_delta", "delta", "think", {"text": "未并入"}))
    store.publish(seq.emit("thinking_discarded", "completed", "think"))
    assert [block.block_id for block in store.snapshot().active_blocks] == ["answer"]
    assert not getattr(store.reducer, "_pending_text", {})  # 丢弃的块不留下待并入片段
