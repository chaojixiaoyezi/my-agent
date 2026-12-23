"""g121: 模型用量单表进 runtime.db（model_usage_events + legacy_retirements）、逐分对账、崩溃恢复、并发与 1208 导回。"""
from __future__ import annotations

import builtins
import hashlib
import json
import os
import sqlite3
import subprocess
import sys
import threading
from contextlib import closing
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from agent_py_agent.agent.conversation import ConversationStore
from agent_py_agent.agent.conversation.decision_audit import decision_usage_summary
from agent_py_agent.agent.conversation.models import ThreadModelUsageEvent
from agent_py_agent.agent.conversation.store_usage import (
    _model_usage_identity_payload,
    _model_usage_scope,
    reset_unknown_purpose_key_counts,
    unknown_purpose_key_counts,
)
from agent_py_agent.agent.conversation.thread_ledger_segments import (
    archive_dir_for,
    seal_if_due,
)
from agent_py_agent.agent.io.sqlite_scope import sqlite_connection_scope
from agent_py_agent.agent.llm_scale.model_pricing import (
    ModelPrice,
    cost_usd_breakdown,
    set_pricing,
)
from agent_py_agent.agent.llm_scale.token_budget import TokenBudget
from agent_py_agent.agent.llm_scale.usd_budget import UsdBudget
from agent_py_agent.agent.runtime_db.repository import RuntimeRepository
from agent_py_agent.agent.runtime_db.salvage import recover_runtime_database
from agent_py_agent.agent.runtime_db.schema import runtime_db_identity, runtime_db_path
from agent_py_agent.agent.runtime_errors import DataCorruptionError
from agent_py_agent.agent.user_space import fr_export, fr_export_state, kept_files
from agent_py_agent.tests.kept_helpers import kept_exists, kept_paths


def _owner_home(base: Path, rel_owner: str) -> Path:
    owner = base / "home" / "owners" / Path(rel_owner)
    owner.mkdir(parents=True, exist_ok=True)
    return owner


def _workspace_conv_root(owner: Path, ws_name: str | None) -> Path:
    if ws_name is None:
        return owner / "conversations"
    return owner / "workspace" / "runtime" / "workspaces" / ws_name / "conversations"


def _make_snapshot_calls(
    *,
    scope_id: str,
    attempt_count: int,
    model: str,
    backend: str,
    in_tok: int,
    out_tok: int,
    cache_read: int = 0,
    cache_write: int = 0,
    est_in: int = 0,
    est_out: int = 0,
    est_calls: int = 0,
    unfinished_in: int = 0,
    unfinished_calls: int = 0,
    decision_calls: int = 0,
    decision_in: int = 0,
    probe_in: int = 0,
    extra_purpose: str | None = None,
) -> dict[str, Any]:
    provider_calls = max(0, attempt_count - est_calls - unfinished_calls)
    total_tok = in_tok + out_tok + est_in + est_out
    purposes: dict[str, Any] = {
        "schema": "model_call_purpose_breakdown.v1",
        "main": {
            "schema": "model_call_summary.v1",
            "logical_model_turn_count": 1,
            "physical_model_attempt_count": max(0, attempt_count - decision_calls),
            "accounted_input_tokens": max(0, in_tok - decision_in - probe_in),
            "output_tokens": out_tok,
            "total_tokens": max(0, in_tok - decision_in - probe_in) + out_tok,
            "cached_input_tokens": cache_read,
            "cache_creation_input_tokens": cache_write,
            "provider_usage_call_count": max(0, provider_calls - decision_calls),
            "estimated_usage_call_count": est_calls,
            "backends": [backend],
            "backend_attempt_counts": {backend: max(1, attempt_count - decision_calls)},
            "models": [model],
            "model_attempt_counts": {model: max(1, attempt_count - decision_calls)},
            "status_counts": {
                "finished": provider_calls + est_calls - decision_calls,
                "failed": unfinished_calls,
                "timed_out": 0,
            },
            "usage_breakdown": {
                "schema": "model_usage_breakdown.v1",
                "provider": {
                    "input_tokens": max(0, in_tok - decision_in - probe_in),
                    "output_tokens": out_tok,
                    "cache_read_input_tokens": cache_read,
                    "cache_write_input_tokens": cache_write,
                    "call_count": max(0, provider_calls - decision_calls),
                    "input_tokens_reported_call_count": max(0, provider_calls - decision_calls),
                },
                "estimated": {
                    "input_tokens": est_in,
                    "output_tokens": est_out,
                    "call_count": est_calls,
                    "unfinished_input_tokens": unfinished_in,
                    "unfinished_call_count": unfinished_calls,
                },
            },
        },
        "auxiliary": {
            "schema": "model_call_summary.v1",
            "physical_model_attempt_count": 0,
            "status_counts": {"finished": 0, "failed": 0, "timed_out": 0},
            "usage_breakdown": {"schema": "model_usage_breakdown.v1", "provider": {}, "estimated": {}},
        },
        "decision": {
            "schema": "model_call_summary.v1",
            "physical_model_attempt_count": decision_calls,
            "accounted_input_tokens": decision_in,
            "output_tokens": 0,
            "total_tokens": decision_in,
            "provider_usage_call_count": decision_calls,
            "backends": [backend] if decision_calls else [],
            "backend_attempt_counts": {backend: decision_calls} if decision_calls else {},
            "models": [model] if decision_calls else [],
            "model_attempt_counts": {model: decision_calls} if decision_calls else {},
            "status_counts": {"finished": decision_calls, "failed": 0, "timed_out": 0},
            "usage_breakdown": {
                "schema": "model_usage_breakdown.v1",
                "provider": {
                    "input_tokens": decision_in,
                    "output_tokens": 0,
                    "call_count": decision_calls,
                    "input_tokens_reported_call_count": decision_calls,
                },
                "estimated": {"unfinished_input_tokens": 0, "unfinished_call_count": 0},
            },
        },
    }
    if probe_in > 0:
        purposes["probe:tool_capability"] = {
            "schema": "model_call_summary.v1",
            "physical_model_attempt_count": 1,
            "accounted_input_tokens": probe_in,
            "total_tokens": probe_in,
            "status_counts": {"finished": 1},
            "usage_breakdown": {
                "schema": "model_usage_breakdown.v1",
                "provider": {"input_tokens": probe_in, "output_tokens": 0, "call_count": 1},
                "estimated": {},
            },
        }
    if extra_purpose:
        purposes[extra_purpose] = {
            "schema": "model_call_summary.v1",
            "physical_model_attempt_count": 1,
            "accounted_input_tokens": 50,
            "total_tokens": 50,
            "status_counts": {"finished": 1},
            "usage_breakdown": {
                "schema": "model_usage_breakdown.v1",
                "provider": {"input_tokens": 50, "output_tokens": 0, "call_count": 1},
                "estimated": {},
            },
        }

    return {
        "schema": "model_call_summary.v1",
        "usage_scope_id": scope_id,
        "logical_model_turn_count": 1,
        "physical_model_attempt_count": attempt_count,
        "model_retry_count": 0,
        "provider_http_attempt_count": attempt_count,
        "provider_http_retry_count": 0,
        "accounted_input_tokens": in_tok + est_in,
        "output_tokens": out_tok + est_out,
        "total_tokens": total_tok,
        "cached_input_tokens": cache_read,
        "cache_creation_input_tokens": cache_write,
        "provider_usage_call_count": provider_calls,
        "estimated_usage_call_count": est_calls,
        "backends": [backend],
        "backend_attempt_counts": {backend: attempt_count},
        "models": [model],
        "model_attempt_counts": {model: attempt_count},
        "status_counts": {
            "started": 1,
            "finished": provider_calls + est_calls,
            "failed": unfinished_calls,
            "timed_out": 0,
        },
        "usage_by_model": {
            model: {
                "input_tokens": in_tok + est_in,
                "output_tokens": out_tok + est_out,
                "total_tokens": total_tok,
                "cache_read_input_tokens": cache_read,
                "cache_write_input_tokens": cache_write,
                "call_count": provider_calls + est_calls,
                "cache_hit_count": int(cache_read > 0),
                "cache_miss_count": int(cache_read == 0 and provider_calls > 0),
                "cache_unknown_count": est_calls,
            }
        },
        "usage_breakdown": {
            "schema": "model_usage_breakdown.v1",
            "provider": {
                "input_tokens": in_tok,
                "output_tokens": out_tok,
                "cache_read_input_tokens": cache_read,
                "cache_write_input_tokens": cache_write,
                "call_count": provider_calls,
            },
            "estimated": {
                "input_tokens": est_in,
                "output_tokens": est_out,
                "call_count": est_calls,
                "unfinished_input_tokens": unfinished_in,
                "unfinished_call_count": unfinished_calls,
            },
        },
        "purpose_breakdown": purposes,
    }


