# LLM: 生产形状夹具只在 pytest 临时目录或显式隔离目录里用真实 writer（checkpoint/CAS/段打包/旧版散件导入）构造；
#   不读写 live home。真实克隆用例只消费外部预先按精确单文件路径 APFS 克隆的目录，并先复制到临时目录再改动。
# 模块用途: 约束 R3-2 compact_load：群聊/TUI 两种 owner 布局的冷载 < 3 s、连续 10 轮 < 1 s，三段计时与缓存
#   命中字段（IC-R3-TIMELINE-STEPS），以及追加/新代次/段打包/手工删除/回滚的确定性失效、有界 LRU 与 16 线程并发。
from __future__ import annotations

import json
import logging
import os
import random
import re
import shutil
import sqlite3
import subprocess
import threading
import time
from contextlib import contextmanager
from dataclasses import fields, is_dataclass
from pathlib import Path
from types import SimpleNamespace

import pytest

# 生产形状大夹具构造与冷热验证在 CI 虚拟盘上可能超过默认 60s 超时，显式放宽本模块单测上限。
pytestmark = pytest.mark.timeout(240)

from agent_py_agent.agent.agent_core.runtime.context_compactor import RuntimeCompactPolicy
from agent_py_agent.agent.common import cache_freshness
from agent_py_agent.agent.common.json_io import (
    append_private_jsonl_records_unlocked,
    locked_json_path,
)
from agent_py_agent.agent.conversation import ConversationStore, store_io
from agent_py_agent.agent.conversation import compact as compact_module
from agent_py_agent.agent.conversation import compact_checkpoint as checkpoints
from agent_py_agent.agent.conversation.compact_scope import THREAD_COMPACT_SCOPE
from agent_py_agent.agent.conversation.message_replay import message_rows_iterator
from agent_py_agent.agent.conversation.models import ConversationCompactCommit, MessageLogEntry
from agent_py_agent.agent.gateway_parts import request_context
from agent_py_agent.agent.io.sqlite_scope import sqlite_connection_scope

pytestmark = pytest.mark.slow

# 群聊规模夹具：真实提交的 Compact 代次数（热账本按 2 MiB 上限轮转后约保留 31 行）。
GROUP_GENERATIONS_COUNT = 40
# 每代新追加并被下一次 Compact 覆盖的消息行数（user/assistant 交替）。
GROUP_ROWS_PER_GENERATION_COUNT = 180
# 每代摘要正文字符数：热账本约 2.08 MB / 31 行，与生产群聊会话（2.09 MB、28 段）同量级。
GROUP_SUMMARY_CHARS_COUNT = 30_000
# 最后一代之后仍未压缩的热尾行数。
GROUP_TAIL_ROWS_COUNT = 24
# 夹具中每条 assistant 工具结果正文的字符数（含 canonical native 往返）。
_TOOL_RESULT_CHARS_COUNT = 1_400
# 冷加载（进程缓存为空）compact_load 硬上限（秒）。
_COLD_LOAD_LIMIT_SECONDS = 3.0
# 连续热回合（未变或增量追加）每轮 compact_load 硬上限（秒）。
_WARM_TURN_LIMIT_SECONDS = 1.0
# 每种热回合连续执行的轮数。
_WARM_TURNS_COUNT = 10
# 增量回合每条新增行做覆盖判定时至多读取的证据索引节点数（新 ID 路由可能经过冷回填未访问的节点；HAMT 实际深度 ≤ 4）。
_DELTA_NODE_READS_PER_ROW_MAX_COUNT = 8
# 增量回合每条新增行的覆盖判定至多打开的 SQLite 连接数（段索引 + 一个段卷）。
_DELTA_OPENS_PER_ROW_MAX_COUNT = 2
# 并发回合线程数（CPython 3.14t 下真并行）。
_CONCURRENT_THREADS_COUNT = 16
# 生产群聊段索引规模下限（items/heads/pending 行数）。
_PRODUCTION_INDEX_ROWS = {"items": 7023, "heads": 7023, "pending": 6312}
# 放大夹具的代次倍数环境变量（2–10 倍生产规模，默认不跑）。
_AMPLIFY_ENV = "MY_AGENT_R3_COMPACT_AMPLIFY"
# 真实克隆目录列表环境变量（os.pathsep 分隔；每个目录由精确单文件 APFS 克隆得到，含 clone_report.json）。
_REAL_CLONE_ENV = "MY_AGENT_R3_COMPACT_REAL_CLONE"
# IC-R3-TIMELINE-STEPS 合同键（与 context_prep_steps_ms 写入顺序相同）。
_CONTEXT_PREP_STEP_KEYS = (
    "repair", "compact_load", "compact_read_file", "compact_parse", "compact_index_query", "history_source",
    "artifacts", "goal", "named_work", "workspace_task", "recent_task_workspaces", "subagent_completions",
)
_COMPACT_PARTS = ("compact_read_file", "compact_parse", "compact_index_query")
_GROUP_CHAT_ID = "oc_5e1c0de0r3c0mpac7s9eed000000001"

_LAYOUTS = ("feishu_group", "tui_main")


# 函数用途: 返回两种生产 owner 布局下的 owner home 与工作区会话目录（群聊 owner 与本机 local/main）。
def _layout_paths(home: Path, layout: str):
    if layout == "feishu_group":
        owner_id = f"providers/feishu/groups/{_GROUP_CHAT_ID}"
        owner_home = home / "owners" / owner_id
        workspace = f"{_GROUP_CHAT_ID}-67e400e54340"
    else:
        owner_id = "local/main"
        owner_home = home / "owners" / "local" / "main"
        workspace = "main-a4e68bb5ead1"
    conversations = owner_home / "workspace" / "runtime" / "workspaces" / workspace / "conversations"
    return owner_id, owner_home, conversations


# 函数用途: 按布局重建最小 agent/store 句柄；夹具复制到新目录后用它重新绑定绝对路径。
def open_case(home: Path, layout: str, thread_id: str = ""):
    owner_id, owner_home, conversations = _layout_paths(home, layout)
    store = ConversationStore(conversations)
    agent = SimpleNamespace(
        conversation_store=store,
        home_paths=SimpleNamespace(owner_compact_dir=owner_home / "compact", owner_id=owner_id,
                                   owner_home_dir=owner_home),
        backend=SimpleNamespace(name="fixture", model_name="fixture-model", max_tokens=128),
        prompts=SimpleNamespace(build=lambda prompt, *_a, **_k: prompt),
        config=SimpleNamespace(model_context_window_tokens=200_000, memory_compact_remote_enabled=False),
    )
    policy = RuntimeCompactPolicy(
        context_window_tokens=200_000, trigger_percent=90, trigger_tokens=180_000,
        recovery_target_percent=60, recovery_target_tokens=120_000,
        allow_persistent_apply=True, recent_tail_max_turns=4, recent_tail_tokens=2_000,
        failure_threshold=3, failure_cooldown_seconds=300.0,
    )
    return SimpleNamespace(home=home, layout=layout, owner_id=owner_id, owner_home=owner_home, store=store,
                           agent=agent, policy=policy, thread_id=thread_id, compact_root=owner_home / "compact")


