# LLM: 孤儿复活账（每个子代理工作区一份 JSON）：逐 run 记复活次数、下次可复活时刻、隔离与“模型档案不可用”阻断。
#   阻断与隔离都绑定写入时的模型目录代次与该 run 线程的模型绑定：目录一变（重新启用模型、调整服务商）或显式改绑
#   （线程模型档案/选择修订号变化）即自动解除，不靠时间猜测，也绝不静默换模型。账只做复活准入的建议事实，读坏/缺失时按空账处理（只会多复活一次，不会吞掉 run）。
#   60-TUI 实测：6 个绑定已停用档案的 run 被反复拉起 32–63 次，7 分钟 255 次派工、122 次 profile_disabled。
# 模块用途: 给孤儿复活加预算、指数退避、隔离和持久 blocked 状态，阻止对同一批坏 run 的复活风暴。
from __future__ import annotations

import json
import logging
import random
import time
from pathlib import Path

from ....common.json_io import locked_json_path, write_json_file_atomic_unlocked

# 同一模型目录代次下单个 run 最多自动复活的次数，用尽即隔离，等目录变化或人工处理。
ORPHAN_REVIVE_BUDGET_COUNT = 8
# 复活退避的首个等待秒数，此后每次翻倍。
ORPHAN_REVIVE_BACKOFF_INITIAL_SECONDS = 60.0
# 复活退避的封顶秒数。
ORPHAN_REVIVE_BACKOFF_MAX_SECONDS = 3600.0
# 复活账最多保留的 run 条目数，超过按最久未更新淘汰。
ORPHAN_REVIVE_LEDGER_MAX_ENTRIES = 4096
_LEDGER_NAME = ".orphan-revive-ledger.json"
_LOGGER = logging.getLogger(__name__)


# 函数用途: 返回某个子代理工作区的复活账路径。
def revive_ledger_path(workspace) -> Path:
    return Path(workspace) / _LEDGER_NAME


# LLM: 写者用原子替换，读不取锁；缺失、损坏或形状不对都按空账，不抛给复活主流程。
# 函数用途: 读出复活账条目字典。
def _load(path: Path) -> dict:
    try:
        data = json.loads(path.read_bytes())
    except (OSError, ValueError):
        return {}
    return {key: value for key, value in data.items() if isinstance(value, dict)} if isinstance(data, dict) else {}


# 函数用途: 按最近更新保留上限条目后原子写回（调用方已持锁）。
def _save(path: Path, entries: dict) -> None:
    if len(entries) > ORPHAN_REVIVE_LEDGER_MAX_ENTRIES:
        newest = sorted(entries.items(), key=lambda item: float(item[1].get("updated_at") or 0), reverse=True)
        entries = dict(newest[:ORPHAN_REVIVE_LEDGER_MAX_ENTRIES])
    write_json_file_atomic_unlocked(path, entries)


# 函数用途: 取同一目录代次下的既有条目；代次变化视为全新预算。
def _current(entries: dict, run_id: str, generation: str) -> dict:
    entry = entries.get(run_id)
    return dict(entry) if isinstance(entry, dict) and entry.get("generation") == generation else {}


# 函数用途: 合成单个 run 的阻断代次：模型目录代次加该 run 线程的模型绑定；绑定未知时只用目录代次。
def _run_generation(generation: str, bindings: dict[str, str] | None, run_id: str) -> str:
    binding = (bindings or {}).get(run_id)
    return f"{generation}|{binding}" if binding else generation


# LLM: 绑定只取 run 线程的模型档案与选择修订号；用户显式改绑会推进修订号，从而换出新的阻断代次。
#   无线程、无存储或读失败时不给绑定，退回仅按模型目录代次判定（不比改前更严）。
# 函数用途: 返回一组 run 任务当前的模型绑定指纹，键为 run id。
def run_model_bindings(manager, tasks) -> dict[str, str]:
    threads = getattr(getattr(manager, "conversation_store", None), "threads", None)
    bindings: dict[str, str] = {}
    if threads is None:
        return bindings
    for task in tasks:
        thread_id = str(getattr(task, "agent_thread_id", "") or "")
        try:
            thread = threads.load(thread_id) if thread_id else None
        except Exception:
            thread = None
        if thread is not None:
            bindings[str(task.id)] = f"{thread.model_profile_id}:{thread.model_selection_revision}"
    return bindings