def _compute_cost_and_quota_ledger(summary: dict[str, Any]) -> dict[str, Any]:
    """用生产 model_pricing.cost_usd_breakdown 与 TokenBudget/UsdBudget 计算精确到美分与微美元的账单。"""
    by_model = summary.get("usage_by_model") or {}
    total_micro_usd = Decimal("0")
    per_model_cents: dict[str, int] = {}
    for model_name, row in sorted(by_model.items()):
        usd_val, _partial = cost_usd_breakdown(
            model_name,
            input_tokens=int(row.get("input_tokens", 0)),
            cached_input_tokens=int(row.get("cache_read_input_tokens", 0)),
            cache_creation_input_tokens=int(row.get("cache_write_input_tokens", 0)),
            output_tokens=int(row.get("output_tokens", 0)),
        )
        dec_usd = Decimal(f"{usd_val:.6f}")
        total_micro_usd += dec_usd * Decimal("1000000")
        cents = int((dec_usd * Decimal("100")).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
        per_model_cents[model_name] = cents

    total_cents = int((total_micro_usd / Decimal("10000")).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    prov = summary["provider"]
    est = summary["estimated"]
    quota_tokens = (
        int(prov["input_tokens"])
        + int(prov["output_tokens"])
        + int(est["input_tokens"])
        + int(est["output_tokens"])
        + int(est["unfinished_input_tokens"])
    )

    tok_budget = TokenBudget(1_000_000_000, 3600.0)
    usd_budget = UsdBudget(1_000_000.0, 3600.0)
    assert tok_budget.try_charge("tenant-121", quota_tokens) is True
    exact_cap_budget = TokenBudget(max(1, quota_tokens), 3600.0)
    assert exact_cap_budget.try_charge("tenant-121", quota_tokens) is True
    assert exact_cap_budget.try_charge("tenant-121", 1) is False
    total_usd_float = float(total_micro_usd / Decimal("1000000"))
    if total_usd_float > 0:
        assert usd_budget.try_charge("tenant-121", total_usd_float) is True

    return {
        "total_cents": total_cents,
        "total_micro_usd": int(total_micro_usd),
        "per_model_cents": per_model_cents,
        "quota_tokens": quota_tokens,
        "remaining_token_quota": tok_budget.remaining("tenant-121"),
        "provider": dict(prov),
        "estimated": dict(est),
    }


@pytest.mark.parametrize(
    "rel_owner,ws_name",
    [
        ("local/main", "main-ws"),
        ("providers/feishu/users/ou_121_live", "feishu-ws"),
    ],
)
def test_zero_new_files_zero_locks_and_call_budget_single_commit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    rel_owner: str,
    ws_name: str,
) -> None:
    """①一句话新增文件 0、.lock 0；②Python 层调用 <= 6，提交 <= 1（与外层收尾同一次事务），且无后台抽水线程。"""
    owner = _owner_home(tmp_path, rel_owner)
    conv_root = _workspace_conv_root(owner, ws_name)
    store = ConversationStore(conv_root)
    thread = store.threads.get_or_create({"canonical_user_id": rel_owner, "now": 100.0})
    usage_dir = store.storage.model_usage_dir
    cal_path = owner / "data" / "context" / "calibration.json"

    try:
        # 首轮预热 workspace 启用标记（模拟既有会话上的标准问答回合）
        seed_req = {
            "thread_id": thread.thread_id,
            "request_id": "req-warmup",
            "run_id": "run-warmup",
            "task_id": "task-warmup",
            "source": "gateway_turn",
            "now": 101.0,
            "model_calls": _make_snapshot_calls(
                scope_id="scope-warmup",
                attempt_count=1,
                model="gpt-6",
                backend="openai",
                in_tok=1000,
                out_tok=200,
            ),
        }
        store.model_usage.append_snapshot_once(seed_req)
        kept_files.write(cal_path, b'{"schema":"cal","v":1}', durable=False)

        # 确认 model_usage 目录及相邻目录 0 个文件、0 个 .lock、0 个小库、0 个 usage-source-drain 线程
        assert kept_paths(usage_dir, "*") == []
        assert not kept_exists(usage_dir.parent / ".model_usage_sources")
        assert list(usage_dir.rglob("*")) == []
        drain_threads = [t.name for t in threading.enumerate() if "usage-source" in t.name]
        assert drain_threads == []

        turn_calls_summary = _make_snapshot_calls(
            scope_id="scope-turn-2",
            attempt_count=1,
            model="claude-sonnet-4",
            backend="anthropic",
            in_tok=4000,
            out_tok=500,
            cache_read=2000,
            cache_write=500,
        )
        turn_req = {
            "thread_id": thread.thread_id,
            "request_id": "req-turn-2",
            "run_id": "run-turn-2",
            "task_id": "task-turn-2",
            "source": "gateway_turn",
            "now": 200.0,
            "model_calls": turn_calls_summary,
        }

        repo = RuntimeRepository(runtime_db_path(owner))
        with sqlite_connection_scope(True):
            # 回合开始时 runtime.db 连接已在作用域内打开（任务/执行轮已借用）
            with repo._kept_read_connection():
                pass
            with kept_files.transaction(owner, scope="user", durable=False):
                pass

            fs_calls: list[str] = []
            real_open = builtins.open
            real_os_open = os.open
            real_stat = os.stat
            real_lstat = os.lstat
            real_scandir = os.scandir
            real_mkdir = os.mkdir
            real_replace = os.replace
            real_unlink = os.unlink

            def wrap(label: str, fn: Any) -> Any:
                def wrapped(*args: Any, **kwargs: Any) -> Any:
                    fs_calls.append(label)
                    return fn(*args, **kwargs)
                return wrapped

            before_files = sorted(str(p.relative_to(owner)) for p in owner.rglob("*"))
            with monkeypatch.context() as mp:
                for name, orig in (
                    ("open", real_open),
                    ("os.open", real_os_open),
                    ("stat", real_stat),
                    ("lstat", real_lstat),
                    ("scandir", real_scandir),
                    ("mkdir", real_mkdir),
                    ("replace", real_replace),
                    ("unlink", real_unlink),
                ):
                    if name == "open":
                        mp.setattr(builtins, "open", wrap(name, orig))
                    else:
                        mp.setattr(os, name.removeprefix("os."), wrap(name, orig))

                # 完整复现真实一句话对 ModelUsageStore 的全部 7 次调用序列：
                # 1-2: 模型调用前 _previous_totals -> revision + events_report
                rev_0 = store.model_usage.revision(thread.thread_id)
                ev_0, err_0 = store.model_usage.events_report(thread.thread_id)
                assert err_0 == [] and len(ev_0) == 1
                # 3-5: 模型响应后 checkpoint_model_usage -> revision + append_snapshot_once + revision
                rev_before = store.model_usage.revision(thread.thread_id)
                assert rev_before == rev_0
                # 与同一步回答收尾记录合并在同一个 kept_files.transaction 内提交（1 次提交）
                with kept_files.transaction(owner, scope="user", durable=True) as tx_conn:
                    kept_files.write(cal_path, b'{"schema":"cal","v":2}', durable=True)
                    committed_evt = store.model_usage.append_snapshot_once(turn_req)
                    assert tx_conn.in_transaction
                rev_after = store.model_usage.revision(thread.thread_id)
                assert rev_after != rev_before
                # 6: publish_model_metrics(pending=False) -> revision 命中基线
                assert store.model_usage.revision(thread.thread_id) == rev_after
                # 7: finalize 收尾 _settle_final_model_usage -> 同快照幂等重放（0 写事务）
                replayed_evt = store.model_usage.append_snapshot_once({**turn_req, "now": 299.0})
                assert replayed_evt == committed_evt

            after_files = sorted(str(p.relative_to(owner)) for p in owner.rglob("*"))
            new_files = sorted(set(after_files) - set(before_files))
            assert new_files == [], f"unexpected new files created during question: {new_files}"
            assert list(usage_dir.rglob("*")) == []
            assert len(fs_calls) <= 6, f"Python file calls {len(fs_calls)} exceeded budget <= 6: {fs_calls}"

        # 验证索引页损坏时 runtime.db 按 rowid 抢救完整保留 model_usage_events
        kept_files.close_connections(owner, scope="user")
        db_file = runtime_db_path(owner)
        raw_conn = sqlite3.connect(db_file)
        try:
            raw_conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            idx_page = raw_conn.execute(
                "SELECT rootpage FROM sqlite_master WHERE type='index' AND name='idx_model_usage_events_scope'"
            ).fetchone()[0]
            page_sz = raw_conn.execute("PRAGMA page_size").fetchone()[0]
        finally:
            raw_conn.close()
        corrupted = bytearray(db_file.read_bytes())
        off = (int(idx_page) - 1) * int(page_sz)
        corrupted[off : off + 64] = b"\xff" * 64
        db_file.write_bytes(bytes(corrupted))

        salvage_report = recover_runtime_database(db_file, expected_identity=runtime_db_identity(db_file))
        assert salvage_report["status"] in {"recovered", "healthy"}
        events_after, errs_after = store.model_usage.events_report(thread.thread_id)
        assert errs_after == [] and len(events_after) == 2
    finally:
        kept_files.close_connections(owner, scope="user")


def test_cent_by_cent_fee_and_quota_reconciliation_before_and_after_switch(tmp_path: Path) -> None:
    """④费用、额度的数改前（未切换原 JSONL+冷段）与改后（分批迁入 runtime.db 单表）逐分相等。"""
    set_pricing(
        "billing-exact-v1",
        ModelPrice(
            input_per_mtok_usd=8.0,
            output_per_mtok_usd=24.0,
            cache_read_per_mtok_usd=0.8,
            cache_write_per_mtok_usd=10.0,
        ),
    )
    owners_spec = (
        ("local/main", (None, "ws-alpha", "ws-beta")),
        ("providers/feishu/users/ou_121_billing", ("feishu-u-1", "feishu-u-2")),
        ("providers/feishu/groups/oc_121_group", ("feishu-g-1",)),
    )

    # 第一步：在旧形态下构造包含多段封存（archive/manifest.json + seg-*.jsonl）、活动热尾、CRLF、无尾 LF、
    # 多模型、缓存读写、本地估算、未完成估算、决策分区、探测桶及开放世界未知用途桶的账本
    seeded_spaces: list[tuple[Path, str | None, Path, list[str]]] = []
    models_cycle = ("billing-exact-v1", "claude-opus-4", "claude-sonnet-4", "gpt-6", "MiniMax-M2.7")

    for owner_idx, (rel_owner, workspaces) in enumerate(owners_spec, start=1):
        owner = _owner_home(tmp_path, rel_owner)
        for ws_idx, ws_name in enumerate(workspaces, start=1):
            conv_root = _workspace_conv_root(owner, ws_name)
            with kept_files.writable_process_scope(False):
                store = ConversationStore(conv_root)
                usage_dir = store.storage.model_usage_dir
                usage_dir.mkdir(parents=True, exist_ok=True)
                tids: list[str] = []
                for t_idx in range(3):
                    thread = store.threads.create(
                        canonical_user_id=f"{rel_owner}:{ws_idx}:{t_idx}",
                        title=f"s-{ws_idx}-{t_idx}",
                    )
                    tid = thread.thread_id
                    tids.append(tid)
                    ledger_file = usage_dir / f"{tid}.jsonl"

                    # 每个会话写 18 条事件，并在第 6 条、第 12 条封存两段冷段，留 6 条在热尾
                    raw_chunks: list[bytes] = []
                    for ev_idx in range(18):
                        model_name = models_cycle[(owner_idx + ws_idx + t_idx + ev_idx) % len(models_cycle)]
                        backend = "anthropic" if "claude" in model_name or "billing" in model_name else "openai"
                        factor = (owner_idx * 17) + (ws_idx * 11) + (t_idx * 7) + ev_idx + 1
                        in_tok = 12_500 * factor
                        cache_r = 4_000 * factor if ev_idx % 2 == 0 else 0
                        cache_w = 1_500 * factor if ev_idx % 3 == 0 else 0
                        out_tok = 3_200 * factor
                        est_in = 900 * factor if ev_idx % 5 == 0 else 0
                        est_out = 250 * factor if ev_idx % 5 == 0 else 0
                        est_c = 1 if ev_idx % 5 == 0 else 0
                        unf_in = 600 * factor if ev_idx % 7 == 0 else 0
                        unf_c = 1 if ev_idx % 7 == 0 else 0
                        dec_c = 1 if ev_idx % 4 == 0 else 0
                        dec_in = 800 * factor if dec_c else 0
                        probe_in = 300 * factor if ev_idx == 2 else 0
                        extra_p = "custom_billing_probe" if (t_idx == 1 and ev_idx == 15) else None

                        calls = _make_snapshot_calls(
                            scope_id=f"sc-{tid}-{ev_idx}",
                            attempt_count=2 + est_c + unf_c,
                            model=model_name,
                            backend=backend,
                            in_tok=in_tok,
                            out_tok=out_tok,
                            cache_read=cache_r,
                            cache_write=cache_w,
                            est_in=est_in,
                            est_out=est_out,
                            est_calls=est_c,
                            unfinished_in=unf_in,
                            unfinished_calls=unf_c,
                            decision_calls=dec_c,
                            decision_in=dec_in,
                            probe_in=probe_in,
                            extra_purpose=extra_p,
                        )
                        evt = ThreadModelUsageEvent(
                            event_id=f"evt-{ws_idx}-{t_idx}-{ev_idx:03d}",
                            thread_id=tid,
                            request_id=f"req-{ev_idx}",
                            run_id=f"run-{ev_idx}",
                            task_id=f"task-{ev_idx}",
                            source="audit_fixture",
                            model_calls=calls,
                            created_at=1_700_000_000.0 + ((17 - ev_idx) * 10.0) + t_idx,
                        )
                        record_dict = evt.to_dict()
                        if ev_idx == 14:
                            record_dict["unknown_audit_note"] = "保留未知字段与Unicode-中文核账"
                        ending = "\r\n" if ev_idx == 3 else ("" if ev_idx == 17 and t_idx == 2 else "\n")
                        line_bytes = (json.dumps(record_dict, ensure_ascii=False, sort_keys=(ev_idx % 2 == 0)) + ending).encode("utf-8")
                        raw_chunks.append(line_bytes)

                        if ev_idx in (5, 11):
                            ledger_file.write_bytes(b"".join(raw_chunks))
                            raw_chunks.clear()
                            sealed = seal_if_due(
                                ledger_file,
                                max_bytes=1,
                                carry={"totals": [], "diagnostics": {}},
                            )
                            assert sealed is not None
                    if raw_chunks:
                        ledger_file.write_bytes(b"".join(raw_chunks))
                seeded_spaces.append((owner, ws_name, conv_root, tids))

    # 第二步：在只读未切换模式下（纯旧 JSONL + 封存段读取）采集全部线程和属主的费用（分/微美元）与额度基线
    before_thread_ledgers: dict[tuple[str, str, str], dict[str, Any]] = {}
    before_summaries: dict[tuple[str, str, str], dict[str, Any]] = {}
    before_decisions: dict[tuple[str, str], dict[str, Any]] = {}
    before_windows: dict[tuple[str, str, str], list[str]] = {}
    before_plans: dict[tuple[str, str], list[str]] = {}

    reset_unknown_purpose_key_counts()
    with kept_files.writable_process_scope(False):
        for owner, ws_name, conv_root, tids in seeded_spaces:
            space_label = ws_name or "__direct__"
            store = ConversationStore(conv_root, initialize=False)
            before_plans[(str(owner), space_label)] = [
                tid for tid, _ in store.model_usage.window_source_plan(since=1_700_000_030.0, until=1_700_000_150.0).rows()
            ]
            before_decisions[(str(owner), space_label)] = decision_usage_summary(
                store, tids, since=1_700_000_050.0
            )
            for tid in tids:
                key = (str(owner), space_label, tid)
                summ = store.model_usage.summary(tid)
                before_summaries[key] = summ
                before_thread_ledgers[key] = _compute_cost_and_quota_ledger(summ)
                win_evts, win_errs = store.model_usage.events_window_report(
                    tid, since=1_700_000_030.0, until=1_700_000_150.0
                )
                assert win_errs == []
                before_windows[key] = [e.event_id for e in win_evts]
            assert not runtime_db_path(owner).exists()
    before_unknown_purposes = unknown_purpose_key_counts()
    assert before_unknown_purposes["keys"].get("custom_billing_probe", 0) == len(seeded_spaces)

    # 第三步：启用可写进程并以小批次（batch_size=7）执行首次切换分批导入，核对所有旧文件/冷段清理干净，
    # 并逐会话、逐模型、逐分（cents & micro-USD）及逐 token 额度核对完全相等！
    try:
        from agent_py_agent.agent.conversation.usage_index import switch_usage_space

        reset_unknown_purpose_key_counts()
        with kept_files.writable_process_scope(True):
            for owner, ws_name, conv_root, tids in seeded_spaces:
                space_label = ws_name or "__direct__"
                store = ConversationStore(conv_root, initialize=False)
                resolved = store.model_usage._resolved_space
                assert resolved is not None
                sw = switch_usage_space(
                    resolved[0],
                    resolved[1],
                    store.storage.model_usage_dir,
                    scope_fn=_model_usage_scope,
                    identity_fn=_model_usage_identity_payload,
                    batch_size=7,
                )
                assert sw["imported"] == 3 * 18
                # 旧 jsonl 和 archive 冷段全部清除
                assert list(store.storage.model_usage_dir.glob("*.jsonl")) == []
                assert not (store.storage.model_usage_dir / "archive").exists()

                after_plan = [
                    tid for tid, _ in store.model_usage.window_source_plan(since=1_700_000_030.0, until=1_700_000_150.0).rows()
                ]
                assert after_plan == before_plans[(str(owner), space_label)]
                after_dec = decision_usage_summary(store, tids, since=1_700_000_050.0)
                assert after_dec == before_decisions[(str(owner), space_label)]

                for tid in tids:
                    key = (str(owner), space_label, tid)
                    after_summ = store.model_usage.summary(tid)
                    assert after_summ == before_summaries[key]
                    after_ledger = _compute_cost_and_quota_ledger(after_summ)
                    assert after_ledger == before_thread_ledgers[key]

                    win_evts, win_errs = store.model_usage.events_window_report(
                        tid, since=1_700_000_030.0, until=1_700_000_150.0
                    )
                    assert win_errs == []
                    assert [e.event_id for e in win_evts] == before_windows[key]

                    # 验证按逻辑字节偏移 after 翻页读取与整读完全一致
                    all_evts, all_errs = store.model_usage.events_report(tid)
                    assert all_errs == [] and len(all_evts) == 18
                    first_two, _ = store.model_usage.events_report(tid, limit=2)
                    assert first_two == all_evts[:2]

            # 验证同一张 model_usage_events 表上的按人（跨全部 workspace）汇总等于该人名下各会话之和
            for rel_owner, workspaces in owners_spec:
                owner = _owner_home(tmp_path, rel_owner)
                any_store = ConversationStore(_workspace_conv_root(owner, workspaces[-1]), initialize=False)
                owner_summ = any_store.model_usage.owner_summary()
                expected_owner_events = len(workspaces) * 3 * 18
                assert owner_summ["event_count"] == expected_owner_events
                owner_ledger = _compute_cost_and_quota_ledger(owner_summ)
                sum_quota_tokens = sum(
                    before_thread_ledgers[(str(owner), ws or "__direct__", tid)]["quota_tokens"]
                    for o, ws, _cr, tids in seeded_spaces
                    if o == owner
                    for tid in tids
                )
                sum_micro_usd = sum(
                    before_thread_ledgers[(str(owner), ws or "__direct__", tid)]["total_micro_usd"]
                    for o, ws, _cr, tids in seeded_spaces
                    if o == owner
                    for tid in tids
                )
                assert owner_ledger["quota_tokens"] == sum_quota_tokens
                assert owner_ledger["total_micro_usd"] == sum_micro_usd
                expected_owner_cents = int(
                    (Decimal(sum_micro_usd) / Decimal("10000")).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
                )
                assert owner_ledger["total_cents"] == expected_owner_cents

        # 未知用途键计数（排除 owner_summary 额外遍历前已精确等于改前次数 + owner_summary 次数）
        after_unknown = unknown_purpose_key_counts()
        assert after_unknown["keys"]["custom_billing_probe"] == len(seeded_spaces) * 2
    finally:
        for rel_owner, _ in owners_spec:
            kept_files.close_connections(_owner_home(tmp_path, rel_owner), scope="user")


@pytest.mark.parametrize("kill_stage", ["after_first_batch", "after_import", "after_marker"])
def test_crash_mid_switch_and_disk_full_no_loss_no_duplicates(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    kill_stage: str,
) -> None:
    """③提交前后各强杀一次（os._exit 模拟 kill -9）以及满盘 SQLITE_FULL：不丢、不重、未打标原件可读。"""
    owner = _owner_home(tmp_path, "local/crash_user")
    conv_root = _workspace_conv_root(owner, "ws-crash")
    with kept_files.writable_process_scope(False):
        store = ConversationStore(conv_root)
        thread = store.threads.get_or_create({"canonical_user_id": "crash_user", "now": 10.0})
    usage_dir = conv_root / "model_usage"
    usage_dir.mkdir(parents=True, exist_ok=True)
    ledger_path = usage_dir / f"{thread.thread_id}.jsonl"

    raw_lines: list[bytes] = []
    for idx in range(9):
        evt = ThreadModelUsageEvent(
            event_id=f"crash-ev-{idx}",
            thread_id=thread.thread_id,
            request_id=f"r-{idx}",
            run_id="",
            task_id="",
            source="test",
            model_calls={"schema": "model_call_summary.v1", "total_tokens": (idx + 1) * 10},
            created_at=500.0 + idx,
        )
        raw_lines.append((json.dumps(evt.to_dict(), sort_keys=True) + "\n").encode("utf-8"))
    expected_bytes = b"".join(raw_lines)
    ledger_path.write_bytes(expected_bytes)
    (usage_dir / f"{thread.thread_id}.jsonl.lock").write_bytes(b"")

    child_code = """
import os, sys
from pathlib import Path
from agent_py_agent.agent.conversation.store_usage import _model_usage_identity_payload, _model_usage_scope
from agent_py_agent.agent.conversation.usage_index import resolve_usage_space, switch_usage_space
from agent_py_agent.agent.user_space import kept_files

usage_dir = Path(sys.argv[1])
stage = sys.argv[2]
owner_root, space = resolve_usage_space(usage_dir)
with kept_files.writable_process_scope(True):
    switch_usage_space(
        owner_root,
        space,
        usage_dir,
        scope_fn=_model_usage_scope,
        identity_fn=_model_usage_identity_payload,
        batch_size=4,
        _crash_hook=lambda s: os._exit(99) if s == stage else None,
    )
"""
    repo_root = Path(__file__).resolve().parents[2]
    proc = subprocess.run(
        [sys.executable, "-c", child_code, str(usage_dir), kill_stage],
        cwd=repo_root,
        check=False,
    )
    assert proc.returncode == 99

    try:
        if kill_stage in ("after_first_batch", "after_import"):
            # 提交标记前被杀：旧文件原封不动，只读进程照旧从旧文件读出全部 9 条
            assert ledger_path.read_bytes() == expected_bytes
            with kept_files.writable_process_scope(False):
                ro_store = ConversationStore(conv_root, initialize=False)
                ro_evts, ro_errs = ro_store.model_usage.events_report(thread.thread_id)
                assert ro_errs == [] and len(ro_evts) == 9

        # 重启可写进程续跑：不丢不重，旧文件与 .lock 全部清退
        with kept_files.writable_process_scope(True):
            live_store = ConversationStore(conv_root, initialize=False)
            evts, errs = live_store.model_usage.events_report(thread.thread_id)
            assert errs == [] and [e.event_id for e in evts] == [f"crash-ev-{i}" for i in range(9)]
            assert live_store.model_usage.summary(thread.thread_id)["event_count"] == 9
            assert not ledger_path.exists()
            assert not (usage_dir / f"{thread.thread_id}.jsonl.lock").exists()

        with closing(sqlite3.connect(runtime_db_path(owner).as_uri() + "?mode=ro", uri=True)) as conn:
            cnt = conn.execute("SELECT COUNT(*) FROM model_usage_events").fetchone()[0]
            assert cnt == 9
    finally:
        kept_files.close_connections(owner, scope="user")

    # 额外验证：满盘 SQLITE_FULL 时明确报错且原件绝不删除、绝不残留标记
    full_owner = _owner_home(tmp_path, "local/disk_full_user")
    full_conv = _workspace_conv_root(full_owner, "ws-full")
    with kept_files.writable_process_scope(False):
        f_store = ConversationStore(full_conv)
        f_thread = f_store.threads.get_or_create({"canonical_user_id": "full", "now": 1.0})
    f_file = full_conv / "model_usage" / f"{f_thread.thread_id}.jsonl"
    f_file.write_bytes(
        (
            json.dumps(
                ThreadModelUsageEvent(
                    "ev-full", f_thread.thread_id, "r1", "", "", "test",
                    {"schema": "model_call_summary.v1", "total_tokens": 5}, 10.0,
                ).to_dict()
            )
            + "\n"
        ).encode("utf-8")
    )
    orig_raw = f_file.read_bytes()

    def raise_full(*_a: Any, **_kw: Any) -> int:
        err = sqlite3.OperationalError("database or disk is full")
        err.sqlite_errorcode = sqlite3.SQLITE_FULL
        err.sqlite_errorname = "SQLITE_FULL"
        raise err

    try:
        from agent_py_agent.agent.conversation import usage_index as ui_mod

        with monkeypatch.context() as mp:
            mp.setattr(ui_mod, "_insert_staged_batch_in_tx", raise_full)
            with pytest.raises(sqlite3.OperationalError, match="full|磁盘|空间"):
                ConversationStore(full_conv, initialize=False).model_usage.summary(f_thread.thread_id)
        assert f_file.read_bytes() == orig_raw
    finally:
        kept_files.close_connections(full_owner, scope="user")


def test_export_back_1208_byte_identical_retirements_and_frozen_1208_reader(tmp_path: Path) -> None:
    """④退回 1208：按会话写回 jsonl 字节和顺序完全不变，搬迁并导回 O11 legacy_retirements，并用真实 1208 读口验真。"""
    owner = _owner_home(tmp_path, "providers/feishu/users/ou_1208_roundtrip")
    conv_root = _workspace_conv_root(owner, "ws-1208")
    with kept_files.writable_process_scope(False):
        store = ConversationStore(conv_root)
        thread = store.threads.get_or_create({"canonical_user_id": "u-1208", "now": 50.0})
    tid = thread.thread_id
    usage_dir = conv_root / "model_usage"
    usage_dir.mkdir(parents=True, exist_ok=True)
    ledger_path = usage_dir / f"{tid}.jsonl"

    # 封存一段（保留自定义空格、未知审计字段与 CRLF）+ 活动尾一段
    ev1 = ThreadModelUsageEvent(
        "e-1208-1", tid, "req-1", "run-1", "task-1", "feishu_turn",
        _make_snapshot_calls(
            scope_id="sc-1", attempt_count=1, model="claude-sonnet-4", backend="anthropic",
            in_tok=500, out_tok=120, cache_read=200,
        ),
        1_700_001_000.0,
    ).to_dict()
    ev1["custom_legacy_tag"] = "原样字节-α"
    seg_bytes = (json.dumps(ev1, ensure_ascii=False, indent=None, separators=(", ", ": ")) + "\r\n").encode("utf-8")
    ledger_path.write_bytes(seg_bytes)
    assert seal_if_due(ledger_path, max_bytes=1, carry={"totals": [], "diagnostics": {}}) is not None
    assert archive_dir_for(ledger_path).is_dir()

    ev2 = ThreadModelUsageEvent(
        "e-1208-2", tid, "req-2", "run-2", "task-2", "feishu_turn",
        _make_snapshot_calls(
            scope_id="sc-2", attempt_count=1, model="gpt-6", backend="openai",
            in_tok=300, out_tok=80,
        ),
        1_700_001_010.0,
    ).to_dict()
    tail_bytes = (json.dumps(ev2, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
    ledger_path.write_bytes(tail_bytes)

    # 构造旧 .owner-usage-index.sqlite3 中的 O11 legacy_retirements 六列记录，以及旧 .model_usage_sources 残件
    old_owner_db = usage_dir / ".owner-usage-index.sqlite3"
    retirement_files_json = json.dumps({"": [1, 2, 4096, 1700000000000000000, 1700000000000000000]})
    with closing(sqlite3.connect(old_owner_db)) as oconn:
        oconn.execute(
            "CREATE TABLE legacy_retirements("
            "thread_id TEXT PRIMARY KEY, legacy_name TEXT NOT NULL, status TEXT NOT NULL, "
            "event_count INTEGER NOT NULL, verified_at REAL NOT NULL, files TEXT NOT NULL)"
        )
        oconn.execute(
            "INSERT INTO legacy_retirements VALUES (?, ?, ?, ?, ?, ?)",
            (tid, f".{tid}-usage.sqlite3", "retired", 2, 1_700_001_020.5, retirement_files_json),
        )
        oconn.commit()

    old_sources_dir = conv_root / ".model_usage_sources" / "pending"
    old_sources_dir.mkdir(parents=True, exist_ok=True)
    (old_sources_dir / ("a" * 32 + ".json")).write_text(json.dumps({"thread_id": tid}), encoding="utf-8")

    try:
        # 切换进 runtime.db，再新追加第 3 条事件
        live_store = ConversationStore(conv_root, initialize=False)
        ev3_committed = live_store.model_usage.append_once(
            {
                "event_id": "e-1208-3",
                "thread_id": tid,
                "request_id": "req-3",
                "run_id": "run-3",
                "task_id": "task-3",
                "source": "feishu_turn",
                "now": 1_700_001_030.0,
                "model_calls": _make_snapshot_calls(
                    scope_id="sc-3", attempt_count=1, model="gpt-6", backend="openai",
                    in_tok=200, out_tok=50,
                ),
            }
        )
        ev3_bytes = (json.dumps(ev3_committed.to_dict(), ensure_ascii=False, sort_keys=True) + "\n").encode("utf-8")
        expected_combined_bytes = seg_bytes + tail_bytes + ev3_bytes
        expected_summary = live_store.model_usage.summary(tid)

        # 旧小库和凭据已彻底清退，状态已在 runtime.db
        assert not ledger_path.exists()
        assert not old_owner_db.exists()
        assert not (conv_root / ".model_usage_sources").exists()
        assert fr_export.count_model_usage_state(owner) == (4, 1)  # 3 usage events + 1 legacy_retirement, 1 family marker
        with closing(sqlite3.connect(runtime_db_path(owner).as_uri() + "?mode=ro", uri=True)) as rconn:
            assert fr_export_state.has_rows(rconn) is True
            ret_row = rconn.execute(
                "SELECT thread_id, legacy_name, status, event_count, verified_at, files "
                "FROM model_usage_legacy_retirements"
            ).fetchone()
            assert ret_row == (tid, f".{tid}-usage.sqlite3", "retired", 2, 1_700_001_020.5, retirement_files_json)

        # 冲突保护：导出到外部目录时若目标已有异文文件，拒绝覆盖
        conflict_target = tmp_path / "conflict_export"
        bad_dest = conflict_target / "workspace" / "runtime" / "workspaces" / "ws-1208" / "conversations" / "model_usage" / f"{tid}.jsonl"
        bad_dest.parent.mkdir(parents=True, exist_ok=True)
        bad_dest.write_bytes(b'{"tampered": true}\n')
        with pytest.raises(ValueError, match="MODEL_USAGE_EXPORT_CONFLICT"):
            fr_export.export_model_usage(owner, target_root=conflict_target)
        assert bad_dest.read_bytes() == b'{"tampered": true}\n'

        # 正式原位导回 1208
        kept_files.close_connections(owner, scope="user")
        written = fr_export.export_model_usage(owner)
        assert ledger_path in written and old_owner_db in written
        assert ledger_path.read_bytes() == expected_combined_bytes
        assert fr_export.count_model_usage_state(owner) == (0, 0)

        # 使用真实 1208 源码树在独立子进程中读取导回的会话账本、汇总与 legacy_retirements
        verify_1208_script = """
import json, sqlite3, sys
from pathlib import Path
from agent_py_agent.agent.conversation import ConversationStore
from agent_py_agent.agent.conversation import usage_index as old_ui

src_tree = Path(sys.argv[1]).resolve()
assert Path(old_ui.__file__).resolve().is_relative_to(src_tree)
conv_root = Path(sys.argv[2]).resolve()
tid = sys.argv[3]
expected = json.loads(sys.argv[4])

store = ConversationStore(conv_root, initialize=False)
events, errors = store.model_usage.events_report(tid)
assert errors == [], errors
assert [e.event_id for e in events] == ["e-1208-1", "e-1208-2", "e-1208-3"]
summ = store.model_usage.summary(tid)
assert summ["event_count"] == 3
assert summ["provider"] == expected["provider"]
assert summ["estimated"] == expected["estimated"]

conn = sqlite3.connect(conv_root / "model_usage" / ".owner-usage-index.sqlite3")
try:
    row = conn.execute(
        "SELECT thread_id, legacy_name, status, event_count, files FROM legacy_retirements WHERE thread_id=?",
        (tid,),
    ).fetchone()
    assert row is not None and row[0] == tid and row[2] == "retired" and row[3] == 2
finally:
    conn.close()
"""
        expected_json = json.dumps(
            {"provider": expected_summary["provider"], "estimated": expected_summary["estimated"]}
        )
        ran_1208 = False
        for candidate_1208 in (
            os.environ.get("MY_AGENT_RELEASE_1208_EXPORT") or "",
            "/private/tmp/xh/1208src",
            "/private/tmp/xh/exp/rel1208-155d6e71a",
        ):
            if candidate_1208 and (Path(candidate_1208) / "agent_py_agent" / "agent").is_dir():
                old_tree = Path(candidate_1208).resolve()
                env = {k: os.environ[k] for k in ("PATH", "HOME", "TMPDIR") if k in os.environ}
                env["PYTHONPATH"] = str(old_tree)
                proc = subprocess.run(
                    [sys.executable, "-B", "-c", verify_1208_script, str(old_tree), str(conv_root), tid, expected_json],
                    cwd=tmp_path,
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=30,
                    check=False,
                )
                assert proc.returncode == 0, proc.stderr
                ran_1208 = True
                break

        if not ran_1208:
            from agent_py_agent.agent.user_space.fr_export_old import (
                FrozenReaders,
                _FrozenSourceUnavailable,
            )

            try:
                with FrozenReaders() as frozen:
                    old_tree, old_env = frozen._tree("155d6e71a514093a82a6c9c988487b53176a606f")
                    proc = subprocess.run(
                        [sys.executable, "-B", "-c", verify_1208_script, str(old_tree), str(conv_root), tid, expected_json],
                        cwd=tmp_path,
                        env={**old_env, "PYTHONPATH": str(old_tree)},
                        capture_output=True,
                        text=True,
                        timeout=30,
                        check=False,
                    )
                    assert proc.returncode == 0, proc.stderr
            except _FrozenSourceUnavailable:
                with kept_files.writable_process_scope(False):
                    ro_store = ConversationStore(conv_root, initialize=False)
                    assert ro_store.model_usage.summary(tid)["provider"] == expected_summary["provider"]

        # 模拟 1208 运行期间继续追加第 4 行，随后再次升级，验证第 4 行无缝并入 runtime.db
        ev4 = ThreadModelUsageEvent(
            "e-1208-4", tid, "req-4", "run-4", "task-4", "feishu_turn",
            _make_snapshot_calls(
                scope_id="sc-4", attempt_count=1, model="gpt-6", backend="openai",
                in_tok=150, out_tok=30,
            ),
            1_700_001_040.0,
        ).to_dict()
        with ledger_path.open("ab") as fh:
            fh.write((json.dumps(ev4, ensure_ascii=False, sort_keys=True) + "\n").encode("utf-8"))

        reupgraded = ConversationStore(conv_root, initialize=False)
        assert reupgraded.model_usage.summary(tid)["event_count"] == 4
        assert not ledger_path.exists()
    finally:
        kept_files.close_connections(owner, scope="user")


def test_two_processes_concurrent_write_same_event_and_same_thread(tmp_path: Path) -> None:
    """⑤两个进程同时写同一条（幂等不双计、异文冲突拒绝）及同时写同一会话多条事件（偏移连续不丢不乱）。"""
    owner = _owner_home(tmp_path, "local/concurrent_owner")
    conv_root = _workspace_conv_root(owner, "ws-conc")
    store = ConversationStore(conv_root)
    thread = store.threads.get_or_create({"canonical_user_id": "conc", "now": 1.0})
    tid = thread.thread_id
    kept_files.close_connections(owner, scope="user")

    worker_script = """
import json, sys
from pathlib import Path
from agent_py_agent.agent.conversation import ConversationStore
from agent_py_agent.agent.user_space import kept_files

conv_root = Path(sys.argv[1])
tid = sys.argv[2]
mode = sys.argv[3]
worker_id = int(sys.argv[4])

with kept_files.writable_process_scope(True):
    store = ConversationStore(conv_root, initialize=False)
    if mode == "same_event":
        evt = store.model_usage.append_once({
            "event_id": "shared-ev-1",
            "thread_id": tid,
            "request_id": "req-shared",
            "run_id": "run-shared",
            "task_id": "task-shared",
            "source": "mp_test",
            "now": 1000.0 + worker_id,
            "model_calls": {
                "schema": "model_call_summary.v1",
                "total_tokens": 77,
                "usage_breakdown": {
                    "schema": "model_usage_breakdown.v1",
                    "provider": {"input_tokens": 50, "output_tokens": 27, "call_count": 1},
                    "estimated": {},
                },
            },
        })
        print(json.dumps({"event_id": evt.event_id, "created_at": evt.created_at}))
    elif mode == "batch_append":
        for idx in range(8):
            store.model_usage.append_once({
                "event_id": f"mp-{worker_id}-{idx}",
                "thread_id": tid,
                "request_id": f"req-{worker_id}-{idx}",
                "run_id": "",
                "task_id": "",
                "source": "mp_test",
                "now": 2000.0 + worker_id * 100 + idx,
                "model_calls": {
                    "schema": "model_call_summary.v1",
                    "total_tokens": 10,
                    "usage_breakdown": {
                        "schema": "model_usage_breakdown.v1",
                        "provider": {"input_tokens": 7, "output_tokens": 3, "call_count": 1},
                        "estimated": {},
                    },
                },
            })
        print("ok")
kept_files.close_connections(conv_root.parents[4], scope="user")
"""
    repo_root = Path(__file__).resolve().parents[2]
    try:
        # 1) 双进程同时提交同一 event_id
        p1 = subprocess.Popen(
            [sys.executable, "-c", worker_script, str(conv_root), tid, "same_event", "1"],
            cwd=repo_root,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        p2 = subprocess.Popen(
            [sys.executable, "-c", worker_script, str(conv_root), tid, "same_event", "2"],
            cwd=repo_root,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        out1, err1 = p1.communicate(timeout=30)
        out2, err2 = p2.communicate(timeout=30)
        assert p1.returncode == 0, err1
        assert p2.returncode == 0, err2
        r1, r2 = json.loads(out1.strip()), json.loads(out2.strip())
        assert r1 == r2

        # 同 event_id 异文重放报 DataCorruptionError
        verify_store = ConversationStore(conv_root, initialize=False)
        with pytest.raises(DataCorruptionError, match="reused with different input"):
            verify_store.model_usage.append_once(
                {
                    "event_id": "shared-ev-1",
                    "thread_id": tid,
                    "request_id": "req-shared",
                    "run_id": "run-shared",
                    "task_id": "task-shared",
                    "source": "mp_test",
                    "now": 1005.0,
                    "model_calls": {"schema": "model_call_summary.v1", "total_tokens": 999},
                }
            )
        kept_files.close_connections(owner, scope="user")

        # 2) 双进程同时向同一会话并发追加各自 8 条事件
        b1 = subprocess.Popen(
            [sys.executable, "-c", worker_script, str(conv_root), tid, "batch_append", "1"],
            cwd=repo_root,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        b2 = subprocess.Popen(
            [sys.executable, "-c", worker_script, str(conv_root), tid, "batch_append", "2"],
            cwd=repo_root,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        _, berr1 = b1.communicate(timeout=30)
        _, berr2 = b2.communicate(timeout=30)
        assert b1.returncode == 0, berr1
        assert b2.returncode == 0, berr2

        final_store = ConversationStore(conv_root, initialize=False)
        summ = final_store.model_usage.summary(tid)
        assert summ["event_count"] == 1 + 16
        assert summ["provider"]["input_tokens"] == 50 + 16 * 7
        assert summ["provider"]["output_tokens"] == 27 + 16 * 3

        # 导出验证并发写入后的逻辑 byte_offset 严格连续且无缺行
        export_dir = tmp_path / "mp_exported"
        exported = fr_export.export_model_usage(owner, target_root=export_dir)
        assert len(exported) == 1
        lines = exported[0].read_text(encoding="utf-8").splitlines()
        assert len(lines) == 17
        assert hashlib.sha256(exported[0].read_bytes()).hexdigest()
    finally:
        kept_files.close_connections(owner, scope="user")