# 函数用途: 生成确定性的长摘要正文（模拟生产交接摘要），长度固定。
def _summary_text(generation: int, chars: int) -> str:
    seed = (f"## 第 {generation} 代交接\n- 目标: 群聊需求跟进与代码修复\n- 已完成: 定位 compact 慢加载并记录证据\n"
            f"- 路径: /workspace/project-{generation % 7}/src/module_{generation}.py\n")
    return (seed * (chars // len(seed) + 1))[:chars]


# 函数用途: 生成一条带真实元数据形状的 user 或 assistant 记录（请求号、工具往返、操作核验）。
def _row(thread_id: str, label: str, index: int, rng: random.Random) -> MessageLogEntry:
    request_id = f"req-{label}-{index // 2}"
    created = 1_790_000_000.0 + index
    if index % 2 == 0:
        return MessageLogEntry(
            message_id=f"msg-{label}-{index:06d}-{rng.getrandbits(40):010x}", thread_id=thread_id, role="user",
            content=f"[{label}] 用户消息 {index}: " + "请继续处理群聊里的问题并给出结论。" * 12,
            channel="feishu", created_at=created,
            metadata={"gateway_request_id": request_id, "conversation_request_id": request_id},
        )
    call_id = f"toolu_{label}_{index:06d}"
    metadata = {"gateway_request_id": request_id, "conversation_request_id": request_id,
                "turn_end_reason": "completed", "assistant_part_id": "final"}
    if index % 3 == 1:
        metadata["canonical_native_messages"] = {
            "schema": "conversation_native_messages.v1",
            "messages": [
                {"role": "assistant", "content": [{"type": "tool_use", "id": call_id, "name": "read_file",
                                                   "input": {"path": f"/workspace/project-{index % 5}/f{index}.py"}}]},
                {"role": "user", "content": [{"type": "tool_result", "tool_use_id": call_id, "is_error": False,
                                              "content": "x" * _TOOL_RESULT_CHARS_COUNT}]},
            ],
        }
    if index % 4 == 1:
        metadata["operation_verification"] = {
            "schema": "operation_verification.public.v1", "status": "succeeded", "operation_count": 1,
            "omitted_operation_count": 0, "counts": {"succeeded": 1}, "groups": [],
        }
    return MessageLogEntry(
        message_id=f"msg-{label}-{index:06d}-{rng.getrandbits(40):010x}", thread_id=thread_id, role="assistant",
        content=f"[{label}] 助手回复 {index}: " + "已核对相关文件与日志，下一步按计划执行。" * 18,
        channel="feishu", created_at=created, metadata=metadata,
    )


# 函数用途: 以 canonical writer 同一序列化器批量追加历史行（与逐条 append 字节一致），返回写入的记录。
def _append_rows(case, rows):
    path = case.store.storage.message_path(case.thread_id)
    with locked_json_path(path):
        append_private_jsonl_records_unlocked(path, [row.to_dict() for row in rows], sort_keys=True)
    return rows


# 函数用途: 走真实 checkpoint writer 与线程 CAS 提交一代 thread 范围 Compact（与 test_b1 相同的生产提交阶段）。
def _commit_generation(case, rows, summary_chars: int):
    with sqlite_connection_scope(enabled=True):
        thread = case.store.threads.require(case.thread_id)
        generation = thread.compact_generation + 1
        summary = _summary_text(generation, summary_chars)
        checkpoint_id = checkpoints.write_compact_checkpoint(
            case.agent,
            checkpoints.CompactCheckpointRequest(
                thread=thread, summary=summary, operation_evidence={"summary": f"g{generation}"},
                compact_rows=tuple(rows), retained_tail=(), source_end_byte_offset=100 * generation,
                projected_tokens_before=180_000, projected_tokens_after=60_000, policy=case.policy,
                forced=False, scope=THREAD_COMPACT_SCOPE,
            ),
        )
        return case.store.threads.update_compact_state(
            case.thread_id,
            commit=ConversationCompactCommit(
                summary=summary, operation_evidence={"summary": f"g{generation}"}, checkpoint_id=checkpoint_id,
                compacted_through_message_id=rows[-1].message_id, compacted_through_byte_offset=100 * generation,
                source_messages=thread.compact_source_messages + len(rows),
                source_tool_pairs=thread.compact_source_tool_pairs, publish_thread_view=True,
            ),
            expected_generation=thread.compact_generation, now=1_790_000_000.0 + generation,
            compact_root=case.compact_root,
        )


# LLM: 旧版（1203 前）写者把 HAMT 节点与冷载荷写成散件；生产群聊的 pending 行正是这些散件被打包后等待删除的状态。
#   这里只在夹具构造期间把节点/载荷写回散件布局，随后由真实 compact_legacy_compact_evidence_slice 导入段库。
# 函数用途: 在上下文内让证据写入走旧散件布局，退出后恢复当前写者。
@contextmanager
def _legacy_loose_evidence_writer():
    from agent_py_agent.agent.common import nofollow_fs

    original = (store_io.CompactEvidenceIndex._save, store_io.CompactEvidenceIndex._load,
                store_io.CompactEvidenceIndex.stage, checkpoints.write_evidence)

    def loose_write(root, parts, raw, *, period="day", max_bytes=0, now=None, stamp=None):
        Path(root).mkdir(parents=True, exist_ok=True, mode=0o700)
        if nofollow_fs.read_bytes_beneath(Path(root), parts, max_bytes=len(raw)) is None:
            nofollow_fs.write_bytes_atomic_beneath(Path(root), parts, raw)
        return store_io.sha256_hex(raw)

    store_io.CompactEvidenceIndex._save = store_io.ImmutableJsonIndex._save
    store_io.CompactEvidenceIndex._load = store_io.ImmutableJsonIndex._load
    store_io.CompactEvidenceIndex.stage = lambda self, parts, raw: loose_write(self.root, parts, raw)
    checkpoints.write_evidence = loose_write
    try:
        yield
    finally:
        (store_io.CompactEvidenceIndex._save, store_io.CompactEvidenceIndex._load,
         store_io.CompactEvidenceIndex.stage, checkpoints.write_evidence) = original


# 函数用途: 反复运行真实旧证据导入切片，直到扫描完成，得到 items/heads/pending 生产形状；allow_unlink 且冷静期为 0
#   时即段打包收尾（核验段内副本后删除散件并清 pending）。
def _import_legacy_evidence(compact_root: Path, *, allow_unlink: bool = False,
                            unlink_grace_seconds: float = 7 * 86400) -> dict:
    total = {"packed": 0, "rounds": 0, "unlinked": 0}
    for _ in range(10_000):
        result = store_io.compact_legacy_compact_evidence_slice(
            compact_root, max_entries=4096, max_ms=60_000, allow_unlink=allow_unlink, now=time.time(),
            unlink_grace_seconds=unlink_grace_seconds)
        total["packed"] += result["packed"]
        total["unlinked"] += result["unlinked"]
        total["rounds"] += 1
        if result["complete"]:
            break
    return total


# 函数用途: 统计段索引 items/heads/pending 行数与热账本字节数，供规模断言和报告。
def fixture_shape(case) -> dict:
    index = case.compact_root / "segments" / "index.sqlite3"
    with sqlite3.connect(f"file:{index}?mode=ro", uri=True) as db:
        counts = {name: db.execute(f"SELECT count(*) FROM {name}").fetchone()[0] for name in ("items", "heads", "pending")}
    ledger = case.compact_root / "conversations" / f"{case.thread_id}.jsonl"
    transcript = case.store.storage.message_path(case.thread_id)
    with ledger.open("rb") as handle:
        ledger_rows = sum(1 for line in handle if line.strip())
    archive = case.compact_root / "archive" / case.thread_id
    return {**counts, "ledger_bytes": ledger.stat().st_size, "ledger_rows": ledger_rows,
            "archive_files": len(os.listdir(archive)) if archive.is_dir() else 0,
            "transcript_bytes": transcript.stat().st_size,
            "generation": case.store.threads.require(case.thread_id).compact_generation,
            "index_bytes": index.stat().st_size}


# LLM: 生产形状：长寿命线程冷转被阻塞（与 test_b1 相同，固定游标不对应热文件），已覆盖行留在热转录；摘要 ~30 KB；
#   证据由旧散件写者写出后经真实切片导入段库（pending=散件待删）。layout 决定 Feishu 群聊或 TUI local/main 路径。
# 函数用途: 在 home 下构造一份群聊规模 compact 历史并返回 case 句柄。
def build_compact_fixture(home: Path, layout: str, *, generations: int = GROUP_GENERATIONS_COUNT,
                          rows_per_generation: int = GROUP_ROWS_PER_GENERATION_COUNT,
                          summary_chars: int = GROUP_SUMMARY_CHARS_COUNT, tail_rows: int = GROUP_TAIL_ROWS_COUNT,
                          legacy_pending: bool = True, seed: int = 7):
    case = open_case(home, layout)
    rng = random.Random(seed)
    feishu = layout == "feishu_group"
    thread = case.store.threads.get_or_create({
        "canonical_user_id": "oc-group-user" if feishu else "local-agent",
        "owner_id": case.owner_id, "owner_home": str(case.owner_home),
        "channel": "feishu" if feishu else "chat",
        "channel_conversation_id": _GROUP_CHAT_ID if feishu else "",
        "channel_user_id": "ou_fixture_member" if feishu else "local-cli",
        "title": "r3 compact fixture", "cwd": str(case.owner_home), "now": 1_790_000_000.0,
    })
    case.thread_id = thread.thread_id
    started = time.monotonic()
    writer = _legacy_loose_evidence_writer() if legacy_pending else contextmanager(lambda: (yield))()
    with writer:
        for generation in range(generations):
            label = f"g{generation:03d}"
            rows = _append_rows(case, [_row(case.thread_id, label, index, rng) for index in range(rows_per_generation)])
            _commit_generation(case, rows, summary_chars)
    built = time.monotonic() - started
    imported = _import_legacy_evidence(case.compact_root) if legacy_pending else {}
    _append_rows(case, [_row(case.thread_id, "tail", index, rng) for index in range(tail_rows)])
    case.build = {"build_seconds": round(built, 1), "import": imported,
                  "import_seconds": round(time.monotonic() - started - built, 1)}
    return case


# 函数用途: 复制一份已构造夹具到新 home（APFS 克隆优先），返回重新绑定路径后的 case。
def clone_fixture(case, destination: Path):
    if destination.exists():
        shutil.rmtree(destination)
    try:
        subprocess.run(["cp", "-cR", str(case.home), str(destination)], check=True, capture_output=True)
    except (OSError, subprocess.CalledProcessError):
        shutil.copytree(case.home, destination, symlinks=True)
    return open_case(destination, case.layout, case.thread_id)


# LLM: 新克隆/新写入的 inode ctime 处于 2 s 粗时间窗内，按 racily-clean 规则只返回不入缓存；生产里历史文件早已稳定。
# 函数用途: 等待刚写入的文件离开 cache_freshness 可信窗口。
def _settle() -> None:
    time.sleep(cache_freshness.CACHE_TRUST_AGE_SECONDS + 0.25)


# 函数用途: 为一个用例克隆一份独立可写的夹具，清空进程缓存并等待文件稳定。
def _work_clone(built, tmp_path: Path, name: str = "work"):
    case = clone_fixture(built, tmp_path / name)
    compact_module.clear_compact_load_cache()
    _settle()
    return case


# 函数用途: 按生产 Gateway 入口（defer_compact）执行一次 compact_load，返回耗时、结果与三段计时。
def _gateway_load(case, request_id: str, *, force: bool = False):
    request = {"conversation": {"thread_id": case.thread_id, "channel": "chat"}, "prompt": "probe"}
    inputs = request_context.GatewayConversationLoadRequest(case.agent, request, request_id, "probe",
                                                            defer_compact=True)
    thread = case.store.threads.require(case.thread_id)
    timing: dict = {}
    started = time.perf_counter()
    result = request_context._load_gateway_compact_context(inputs, case.store, thread, force=force, timing=timing)
    return SimpleNamespace(seconds=time.perf_counter() - started, result=result, timing=timing)


# LLM: 基线对照：去掉 gateway_plan 即回到原完整选择（与 a4490ed45 相同的 select/trim/fold/evidence 路径）；
#   base_reader 再把摘要视图的证据索引换回原逐节点 CompactEvidenceIndex，即完整的基线读取器。
# 函数用途: 以不经增量缓存的原加载路径执行同一请求。
def _uncached_load(case, request_id: str, *, force: bool = False, base_reader: bool = False):
    original = request_context.load_conversation_compact_source

    def without_plan(*args, gateway_plan=None, **kwargs):
        assert gateway_plan is not None
        return original(*args, **kwargs)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(request_context, "load_conversation_compact_source", without_plan)
        if base_reader:
            patch.setattr(checkpoints, "CachedCompactEvidenceIndex", store_io.CompactEvidenceIndex)
        return _gateway_load(case, request_id, force=force)


# LLM: 逐字段比较整个 compact_load 返回值：线程、快照全部字段（路径/尾界/身份/地址/折叠集）、逐行物化记录、预算、
#   证据账本、策略与摘要视图；跨克隆比较时去掉路径与 inode 这类必然不同的物理身份。
# 函数用途: 生成 compact_load 结果的可比较签名。
def _signature(result, *, portable: bool = False):
    thread, messages, budget, evidence, source, context = result
    with message_rows_iterator(messages) as rows:
        materialized = [row.to_dict() for row in rows]
    snapshot = ({item.name: getattr(messages, item.name) for item in fields(messages) if item.name != "interrupt_check"}
                if is_dataclass(messages) else None)
    thread_view = thread.to_dict()
    if portable:
        snapshot = {key: value for key, value in (snapshot or {}).items()
                    if key not in ("path", "identity", "layout_digest")}
        thread_view = {key: thread_view.get(key) for key in (
            "thread_id", "compact_generation", "compact_checkpoint_id", "compacted_through_message_id",
            "compacted_through_byte_offset", "summary")}
    return {
        "thread": thread_view, "type": type(messages).__name__, "snapshot": snapshot, "rows": materialized,
        "budget": budget, "evidence": evidence, "source_evidence": source.recent_operation_evidence,
        "policy": source.policy, "scope": context.scope, "view": context.view, "context_thread": context.thread_id,
    }


# 函数用途: 执行一次加载并把结果或异常（类型与消息）归一成可比较结局。
def _outcome(load, case, request_id: str, **options):
    try:
        loaded = load(case, request_id, **options)
    except Exception as exc:  # noqa: BLE001 - 结局比较需要同时覆盖成功与原路径的失败形态
        return ("error", type(exc).__name__, str(exc)), None
    return ("ok", _signature(loaded.result, portable=True)), loaded


# 函数用途: 按生产写入口追加一轮 user（及可选 assistant 带核验/工具往返）消息。
def _append_turn(case, label: str, *, assistant: bool = False):
    request_id = f"req-{label}"
    metadata = {"gateway_request_id": request_id, "conversation_request_id": request_id}
    case.store.messages.append({"thread_id": case.thread_id, "role": "user", "content": f"turn {label}",
                                "metadata": dict(metadata)})
    if assistant:
        call_id = f"toolu_{label}"
        case.store.messages.append({
            "thread_id": case.thread_id, "role": "assistant", "content": f"done {label}",
            "metadata": {
                **metadata, "turn_end_reason": "completed",
                "operation_verification": {
                    "schema": "operation_verification.public.v1", "status": "succeeded", "operation_count": 2,
                    "omitted_operation_count": 0, "counts": {"succeeded": 2}, "groups": [],
                },
                "canonical_native_messages": {"schema": "conversation_native_messages.v1", "messages": [
                    {"role": "assistant", "content": [{"type": "tool_use", "id": call_id, "name": "read_file",
                                                       "input": {"path": f"/workspace/{label}/main.py"}}]},
                    {"role": "user", "content": [{"type": "tool_result", "tool_use_id": call_id, "is_error": False,
                                                  "content": "ok"}]},
                ]},
            },
        })
    return request_id


# 函数用途: 断言三段计时字段完整、互斥且不超过总耗时。
def _assert_parts(loaded) -> None:
    timing = loaded.timing
    assert set(_COMPACT_PARTS) <= set(timing)
    assert all(isinstance(timing[name], float) and timing[name] >= 0.0 for name in _COMPACT_PARTS)
    assert sum(timing[name] for name in _COMPACT_PARTS) <= loaded.seconds * 1000 + 1.0
    assert timing["compact_cache_hit"] is (timing["compact_cache_mode"] in ("hit", "delta"))


@pytest.fixture(scope="module", params=_LAYOUTS)
def built(request, tmp_path_factory):
    case = build_compact_fixture(tmp_path_factory.mktemp(f"r3-compact-{request.param}") / "source", request.param)
    case.shape = fixture_shape(case)
    return case


def test_fixture_matches_production_group_shape(built):
    shape = built.shape
    assert all(shape[name] >= minimum for name, minimum in _PRODUCTION_INDEX_ROWS.items()), shape
    assert 1_900_000 <= shape["ledger_bytes"] <= 2_400_000 and shape["ledger_rows"] >= 28, shape
    assert shape["generation"] == GROUP_GENERATIONS_COUNT
    expected = ("providers", "feishu", "groups", _GROUP_CHAT_ID) if built.layout == "feishu_group" else ("local", "main")
    assert built.compact_root.relative_to(built.home / "owners").parts == (*expected, "compact")


def test_cold_then_ten_unchanged_and_ten_append_turns_meet_targets(built, tmp_path):
    case = _work_clone(built, tmp_path)
    cold = _gateway_load(case, "req-cold")
    assert cold.seconds < _COLD_LOAD_LIMIT_SECONDS, cold.timing
    assert cold.timing["compact_cache_mode"] == "fill" and cold.timing["compact_cache_hit"] is False
    assert cold.timing["compact_index_query"] > 0.0
    _assert_parts(cold)
    assert _signature(cold.result) == _signature(_uncached_load(case, "req-cold", base_reader=True).result)
    unchanged = [_gateway_load(case, f"req-u{turn}") for turn in range(_WARM_TURNS_COUNT)]
    appended = []
    for turn in range(_WARM_TURNS_COUNT):
        request_id = _append_turn(case, f"a{turn}", assistant=turn % 2 == 1)
        appended.append(_gateway_load(case, request_id))
    print("R3_COMPACT_TURNS", case.layout, f"cold={cold.seconds:.3f}s",
          f"unchanged_max={max(item.seconds for item in unchanged):.4f}s",
          f"append_max={max(item.seconds for item in appended):.4f}s", cold.timing)
    assert max(item.seconds for item in unchanged + appended) < _WARM_TURN_LIMIT_SECONDS, [
        (item.seconds, item.timing) for item in unchanged + appended]
    assert {item.timing["compact_cache_mode"] for item in unchanged} == {"hit"}
    assert {item.timing["compact_cache_mode"] for item in appended} == {"delta"}
    for item in unchanged + appended:
        _assert_parts(item)
        assert item.timing["compact_cache_hit"] is True
    # 完全命中不查证据索引；增量只对新增行做逐 ID 覆盖判定（节点记忆命中）。
    assert {item.timing["compact_index_query"] for item in unchanged} == {0.0}
    last = appended[-1]
    assert _signature(last.result) == _signature(_uncached_load(case, "req-a9", base_reader=True).result)
    # 本请求自己的 user/assistant 行按 gateway_request_id 剔除，其余新增行全部可见。
    assert len(last.result[1]) == len(cold.result[1]) + (_WARM_TURNS_COUNT - 1) + (_WARM_TURNS_COUNT // 2 - 1)
    # force=True 与原路径同一选择：保留同请求已完成行，只切掉尾部本请求未提交的 user。
    forced = _gateway_load(case, "req-a9", force=True)
    assert forced.timing["compact_cache_mode"] == "hit"
    assert _signature(forced.result) == _signature(_uncached_load(case, "req-a9", force=True, base_reader=True).result)


# LLM: 物理工作量守卫（基线每个 HAMT 节点各开索引库与段卷两条连接、每轮重读全部候选分支）：冷回填每个节点至多读
#   一次、连接数为与节点数无关的常数；完全命中不打开任何 SQLite、不读任何段记录；增量回合只为新增行做逐 ID 覆盖判定，
#   读数按新增行数有常数上界（新 ID 的路由可能经过冷回填未访问的节点）。计数包住真实实现：段记录 = 按层批量读回的
#   记录行 + 逐条 _raw 读取（分片/异常记录的原读取器）。
def test_cold_fill_reads_each_node_once_and_warm_turns_open_no_sqlite(built, tmp_path, monkeypatch):
    case = _work_clone(built, tmp_path)
    counts = {"opens": 0, "records": 0, "fallback": 0}
    real_database, real_raw, real_batch = checkpoints._database, checkpoints._raw, checkpoints._packed_records
    real_load = store_io.CompactEvidenceIndex._load

    @contextmanager
    def counted_database(*args, **kwargs):
        counts["opens"] += 1
        with real_database(*args, **kwargs) as db:
            yield db

    def counted_raw(*args, **kwargs):
        counts["records"] += 1
        return real_raw(*args, **kwargs)

    def counted_batch(segment, paths):
        found = real_batch(segment, paths)
        counts["records"] += len(found or {})
        return found

    def counted_load(self, *args, **kwargs):
        counts["fallback"] += 1
        return real_load(self, *args, **kwargs)

    monkeypatch.setattr(checkpoints, "_database", counted_database)
    monkeypatch.setattr(checkpoints, "_raw", counted_raw)
    monkeypatch.setattr(checkpoints, "_packed_records", counted_batch)
    monkeypatch.setattr(store_io.CompactEvidenceIndex, "_load", counted_load)
    cold = _gateway_load(case, "req-work")
    stats = compact_module.compact_load_cache_stats()
    print("R3_COMPACT_COLD_WORK", case.layout, dict(counts), stats, cold.timing)
    assert cold.timing["compact_cache_mode"] == "fill" and counts["fallback"] == 0, counts
    assert counts["records"] == stats["nodes"] > 1000, (counts, stats)
    assert counts["opens"] <= 64, counts
    for turn in range(3):
        counts.update(opens=0, records=0, fallback=0)
        hit = _gateway_load(case, "req-work")
        assert hit.timing["compact_cache_mode"] == "hit"
        assert counts == {"opens": 0, "records": 0, "fallback": 0}, counts
        request_id = _append_turn(case, f"work{turn}", assistant=True)
        delta = _gateway_load(case, request_id)
        assert delta.timing["compact_cache_mode"] == "delta"
        new_rows = 2  # 本轮新增 user + assistant 两行
        assert counts["fallback"] == 0, counts
        assert counts["records"] <= new_rows * _DELTA_NODE_READS_PER_ROW_MAX_COUNT, counts
        assert counts["opens"] <= new_rows * _DELTA_OPENS_PER_ROW_MAX_COUNT, counts


def test_gateway_context_exposes_three_part_timing_and_slow_log(built, tmp_path, monkeypatch, caplog):
    from agent_py_agent.agent.core import SimpleAgent
    from agent_py_agent.agent.settings import AgentConfig

    case = _work_clone(built, tmp_path)
    owner = ({"my_agent_owner_provider": "feishu", "my_agent_owner_kind": "group", "my_agent_owner_id": _GROUP_CHAT_ID}
             if case.layout == "feishu_group" else {})
    agent = SimpleAgent(AgentConfig(model_backend="echo", my_agent_home=str(case.home), auto_save_memory=False,
                                    **owner), case.home)
    assert Path(agent.home_paths.owner_compact_dir) == case.compact_root
    agent.conversation_store = case.store
    monkeypatch.setattr(request_context, "_CONTEXT_PREP_SLOW_LOG_MS", 0)
    request = {"working_dir": str(case.owner_home), "conversation": {"thread_id": case.thread_id}}
    pattern = re.compile(r"compact_read_file=(\d+) compact_parse=(\d+) compact_index_query=(\d+) "
                         r"compact_cache_hit=(true|false) compact_cache=(\w+)$")

    def turn(request_id):
        caplog.clear()
        with caplog.at_level(logging.WARNING, logger=request_context.logger.name):
            context = request_context.gateway_conversation_context(request_context.GatewayConversationLoadRequest(
                agent, request, request_id, "continue", defer_compact=True))
        records = [record for record in caplog.records
                   if record.getMessage().startswith("GATEWAY_CONTEXT_PREP_SLOW ")]
        assert len(records) == 1
        steps = context.context_prep_steps_ms
        assert tuple(steps) == _CONTEXT_PREP_STEP_KEYS
        assert {name: steps[name] for name in context.prep_steps_ms} == context.prep_steps_ms
        assert sum(steps[name] for name in _COMPACT_PARTS) <= steps["compact_load"] + 1.5
        match = pattern.search(records[0].getMessage())
        assert match is not None, records[0].getMessage()
        assert [int(value) for value in match.groups()[:3]] == [int(steps[name]) for name in _COMPACT_PARTS]
        assert match.group(4) == ("true" if context.compact_cache_hit else "false")
        assert records[0].context_prep_steps_ms == steps and records[0].compact_cache_hit is context.compact_cache_hit
        return context, match.group(5)

    cold, mode = turn("req-ctx-cold")
    assert (cold.compact_cache_hit, mode) == (False, "fill")
    assert cold.prep_steps_ms["compact_load"] < _COLD_LOAD_LIMIT_SECONDS * 1000
    assert cold.context_prep_steps_ms["compact_index_query"] > 0.0
    for index in range(_WARM_TURNS_COUNT):
        request_id = _append_turn(case, f"ctx{index}") if index % 2 else f"req-ctx-{index}"
        warm, mode = turn(request_id)
        assert (warm.compact_cache_hit, mode) == (True, "delta" if index % 2 else "hit"), warm.context_prep_steps_ms
        assert warm.prep_steps_ms["compact_load"] < _WARM_TURN_LIMIT_SECONDS * 1000
        if mode == "hit":
            assert warm.context_prep_steps_ms["compact_index_query"] == 0.0


def test_append_and_new_compact_generation_invalidate_exactly(built, tmp_path):
    case = _work_clone(built, tmp_path)
    assert _gateway_load(case, "req-g0").timing["compact_cache_mode"] == "fill"
    labels = [_append_turn(case, f"n{index}", assistant=True) for index in range(3)]
    delta = _gateway_load(case, "req-after-append")
    assert delta.timing["compact_cache_mode"] == "delta"
    assert _signature(delta.result) == _signature(_uncached_load(case, "req-after-append").result)
    assert delta.result[3]["verified_assistant_message_count"] >= 3
    # 新代次：同一真实 writer/CAS 覆盖刚追加的整段历史；账本、段库与线程压缩字段全部换代。
    tail = list(message_rows_iterator_rows(case))[-6:]
    thread = _commit_generation(case, tail, GROUP_SUMMARY_CHARS_COUNT)
    assert thread.compact_generation == GROUP_GENERATIONS_COUNT + 1
    fresh = _gateway_load(case, labels[-1])
    assert fresh.timing["compact_cache_mode"] == "fill"
    assert fresh.result[5].view.generation == GROUP_GENERATIONS_COUNT + 1
    # 换代后的一次回填按冷加载口径（节点记忆随段库代次换键，删除/回滚自愈与原路径一致）。
    print("R3_COMPACT_NEW_GENERATION_FILL", case.layout, f"{fresh.seconds:.3f}s", fresh.timing)
    assert fresh.seconds < _COLD_LOAD_LIMIT_SECONDS, fresh.timing
    assert _signature(fresh.result) == _signature(_uncached_load(case, labels[-1], base_reader=True).result)
    covered = {row.message_id for row in tail}
    with message_rows_iterator(fresh.result[1]) as rows:
        assert covered.isdisjoint(row.message_id for row in rows)
    # 新代次文件离开 2 s 窗口后同代次命中（窗口内只返回不入缓存，见 racily-clean 用例）。
    _settle()
    assert _gateway_load(case, labels[-1]).timing["compact_cache_mode"] in ("fill", "hit")
    hit = _gateway_load(case, labels[-1])
    assert hit.timing["compact_cache_mode"] == "hit"
    assert _signature(hit.result) == _signature(fresh.result)


# 函数用途: 读出当前热转写里的全部规范记录（只用于构造新代次的覆盖行）。
def message_rows_iterator_rows(case):
    from agent_py_agent.agent.conversation.message_scan import _message_from_line

    path = case.store.storage.message_path(case.thread_id)
    with path.open("rb") as handle:
        for line in handle:
            if line.strip():
                yield _message_from_line(line, case.thread_id)


def test_segment_packing_invalidates_and_matches_uncached(built, tmp_path):
    case = _work_clone(built, tmp_path)
    _gateway_load(case, "req-pack")
    assert _gateway_load(case, "req-pack").timing["compact_cache_mode"] == "hit"
    before = fixture_shape(case)
    result = _import_legacy_evidence(case.compact_root, allow_unlink=True, unlink_grace_seconds=0)
    after = fixture_shape(case)
    assert result["unlinked"] > 0 and after["pending"] < before["pending"], (before, after, result)
    repacked = _gateway_load(case, "req-pack")
    assert repacked.timing["compact_cache_mode"] == "fill"
    assert _signature(repacked.result) == _signature(_uncached_load(case, "req-pack").result)
    _settle()
    _gateway_load(case, "req-pack")
    assert _gateway_load(case, "req-pack").timing["compact_cache_mode"] == "hit"


def test_manual_deletion_self_heals_like_uncached_path(built, tmp_path):
    cached = clone_fixture(built, tmp_path / "cached")
    plain = clone_fixture(built, tmp_path / "plain")
    compact_module.clear_compact_load_cache()
    _settle()
    _gateway_load(cached, "req-del")
    assert _gateway_load(cached, "req-del").timing["compact_cache_mode"] == "hit"
    # 1) 段卷被手工删除：段目录换代，节点记忆换键；读取交回原读取器（旧散件回退或原错误）。
    volumes = sorted((cached.compact_root / "segments").glob("*.cepack"))
    assert volumes
    for case in (cached, plain):
        (case.compact_root / "segments" / volumes[0].name).unlink()
    observed, loaded = _outcome(_gateway_load, cached, "req-del")
    expected, _ = _outcome(_uncached_load, plain, "req-del")
    assert observed == expected
    assert loaded is None or loaded.timing["compact_cache_mode"] == "fill"
    # 2) 热账本与元数据被手工删除：原路径从冷归档读回同一已提交检查点（COMPACT_LEDGER_COLD_FALLBACK），缓存同样回填。
    _settle()
    _gateway_load(cached, "req-del")
    for case in (cached, plain):
        for suffix in (".jsonl", ".meta.json"):
            (case.compact_root / "conversations" / f"{case.thread_id}{suffix}").unlink()
    observed, loaded = _outcome(_gateway_load, cached, "req-del")
    expected, _ = _outcome(_uncached_load, plain, "req-del")
    assert observed == expected
    assert observed[0] == "ok" and observed[1]["thread"]["compact_generation"] == GROUP_GENERATIONS_COUNT
    assert loaded.timing["compact_cache_mode"] == "fill"
    # 3) 冷归档也被删除：原路径 CAS 重置已无法读取的压缩头并回到完整原文；缓存不得继续给出旧摘要。
    _settle()
    _gateway_load(cached, "req-del")
    for case in (cached, plain):
        shutil.rmtree(case.compact_root / "archive" / case.thread_id)
    observed, loaded = _outcome(_gateway_load, cached, "req-del")
    expected, _ = _outcome(_uncached_load, plain, "req-del")
    assert observed == expected
    assert observed[0] == "ok" and not observed[1]["thread"]["compact_checkpoint_id"], observed[:1]
    assert loaded.timing["compact_cache_mode"] == "fill"
    healed = _gateway_load(cached, "req-del")
    assert _signature(healed.result) == _signature(_uncached_load(cached, "req-del").result)
    _settle()
    _gateway_load(cached, "req-del")
    assert _gateway_load(cached, "req-del").timing["compact_cache_mode"] == "hit"


def test_rollback_of_compact_state_or_transcript_invalidates(built, tmp_path):
    case = _work_clone(built, tmp_path)
    thread_path = case.store.storage.thread_path(case.thread_id)
    ledger = case.compact_root / "conversations" / f"{case.thread_id}.jsonl"
    meta = case.compact_root / "conversations" / f"{case.thread_id}.meta.json"
    backup = tmp_path / "backup"
    backup.mkdir()
    for path in (thread_path, ledger, meta):
        shutil.copy2(path, backup / path.name)
    transcript = case.store.storage.message_path(case.thread_id)
    original_size = transcript.stat().st_size
    request_id = _append_turn(case, "rb0", assistant=True)
    _commit_generation(case, list(message_rows_iterator_rows(case))[-2:], GROUP_SUMMARY_CHARS_COUNT)
    _settle()
    _gateway_load(case, request_id)
    newer = _gateway_load(case, request_id)
    assert newer.timing["compact_cache_mode"] == "hit" and newer.result[5].view.generation == GROUP_GENERATIONS_COUNT + 1
    # 1) 回滚 Compact 状态（线程记录 + 账本 + 元数据恢复到上一代，mtime 原样保留）。
    for path in (thread_path, ledger, meta):
        staged = path.with_name(path.name + ".rollback")
        shutil.copy2(backup / path.name, staged)
        os.replace(staged, path)
    rolled = _gateway_load(case, request_id)
    assert rolled.timing["compact_cache_mode"] == "fill"
    assert rolled.result[5].view.generation == GROUP_GENERATIONS_COUNT
    assert _signature(rolled.result) == _signature(_uncached_load(case, request_id).result)
    # 2) 同长度原地改写一条已缓存且可见的尾行（非登记追加）：热文件代次变化但长度不变，必须完整回填。
    _settle()
    _gateway_load(case, "req-other")
    cached = _gateway_load(case, "req-other")
    assert cached.timing["compact_cache_mode"] == "hit"
    with message_rows_iterator(cached.result[1]) as rows:
        assert "turn rb0" in [row.content for row in rows]
    raw = transcript.read_bytes()
    marker = raw.rindex(b"turn rb0")
    with transcript.open("r+b") as handle:
        handle.seek(marker)
        handle.write(b"turn RB0")
    observed, loaded = _outcome(_gateway_load, case, "req-other")
    expected, _ = _outcome(_uncached_load, case, "req-other")
    assert observed == expected
    assert loaded is None or loaded.timing["compact_cache_mode"] == "fill"
    # 3) 转写截断回滚到追加前的长度：不得按旧尾界增量，结局与原路径相同。
    os.truncate(transcript, original_size)
    observed, loaded = _outcome(_gateway_load, case, "req-after-truncate")
    expected, _ = _outcome(_uncached_load, case, "req-after-truncate")
    assert observed == expected
    assert loaded is None or loaded.timing["compact_cache_mode"] == "fill"


def test_racily_clean_window_never_stores_unsettled_reads(built, tmp_path, monkeypatch):
    case = clone_fixture(built, tmp_path / "work")
    compact_module.clear_compact_load_cache()
    monkeypatch.setattr(cache_freshness, "CACHE_TRUST_AGE_SECONDS", 3600.0)
    loads = [_gateway_load(case, "req-racy") for _ in range(3)]
    assert [item.timing["compact_cache_mode"] for item in loads] == ["fill"] * 3
    assert compact_module.compact_load_cache_stats()["entries"] == 0
    assert _signature(loads[-1].result) == _signature(_uncached_load(case, "req-racy").result)
    monkeypatch.setattr(cache_freshness, "CACHE_TRUST_AGE_SECONDS", 2.0)
    _settle()
    assert [_gateway_load(case, "req-racy").timing["compact_cache_mode"] for _ in range(2)] == ["fill", "hit"]


def test_cache_and_node_memo_are_strictly_bounded(built, tmp_path, monkeypatch):
    cases = [clone_fixture(built, tmp_path / f"owner{index}") for index in range(3)]
    compact_module.clear_compact_load_cache()
    _settle()
    monkeypatch.setattr(compact_module, "COMPACT_LOAD_CACHE_MAX_ENTRIES", 2)
    for case in cases:
        assert _gateway_load(case, "req-lru").timing["compact_cache_mode"] == "fill"
    assert compact_module.compact_load_cache_stats()["entries"] == 2
    assert _gateway_load(cases[2], "req-lru").timing["compact_cache_mode"] == "hit"
    assert _gateway_load(cases[0], "req-lru").timing["compact_cache_mode"] == "fill"  # 最久未用者已被淘汰
    assert _gateway_load(cases[1], "req-lru").timing["compact_cache_mode"] == "fill"
    entry_bytes = compact_module.compact_load_cache_stats()["entry_bytes"] // 2
    monkeypatch.setattr(compact_module, "COMPACT_LOAD_CACHE_MAX_BYTES", entry_bytes + entry_bytes // 2)
    assert _gateway_load(cases[2], "req-lru").timing["compact_cache_mode"] == "fill"
    stats = compact_module.compact_load_cache_stats()
    assert stats["entries"] == 1 and stats["entry_bytes"] <= entry_bytes + entry_bytes // 2
    monkeypatch.setattr(compact_module, "COMPACT_LOAD_CACHE_ENTRY_MAX_BYTES", 1024)
    for _ in range(2):
        assert _gateway_load(cases[0], "req-lru").timing["compact_cache_mode"] == "fill"
    assert compact_module.compact_load_cache_stats()["entries"] <= 1
    monkeypatch.setattr(checkpoints, "COMPACT_EVIDENCE_NODE_MEMO_MAX_NODES", 64)
    monkeypatch.setattr(checkpoints, "COMPACT_EVIDENCE_NODE_MEMO_MAX_BYTES", 256 * 1024)
    compact_module.clear_compact_load_cache()
    limited = _gateway_load(cases[1], "req-lru")
    stats = compact_module.compact_load_cache_stats()
    assert stats["nodes"] <= 64 and stats["node_bytes"] <= 256 * 1024
    assert _signature(limited.result) == _signature(_uncached_load(cases[1], "req-lru").result)


def test_sixteen_concurrent_turns_match_uncached_results(built, tmp_path):
    case = _work_clone(built, tmp_path)
    request_id = "req-concurrent"

    def run_threads(target):
        barrier = threading.Barrier(_CONCURRENT_THREADS_COUNT)
        outcomes: list = [None] * _CONCURRENT_THREADS_COUNT

        def worker(index):
            try:
                barrier.wait()
                outcomes[index] = target(index)
            except BaseException as exc:  # noqa: BLE001 - 线程异常带回主线程断言
                outcomes[index] = exc
        workers = [threading.Thread(target=worker, args=(index,)) for index in range(_CONCURRENT_THREADS_COUNT)]
        for item in workers:
            item.start()
        for item in workers:
            item.join()
        errors = [item for item in outcomes if isinstance(item, BaseException)]
        assert not errors, errors[:3]
        return outcomes

    def repeated_loads(_index):
        return [(loaded.timing["compact_cache_mode"], _signature(loaded.result))
                for loaded in (_gateway_load(case, request_id) for _ in range(3))]

    for phase in range(3):
        if phase:
            for turn in range(4):
                _append_turn(case, f"c{phase}-{turn}", assistant=True)
        expected = _signature(_uncached_load(case, request_id).result)
        if phase == 0:
            compact_module.clear_compact_load_cache()
        observed = [item for outcome in run_threads(repeated_loads) for item in outcome]
        assert all(signature == expected for _mode, signature in observed)
        assert {mode for mode, _signature_value in observed} <= {"fill", "hit", "delta"}
        assert compact_module.compact_load_cache_stats()["entries"] == 1
    # 写者并发追加：每个读到的结果都必须是最终原路径结果的一个前缀（逐行字节、顺序一致），不得出现撕裂或旧尾界错位。
    stop = threading.Event()

    def writer():
        for turn in range(24):
            _append_turn(case, f"w{turn}", assistant=turn % 2 == 0)
        stop.set()

    def reader(index):
        if index == 0:
            writer()
            return []
        seen = []
        while not stop.is_set():
            loaded = _gateway_load(case, request_id)
            with message_rows_iterator(loaded.result[1]) as rows:
                seen.append([row.message_id for row in rows])
        return seen

    observed = run_threads(reader)
    final = _uncached_load(case, request_id)
    with message_rows_iterator(final.result[1]) as rows:
        reference = [row.message_id for row in rows]
    snapshots = [ids for outcome in observed for ids in outcome]
    assert snapshots and all(ids == reference[:len(ids)] for ids in snapshots)
    assert _signature(_gateway_load(case, request_id).result) == _signature(final.result)


@pytest.mark.skipif(not os.environ.get(_AMPLIFY_ENV), reason=f"set {_AMPLIFY_ENV}=<2..10> to run amplified fixture")
@pytest.mark.parametrize("layout", _LAYOUTS)
def test_amplified_fixture_meets_targets(layout, tmp_path):
    factor = int(os.environ[_AMPLIFY_ENV])
    assert 2 <= factor <= 10
    source = build_compact_fixture(tmp_path / "source", layout, generations=GROUP_GENERATIONS_COUNT * factor)
    shape = fixture_shape(source)
    assert all(shape[name] >= minimum * factor for name, minimum in _PRODUCTION_INDEX_ROWS.items()), shape
    case = _work_clone(source, tmp_path)
    cold = _gateway_load(case, "req-amp-cold")
    assert cold.seconds < _COLD_LOAD_LIMIT_SECONDS, cold.timing
    turns = [_gateway_load(case, f"req-amp-u{turn}") for turn in range(_WARM_TURNS_COUNT)]
    turns += [_gateway_load(case, _append_turn(case, f"amp{turn}")) for turn in range(_WARM_TURNS_COUNT)]
    assert max(item.seconds for item in turns) < _WARM_TURN_LIMIT_SECONDS, [(t.seconds, t.timing) for t in turns]
    assert _signature(turns[-1].result) == _signature(_uncached_load(case, f"req-amp{_WARM_TURNS_COUNT - 1}").result)


# 函数用途: 列出外部按精确单文件路径克隆好的真实会话目录（未设置时为空）。
def _real_clone_sources():
    return [Path(item) for item in os.environ.get(_REAL_CLONE_ENV, "").split(os.pathsep) if item.strip()]


@pytest.mark.skipif(not _real_clone_sources(), reason=f"set {_REAL_CLONE_ENV} to exact-path clones of real threads")
@pytest.mark.parametrize("layout", _LAYOUTS)
@pytest.mark.parametrize("source", _real_clone_sources() or [None])
def test_real_cloned_production_thread_meets_targets(source, layout, tmp_path):
    live = (Path.home() / ".my-agent").resolve()
    resolved = source.resolve()
    assert resolved != live and live not in resolved.parents, "real-clone source must never be the live home"
    thread_id = json.loads((source / "clone_report.json").read_text(encoding="utf-8"))["thread"]
    # 同一份真实克隆分别放进群聊 owner 与本机 local/main 两种生产布局（Feishu == TUI：同数据、同门槛）。
    _owner_id, owner_home, conversations = _layout_paths(tmp_path / "real", layout)
    conversations.parent.mkdir(parents=True)
    subprocess.run(["cp", "-cR", str(source / "conversations"), str(conversations)], check=True, capture_output=True)
    subprocess.run(["cp", "-cR", str(source / "compact"), str(owner_home / "compact")], check=True,
                   capture_output=True)
    manifest = conversations / "messages" / f"{thread_id}.manifest.json"
    if manifest.exists():
        # 克隆后的热文件 inode 必然不同：与写者恢复步骤一样把清单里的热文件身份改成克隆自身（该字段不在封印内）。
        state = json.loads(manifest.read_text(encoding="utf-8"))
        info = os.stat(conversations / "messages" / f"{thread_id}.jsonl")
        state["hot_identity"] = [info.st_dev, info.st_ino]
        manifest.write_text(json.dumps(state, sort_keys=True) + "\n", encoding="utf-8")
    case = open_case(tmp_path / "real", layout, thread_id)
    # 旧版清单（无 hot_frontier/rotation_id）由真实写者在首次登记追加时一次性规范化；先完成这一步再测稳态回合。
    _append_turn(case, "real-setup")
    compact_module.clear_compact_load_cache()
    _settle()
    cold = _gateway_load(case, "req-real-cold")
    assert cold.seconds < _COLD_LOAD_LIMIT_SECONDS, cold.timing
    turns = [_gateway_load(case, f"req-real-u{turn}") for turn in range(_WARM_TURNS_COUNT)]
    turns += [_gateway_load(case, _append_turn(case, f"real{turn}")) for turn in range(_WARM_TURNS_COUNT)]
    assert max(item.seconds for item in turns) < _WARM_TURN_LIMIT_SECONDS, [(t.seconds, t.timing) for t in turns]
    assert {item.timing["compact_cache_mode"] for item in turns} <= {"hit", "delta"}
    last = f"req-real{_WARM_TURNS_COUNT - 1}"
    assert _signature(_gateway_load(case, last).result) == _signature(_uncached_load(case, last).result)