# LLM: 只读判定，不写账；同代次的 blocked/quarantined 一律跳过，退避未到期也跳过，其余放行。
# 函数用途: 把候选孤儿分成可复活与跳过（附原因）两组。
def gate_revivals(workspace, run_ids, *, generation: str, now: float | None = None,
                  bindings: dict[str, str] | None = None) -> tuple[list[str], dict[str, str]]:
    current_time = time.time() if now is None else now
    entries = _load(revive_ledger_path(workspace))
    allowed, skipped = [], {}
    for run_id in run_ids:
        entry = _current(entries, run_id, _run_generation(generation, bindings, run_id))
        if entry.get("blocked"):
            skipped[run_id] = "blocked"
        elif entry.get("quarantined"):
            skipped[run_id] = "quarantined"
        elif float(entry.get("next_at") or 0) > current_time:
            skipped[run_id] = "backoff"
        else:
            allowed.append(run_id)
    return allowed, skipped


# LLM: 只给真派出去的 run 记账；次数达到预算即隔离并打一条结构化告警，退避带 ±20% 抖动避免同拍齐发。
#   reason 仅记最后一次复活的机器码（例如 provider_supply_failure），不参与准入判定。
# 函数用途: 记录一次复活尝试并推进该 run 的退避与预算。
def record_revivals(workspace, run_ids, *, generation: str, now: float | None = None,
                    bindings: dict[str, str] | None = None, reason: str = "") -> list[str]:
    run_ids = [str(run_id) for run_id in run_ids if str(run_id or "").strip()]
    if not run_ids:
        return []
    current_time = time.time() if now is None else now
    path = revive_ledger_path(workspace)
    quarantined = []
    with locked_json_path(path):
        entries = _load(path)
        for run_id in run_ids:
            run_generation = _run_generation(generation, bindings, run_id)
            entry = _current(entries, run_id, run_generation)
            attempts = int(entry.get("attempts") or 0) + 1
            delay = min(ORPHAN_REVIVE_BACKOFF_MAX_SECONDS, ORPHAN_REVIVE_BACKOFF_INITIAL_SECONDS * 2 ** (attempts - 1))
            entry.update(generation=run_generation, attempts=attempts, updated_at=current_time,
                         next_at=current_time + delay * random.uniform(0.8, 1.2))
            if reason:
                entry["last_reason"] = str(reason)[:64]
            if attempts >= ORPHAN_REVIVE_BUDGET_COUNT and not entry.get("quarantined"):
                entry["quarantined"] = True
                quarantined.append(run_id)
            entries[run_id] = entry
        _save(path, entries)
    for run_id in quarantined:
        _LOGGER.warning("ORPHAN_REVIVE_QUARANTINED run_id=%s attempts=%s", run_id, ORPHAN_REVIVE_BUDGET_COUNT)
    return quarantined


# LLM: 派工子进程确认模型档案不可用（停用/缺失/缺凭据）时调用；阻断只随目录代次变化解除，原因只存机器码。
# 函数用途: 持久记录一组 run 因模型档案不可用而阻断。
def record_blocked(workspace, run_ids, *, reason: str, generation: str, now: float | None = None,
                   bindings: dict[str, str] | None = None) -> None:
    run_ids = [str(run_id) for run_id in run_ids if str(run_id or "").strip()]
    if not run_ids:
        return
    current_time = time.time() if now is None else now
    path = revive_ledger_path(workspace)
    with locked_json_path(path):
        entries = _load(path)
        for run_id in run_ids:
            run_generation = _run_generation(generation, bindings, run_id)
            entry = _current(entries, run_id, run_generation)
            entry.update(generation=run_generation, updated_at=current_time,
                         blocked={"reason": str(reason or "catalog_invalid")[:64], "at": current_time})
            entries[run_id] = entry
        _save(path, entries)
    _LOGGER.warning("ORPHAN_REVIVE_BLOCKED reason=%s runs=%s", reason, ",".join(run_ids[:8]))
