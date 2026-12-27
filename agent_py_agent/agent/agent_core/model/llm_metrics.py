"""LLM 热路径 RED + token 埋点(审计 #19):agent_core 每次模型调用发指标到默认 registry。

原状:已有自建 Prometheus metrics 但只在 ingress/worker 平面接线,agent_core 的 LLM 调用热路径
零埋点——最该被企业告警消费的 RED(速率/错误/延迟)指标在跑起来的 agent 里是空的。本模块在
LLM 调用 seam 发 calls/duration/tokens 指标到 default_registry(),/metrics 即可被告警消费。

铁律:埋点全程异常隔离——发指标出错绝不冒泡、绝不影响 LLM 调用本身(热路径稳定性第一)。
指标实例一次创建复用，热路径只更新已注册指标。
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import sqlite3
import threading
import time
import weakref
from contextlib import contextmanager
from dataclasses import dataclass
from itertools import islice
from pathlib import Path
from typing import TYPE_CHECKING

from ...observability.metrics import record_cost_accounting_issue
from ...runtime_context import current_task_attributes
from ...runtime_db.schema import ensure_model_record_schema, runtime_db_path
from ...settings.parameter_changes import mask_value
from .usage import input_token_usage, normalize_usage, output_token_usage

if TYPE_CHECKING:
    from ...llm_scale.cost_ledger import CostLedger


@dataclass(frozen=True)
class _LlmMetrics:
    calls: object       # Counter:按 backend/outcome
    duration: object    # Histogram:调用耗时秒
    input_tokens: object   # Counter:输入 token 累计
    output_tokens: object  # Counter:输出 token 累计
    cost: object        # Counter:累计 USD 成本(按 model,审计 #19 残余)


_METRICS: _LlmMetrics | None = None
_LOCK = threading.Lock()


def _metrics() -> _LlmMetrics:
    global _METRICS
    with _LOCK:
        if _METRICS is None:
            from ...observability.metrics import default_registry

            reg = default_registry()
            _METRICS = _LlmMetrics(
                calls=reg.counter("agent_llm_calls_total", "LLM 调用数(按 backend/outcome)"),
                duration=reg.histogram("agent_llm_duration_seconds", "LLM 调用耗时(秒)"),
                input_tokens=reg.counter("agent_llm_input_tokens_total", "LLM 输入 token 累计"),
                output_tokens=reg.counter("agent_llm_output_tokens_total", "LLM 输出 token 累计"),
                cost=reg.counter("agent_llm_cost_usd_total", "LLM 累计 USD 成本(按 model)"),
            )
        return _METRICS


# LLM: outcome 只有三个固定取值：ok / error / not_sent。not_sent 是"发送前被本地拒绝、一次 HTTP 都没发出"
#   （60-TUI 2026-11-27：879 次 ≤50 ms 的"OpenAICompatibleBackend 错误"里混着共享退避未放行、预算拒绝），
#   它不是供应商或上游错误，所以不计入 error，也不观察耗时——约 0 秒的本地拒绝会撑大延迟直方图的低档位，冒充秒错。
#   not_sent 只在 ok=False 时生效，由调用方按 is_pre_send_rejection 与本次是否观察到物理尝试判定。
def record_llm_call(
    backend_label: str, duration_seconds: float, response: object, ok: bool, *, not_sent: bool = False,
) -> None:
    """发一次 LLM 调用的 RED + token 指标。异常隔离:埋点失败只吞不冒泡(绝不破坏 LLM 调用)。"""
    try:
        metrics = _metrics()
        labels = {"backend": backend_label}
        if not ok and not_sent:
            metrics.calls.inc(labels={"backend": backend_label, "outcome": "not_sent"})
            return
        metrics.calls.inc(labels={"backend": backend_label, "outcome": "ok" if ok else "error"})
        metrics.duration.observe(max(0.0, duration_seconds), labels=labels)
        _record_tokens(metrics, labels, response)
    except Exception:
        pass  # 埋点绝不影响 LLM 调用(审计 #19,热路径稳定性第一)


# LLM: 只认契约写明"本次未发起请求"的本地拒绝类型：共享退避窗口未放行、供应商重试期限已到、
#   请求 token 预算无法容纳。其余异常（含取消、超时、传输错误）一律仍按 error 计，宁可多算错误也不藏上游故障。
#   类型判定只说明"最后这次没发"；同一次调用里更早的物理尝试是否已失败，由调用方另行确认。
# 函数用途: 判断一次失败的模型调用是否是发送前的本地拒绝（不是供应商/上游错误）。
def is_pre_send_rejection(error: BaseException | None) -> bool:
    if error is None:
        return False
    from ...backends.provider_backoff import ProviderRetryBlocked, ProviderRetryBudgetExpired
    from ...backends.request_budget import RequestBudgetExceeded

    return isinstance(error, (ProviderRetryBlocked, ProviderRetryBudgetExpired, RequestBudgetExceeded))


def _record_tokens(metrics: _LlmMetrics, labels: dict, response: object) -> None:
    if response is None:
        return
    inp = input_token_usage(response) or 0
    out = output_token_usage(response) or 0
    if inp:
        metrics.input_tokens.inc(inp, labels=labels)
    if out:
        metrics.output_tokens.inc(out, labels=labels)


def cost_ledger_for_agent(agent: object) -> CostLedger:
    """普通和辅助模型调用共用宿主解析结果。只有具备配置和归属的 Agent 才能持久化。"""
    from ...llm_scale.cost_ledger import global_cost_ledger, local_cost_ledger

    config = getattr(agent, "config", None)
    if getattr(config, "local_cost_persistence", "memory") != "daily":
        return global_cost_ledger()
    owner = getattr(config, "my_agent_owner_id", "")
    if not isinstance(owner, str) or not owner.strip():
        record_cost_accounting_issue("owner_missing")
        return global_cost_ledger()
    metrics_dir = getattr(getattr(agent, "home_paths", None), "system_metrics_dir", None)
    if not isinstance(metrics_dir, Path) or not metrics_dir.is_absolute():
        record_cost_accounting_issue("runtime_path_missing")
        return global_cost_ledger()
    return local_cost_ledger(metrics_dir)


def record_run_cost(
    owner: str, run_id: str, model: str, response: object, *, ledger: CostLedger | None = None, api_base: str = "",
) -> None:
    """按真实 token 算成本,累计到全局台账的 tenant(owner)/run 维度(审计 #19/#2:成本接到 run 层)。

    在 generate_model_response 层调用——那里有 owner(config)+run_id(params)+model(backend),
    宿主可传入已选定的持久账本；默认仍在进程中记录。异常隔离:埋点失败只吞不冒泡。
    api_base 是后端端点：自部署/本机端点上没配单价的模型不按保守默认记 USD（见 model_pricing.self_hosted_unpriced）。
    """
    if not model or response is None:
        return
    try:
        from ...llm_scale.cost_ledger import global_cost_ledger
        from ...llm_scale.model_pricing import self_hosted_unpriced

        if self_hosted_unpriced(model, api_base):
            # 自部署模型按 token 不产生供应商账单；只记一次覆盖缺口原因，不把保守默认价写进租户/run 成本。
            record_cost_accounting_issue("self_hosted_unpriced")
            return
        cost, partial = usage_cost_usd(model, response)
        if partial:
            record_cost_accounting_issue("partial_pricing")
        if cost > 0:
            selected = global_cost_ledger() if ledger is None else ledger
            selected.record(cost, tenant=owner or "", run_id=run_id or "")
    except Exception:
        record_cost_accounting_issue("record_error")


def record_llm_cost(model: str, response: object, *, api_base: str = "") -> None:
    """按模型单价算这次响应的真实 USD 成本,累计到 agent_llm_cost_usd_total{model}(审计 #19 残余)。

    接 LLM 热路径,让"花了多少钱"在 /metrics 可观测可告警。异常隔离:埋点失败只吞不冒泡。
    按 model 维度(seam 处可达 backend.model_name);按租户/run 累计需请求上下文穿透,留专项。
    api_base 为自部署/本机端点且模型没配单价时不累计（不把保守默认价当真实花费，免得误触成本告警）。
    """
    if not model or response is None:
        return
    try:
        from ...llm_scale.model_pricing import self_hosted_unpriced

        if self_hosted_unpriced(model, api_base):
            return
        cost, _partial = usage_cost_usd(model, response)
        if cost > 0:
            _metrics().cost.inc(cost, labels={"model": model})
    except Exception:
        pass  # 成本埋点绝不影响 LLM 调用


# LLM: 计费只读协议归一的用量（总输入/缓存命中/缓存写入/输出），不自己猜协议；分档价缺失时
# 返回 partial=True 供调用方标注估算不完整。异常一律不外抛，埋点不能影响模型调用。
# 函数用途: 用归一用量估算一次响应的 USD 成本。
def usage_cost_usd(model: str, response: object) -> tuple[float, bool]:
    from ...llm_scale.model_pricing import cost_usd_breakdown

    normalized = normalize_usage(response)
    return cost_usd_breakdown(
        model,
        input_tokens=normalized.input_tokens,
        cached_input_tokens=normalized.cached_input_tokens,
        cache_creation_input_tokens=normalized.cache_creation_input_tokens,
        output_tokens=normalized.output_tokens,
    )


def reset_for_test() -> None:
    """测试钩子:清掉已创建的指标实例(下次按当前 default_registry 重建)。"""
    global _METRICS
    with _LOCK:
        _METRICS = None


# 单条模型调用元数据序列化后的字节上限。
LLM_RECORDS_METADATA_MAX_BYTES = 4096
# 每批清理过期模型调用记录的最大行数。
LLM_RECORDS_PRUNE_BATCH_ROWS = 500


@contextmanager
def _record_database(owner_home):
    """活跃用户沿运行库事务记账。独立调用只补记账表和按户查询的时间索引。"""
    from ...io.sqlite_pool import close_sqlite_on_error, open_budgeted_sqlite
    from ...io.sqlite_scope import SQLiteCommitDurability, sqlite_commit_durability
    from ...runtime_db.recovery_guard import sqlite_attempt_busy_timeout
    from ...user_space import kept_files

    path = runtime_db_path(Path(owner_home)).absolute()
    repo = kept_files._USER_REPOS.get(str(path))
    if repo is not None:
        with (sqlite_commit_durability(SQLiteCommitDurability.POST_EFFECT),
              repo.transaction() as conn, sqlite_attempt_busy_timeout(conn, 5000)):
            yield conn
        return

    path.parent.mkdir(parents=True, exist_ok=True)
    with close_sqlite_on_error(open_budgeted_sqlite(path, timeout=5)) as conn, conn:
        conn.row_factory = sqlite3.Row
        conn.execute("BEGIN IMMEDIATE")
        ensure_model_record_schema(conn)
        yield conn
    conn.close()


def _json(value):
    return json.dumps(value, ensure_ascii=False, separators=(',', ':'), sort_keys=True, allow_nan=False)


def _metadata(raw, *, usage_facts=None):
    """先移除正文再复用参数台账脱敏口；只接纳有界 JSON，不序列化任意对象。"""
    budget = [200]

    def clean(value, depth=0):
        budget[0] -= 1
        if budget[0] < 0 or depth > 12:
            return None
        if isinstance(value, dict):
            return {str(k)[:128]: clean(v, depth + 1) for k, v in islice(value.items(), 100)
                    if str(k).lower() not in {
                        'prompt', 'prompts', 'output', 'input', 'messages', 'response', 'content', 'text',
                        'system_prompt', 'user_prompt', 'completion', 'completion_text', 'response_text',
                    }}
        if isinstance(value, (list, tuple)):
            return [clean(v, depth + 1) for v in islice(value, 100)]
        if isinstance(value, str):
            return value[:LLM_RECORDS_METADATA_MAX_BYTES]
        if value is None or type(value) in (bool, int):
            return value
        if isinstance(value, float) and math.isfinite(value):
            return value
        return None

    value = clean(raw if isinstance(raw, dict) else {})
    from ...settings.user_config_capability import masked_structure

    value = masked_structure('metadata', value)
    # 保留位只来自已归一的数值事实，不接收调用方伪造值；超限先裁普通元数据。
    value.pop('usage_facts', None)
    if usage_facts:
        value = {'usage_facts': usage_facts, **value}
    encoded = _json(value)
    while len(encoded.encode('utf-8')) > LLM_RECORDS_METADATA_MAX_BYTES and value:
        value.pop(next(reversed(value)))
        encoded = _json(value)
    return encoded


def _status(record):
    if record.status in {'finished', 'completed'}:
        return 'completed'
    if record.status == 'cancelled' or record.error_type in {
        'CancelledError', 'CanceledError', 'ToolCancelled', 'GeneratorExit', 'KeyboardInterrupt',
    }:
        return 'cancelled'
    return 'failed'


def make_record_sink(agent):
    """闭包创建无 I/O；core 在绑定 home_paths 之前安装，调用时才解析真实 owner。"""
    agent_ref = (
        weakref.ref(agent)
        if type(agent).__weakrefoffset__
        else (lambda pinned=agent: pinned)
    )
    clock_offset = time.time() - time.monotonic()

    def record_sink(record):
        agent = agent_ref()
        if agent is None:
            return
        from ...settings.model_scope import deployment_model_config

        config = deployment_model_config(agent)
        if not bool(getattr(config, 'llm_call_records_enabled', False)):
            return
        paths = agent.home_paths
        owner_id = str(paths.owner_id)
        attrs = current_task_attributes(agent) or {}
        metadata = record.metadata
        terminal_at = next((v for v in (record.finished_at, record.failure_at, record.timeout_at)
                            if v is not None), record.last_activity_at)
        payload = {
            'record_id': 'llm-' + hashlib.sha256(record.call_id.encode()).hexdigest(),
            'call_id': record.call_id, 'owner_id': owner_id,
            'request_id': str(record.request_id)[:128], 'run_id': str(record.run_id)[:128],
            'task_id': str(attrs.get('task_id') or metadata.get('task_id') or '')[:128],
            'role': str(attrs.get('role') or metadata.get('role') or '')[:64],
            'thread_id': str(attrs.get('thread_id') or metadata.get('thread_id') or '')[:128],
            'model': str(record.model)[:128], 'backend': str(record.backend)[:64],
            'profile_id': str(metadata.get('profile_id') or '')[:128],
            'purpose': str(metadata.get('purpose') or '')[:64], 'status': _status(record),
            'input_tokens': max(0, record.accounted_input_tokens if record.status == 'finished' else record.input_tokens),
            'output_tokens': max(0, record.output_tokens), 'cached_tokens': max(0, record.cached_input_tokens),
            'latency_ms': max(0, round((record.total_latency_seconds or 0) * 1000)),
            # 超时终态不带供应商码；阶段来自封闭集合 TIMEOUT_STAGES，写成原因码，SQL 行不再是无因的 failed。
            'error_code': mask_value('error_code', record.error_code or (
                f'timeout_{record.timeout_stage}' if record.status == 'timed_out' else ''))[:64],
            'metadata_json': _metadata(metadata, usage_facts=record.usage_facts()),
            'started_at': max(0, clock_offset + record.started_at),
            'finished_at': max(0, clock_offset + terminal_at), 'created_at': time.time(),
        }
        # absent: 沿用未声明保留行数的宿主配置默认值。
        max_rows = max(0, int(getattr(config, 'llm_call_records_max_rows', 50000)))
        columns = ','.join(payload)
        statement = f'INSERT OR IGNORE INTO llm_call_records ({columns}) VALUES ({",".join("?" for _ in payload)})'
        values = tuple(payload.values())

        def insert_call(db) -> bool:
            inserted = db.execute(statement, values)
            # 忽略重复回执时 lastrowid 仍可能指向上次写入。
            if not inserted.rowcount:
                return False
            if inserted.lastrowid % (max_rows // 100 + 1) == 0:
                _prune(db, owner_id, max_rows)
            return True

        with _record_database(paths.owner_home_dir) as conn:
            from ...contracts.model_call_ledger import ModelCallLedger
            from ...runtime_db.schema import RuntimeWriteFence

            # 运行库的写锁从第一条 INSERT 才开始。同一首终态的明细先在锁外校验、脱敏、压缩。
            append_round = None
            if isinstance(conn, RuntimeWriteFence) and not conn.in_transaction:
                # absent: 独立记账的宿主没有绑定模型账本。
                ledger = getattr(agent, "_model_call_ledger", None)
                if isinstance(ledger, ModelCallLedger) and ledger.record(record.call_id) is record:
                    from ...observability.task_call_inspector import record_model_call_telemetry

                    append_round = record_model_call_telemetry(
                        ledger, record, join_owner=(Path(paths.owner_home_dir).absolute(), owner_id),
                        insert_call=insert_call)
            insert_call(conn)
            if append_round is not None:
                _queue_round(conn, paths.owner_home_dir, record.call_id, append_round)

    return record_sink


def _queue_round(conn, owner_home, call_id, append):
    from ...runtime_db.schema import joined_runtime_transaction

    path = runtime_db_path(Path(owner_home)).absolute()
    try:
        with joined_runtime_transaction(conn, path) as part:
            append(part)
            part.commit()
    except sqlite3.Error as exc:  # keep: 整笔还在时只撤可选明细，保留原调用记录。
        if not conn.in_transaction:
            raise
        logging.getLogger(__name__).warning(
            "TASK_ROUND_NOT_QUEUED call=%s 已撤回明细，请检查运行库 %s：%s", call_id, path, exc)


def _prune(conn, owner_id, max_rows):
    """先按索引定位保留边界，每笔 DELETE 严格封顶，不读全表回写。"""
    if max_rows == 0:
        return
    boundary = conn.execute(
        'SELECT created_at, record_id FROM llm_call_records WHERE owner_id=? '
        'ORDER BY created_at DESC, record_id DESC LIMIT 1 OFFSET ?', (owner_id, max_rows),
    ).fetchone()
    if boundary is None:
        return
    while True:
        deleted = conn.execute(
            'DELETE FROM llm_call_records NOT INDEXED WHERE owner_id=? AND rowid IN ('
            'SELECT rowid FROM llm_call_records WHERE owner_id=? AND (created_at, record_id)<=(?,?) '
            'ORDER BY created_at, record_id LIMIT ?)',
            (owner_id, owner_id, boundary['created_at'], boundary['record_id'], LLM_RECORDS_PRUNE_BATCH_ROWS),
        ).rowcount
        if deleted < LLM_RECORDS_PRUNE_BATCH_ROWS:
            return
