"""tokens 模块测试。

测试 token 统计、预算控制、账本管理核心函数。
"""
from __future__ import annotations

import json
import math
import sqlite3
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from pathlib import Path
from types import ModuleType
from unittest.mock import MagicMock, patch

import pytest

from agent_py_agent.tests.kept_helpers import kept_json, kept_text


class TestEstimateTokensEdge:
    """测试 token 估算的边界情况。"""

    def test_estimate_none(self):
        """测试 None 输入。"""
        from agent_py_agent.agent.memory_archive.tokens import estimate_tokens

        result = estimate_tokens(None)
        assert result >= 1

    def test_estimate_mixed_content(self):
        """测试中英文混合内容。"""
        from agent_py_agent.agent.memory_archive.tokens import estimate_tokens

        result = estimate_tokens("Hello 你好 World 世界")
        assert result >= 1

    def test_estimate_numeric(self):
        """测试数字输入。"""
        from agent_py_agent.agent.memory_archive.tokens import estimate_tokens

        result = estimate_tokens(12345)
        assert result >= 1

    def test_estimate_deeply_nested(self):
        """测试深层嵌套结构。"""
        from agent_py_agent.agent.memory_archive.tokens import estimate_tokens

        data = {"a": {"b": {"c": {"d": "value"}}}}
        result = estimate_tokens(data)
        assert result >= 1


class TestAppendSessionTokenUsage:
    """测试会话 token 用量追加。"""

    def test_new_session(self, tmp_path: Path):
        """测试新会话首次记录。"""
        from agent_py_agent.agent.memory_archive.tokens import (
            TurnTokenUsage,
            append_session_token_usage,
        )

        result = append_session_token_usage(
            root=tmp_path,
            usage=TurnTokenUsage(
                session_id="new_session",
                turn_id="turn_1",
                input_tokens=150,
                output_tokens=300,
                tool_tokens=50,
                created_at="2026-05-03T10:00:00Z",
            ),
        )

        assert result["turn_total"] == 500
        assert result["cumulative_tokens"] == 500
        assert result["turn_count"] == 1

    def test_existing_session(self, tmp_path: Path):
        """测试追加到已有会话。"""
        from agent_py_agent.agent.memory_archive.tokens import (
            TurnTokenUsage,
            append_session_token_usage,
        )

        # 第一次
        append_session_token_usage(
            root=tmp_path,
            usage=TurnTokenUsage(
                session_id="existing",
                turn_id="turn_1",
                input_tokens=100,
                output_tokens=100,
                tool_tokens=0,
                created_at="2026-05-03T10:00:00Z",
            ),
        )

        # 第二次
        result = append_session_token_usage(
            root=tmp_path,
            usage=TurnTokenUsage(
                session_id="existing",
                turn_id="turn_2",
                input_tokens=200,
                output_tokens=200,
                tool_tokens=0,
                created_at="2026-05-03T10:01:00Z",
            ),
        )

        assert result["turn_count"] == 2
        assert result["cumulative_tokens"] == 600

    def test_zero_tokens(self, tmp_path: Path):
        """测试零 token 用量。"""
        from agent_py_agent.agent.memory_archive.tokens import (
            TurnTokenUsage,
            append_session_token_usage,
        )

        result = append_session_token_usage(
            root=tmp_path,
            usage=TurnTokenUsage(
                session_id="zero_test",
                turn_id="turn_1",
                input_tokens=0,
                output_tokens=0,
                tool_tokens=0,
                created_at="2026-05-03T10:00:00Z",
            ),
        )

        assert result["turn_total"] == 0
        assert result["cumulative_tokens"] == 0

    def test_large_token_values(self, tmp_path: Path):
        """测试大数值 token 处理。"""
        from agent_py_agent.agent.memory_archive.tokens import (
            TurnTokenUsage,
            append_session_token_usage,
        )

        result = append_session_token_usage(
            root=tmp_path,
            usage=TurnTokenUsage(
                session_id="large",
                turn_id="turn_1",
                input_tokens=1000000,
                output_tokens=2000000,
                tool_tokens=500000,
                created_at="2026-05-03T10:00:00Z",
            ),
        )

        assert result["turn_total"] == 3500000


@pytest.fixture(params=["local/main", "providers/feishu/users/ou_token_ledger"], ids=["tui", "feishu"])
def token_owner(tmp_path, request):
    from agent_py_agent.agent.user_space.owner_resolver import (
        owner_identity_from_owner_id,
        resolve_owner_home,
    )

    return resolve_owner_home(tmp_path, owner_identity_from_owner_id(request.param)).home_dir


# 与 ab49748e1 原件逐字对照。CI 浅克隆缺少该对象时仍执行原函数。
_TOKENS_1203_USAGE = '''\
@dataclass(frozen=True)
class TurnTokenUsage:
    """Bundle for append_session_token_usage keyword parameters."""

    session_id: str
    turn_id: str
    input_tokens: int
    output_tokens: int
    tool_tokens: int
    created_at: str
'''
_TOKENS_1203_APPEND = '''\
def token_ledger_dir(root: str | Path) -> Path:

    return Path(root) / "memory_archive" / "tokens"


def append_session_token_usage(
    root: str | Path,
    *,
    usage: TurnTokenUsage,
) -> dict[str, Any]:

    path = token_ledger_dir(root) / f"{usage.session_id}.json"
    if path.exists():
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            payload = {}
    else:
        payload = {}
    turns = payload.get("turns", [])
    if not isinstance(turns, list):
        turns = []
    turn_total = max(0, int(usage.input_tokens)) + max(0, int(usage.output_tokens)) + max(0, int(usage.tool_tokens))
    turns.append(
        {
            "turn_id": str(usage.turn_id),
            "created_at": str(usage.created_at),
            "input_tokens": max(0, int(usage.input_tokens)),
            "output_tokens": max(0, int(usage.output_tokens)),
            "tool_tokens": max(0, int(usage.tool_tokens)),
            "turn_total": turn_total,
        }
    )
    cumulative = sum(int(item.get("turn_total", 0) or 0) for item in turns)
    written = {
        "session_id": str(usage.session_id),
        "turn_count": len(turns),
        "cumulative_tokens": cumulative,
        "turns": turns,
    }
    # LLM: 会话 token 账本属会话数据，落盘走私有原子写（0600/0700）；输出字节与原实现一致（无尾换行）。
    write_private_text_file_atomic(path, json.dumps(written, ensure_ascii=False, indent=2, sort_keys=True))
    return {
        "path": str(path),
        "session_id": str(usage.session_id),
        "turn_id": str(usage.turn_id),
        "turn_total": turn_total,
        "cumulative_tokens": cumulative,
        "turn_count": len(turns),
    }
'''
_TOKENS_1203_IMPORTS = """\
from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..common.json_io import write_private_text_file_atomic
"""


_APPEND_1203 = """
from agent_py_agent.agent.memory_archive import tokens as old
assert Path(old.__file__).resolve() == Path.cwd() / 'agent_py_agent/agent/memory_archive/tokens.py'
root, session_id = Path(sys.argv[1]), sys.argv[2]
print(json.dumps(old.append_session_token_usage(root, usage=old.TurnTokenUsage(
    session_id, 't4', 400, 0, 0, '2026-12-04T10:04:00Z'))))
"""


# 1203 的原样源码放在自己的目录里，由子进程去跑，不在新版进程里加载。
@pytest.fixture(scope="module")
def tokens_1203(tmp_path_factory):
    from agent_py_agent.tests._old_release_trees import archive, has_history

    revision = "ab49748e153dcd5cbbd1cb1086f8eb0d6393ae2e"
    repo = Path(__file__).resolve().parents[2]
    if not has_history():
        pytest.skip("the exact 1203 writer needs a local Git checkout; run this whole file there too")
    found = subprocess.run(["git", "cat-file", "-e", f"{revision}^{{commit}}"], cwd=repo, check=False)
    if found.returncode != 0:
        shallow = subprocess.check_output(["git", "rev-parse", "--is-shallow-repository"], cwd=repo, text=True)
        if shallow.strip() == "true":
            pytest.skip("shallow checkout has no 1203 object; run this whole file in a full checkout")
        found.check_returncode()
    tree = archive(tmp_path_factory.mktemp("writer-1203") / "src", revision)
    source = (tree / "agent_py_agent/agent/memory_archive/tokens.py").read_text(encoding="utf-8")
    assert _TOKENS_1203_USAGE in source
    assert _TOKENS_1203_APPEND in source
    source_lines = set(source.splitlines())
    assert all(line in source_lines for line in _TOKENS_1203_IMPORTS.splitlines() if line)
    return tree


@pytest.mark.parametrize(
    ("original_v1_view", "expected_1203_total"), [(False, 1000), (True, 700)],
    ids=["carry-view", "original-v1-view"],
)
def test_token_ledger_round_trip_through_1203(token_owner, tokens_1203, original_v1_view, expected_1203_total):
    import os

    from agent_py_agent.agent.memory_archive import tokens
    from agent_py_agent.agent.user_space import kept_files
    from agent_py_agent.cli.kept_export import export_person
    from agent_py_agent.tests._old_release_trees import child
    from agent_py_agent.tests.kept_helpers import kept_bytes, kept_mtime_ns

    session_id = "session"
    expected_ids = ["t1", "t2", "t3", "t4", "t5"]
    for ordinal in range(1, 4):
        receipt = tokens.append_session_token_usage(token_owner, usage=tokens.TurnTokenUsage(
            session_id, f"t{ordinal}", ordinal * 100, 0, 0, f"2026-12-04T10:0{ordinal}:00Z",
        ))
    assert (receipt["turn_count"], receipt["cumulative_tokens"]) == (3, 600)
    path = Path(receipt["path"])
    projection = kept_json(path)
    carry, latest = projection["turns"]
    assert carry["turn_id"] == "__sqlite_carry__"
    assert carry["synthetic_carry"] is True
    assert (carry["turn_total"], latest["turn_id"]) == (300, "t3")
    # 退回：先把库里的账写回旧文件，再让 1203 自己的程序在子进程里记一轮。
    export_person(token_owner)
    assert os.path.lexists(path)
    if original_v1_view:
        # e7b3bf0e8 的 v1 读视图只发布末轮，尚未发布合成进位或新版标记。
        path.write_text(json.dumps({
            "session_id": session_id, "turn_count": 3, "cumulative_tokens": 600,
            "created_at": latest["created_at"], "turns": [latest],
        }), encoding="utf-8")
    old_receipt = child(tokens_1203, _APPEND_1203, token_owner, session_id)
    # 再升上来：关掉连接，新版从 1203 写下的旧文件重新接手。
    kept_files.close_connections(token_owner, scope="user")
    assert old_receipt["path"] == str(path)
    assert old_receipt["cumulative_tokens"] == expected_1203_total
    old_bytes = kept_bytes(path)
    before_append = tokens.materialize_session_token_ledger_json(token_owner, session_id)
    assert (before_append["turn_count"], before_append["cumulative_tokens"]) == (4, 1000)
    assert [turn["turn_id"] for turn in before_append["turns"]] == expected_ids[:4]
    assert kept_bytes(path) == old_bytes
    # 新版从旧文件接手：1203 记下的 t4 进库，而且只进一次。
    with closing(sqlite3.connect(token_owner / "runtime.db")) as db:
        assert db.execute(
            "SELECT COUNT(*) FROM tok_turns WHERE session_id = ? AND turn_id = 't4'", (session_id,),
        ).fetchone() == (1,)

    fifth_turn = tokens.TurnTokenUsage(session_id, "t5", 500, 0, 0, "2026-12-04T10:05:00Z")
    receipt = tokens.append_session_token_usage(token_owner, usage=fifth_turn)
    assert (receipt["turn_count"], receipt["cumulative_tokens"]) == (5, 1500)
    assert tokens.append_session_token_usage(token_owner, usage=fifth_turn) == receipt
    with closing(sqlite3.connect(token_owner / "runtime.db")) as db:
        assert db.execute(
            "SELECT turn_id FROM tok_turns WHERE session_id = ? ORDER BY ordinal", (session_id,),
        ).fetchall() == [
            (turn_id,) for turn_id in expected_ids
        ]
    view_before_read = kept_bytes(path)
    full_ledger = tokens.materialize_session_token_ledger_json(token_owner, session_id)
    assert (full_ledger["turn_count"], full_ledger["cumulative_tokens"]) == (5, 1500)
    assert [(turn["turn_id"], turn["turn_total"]) for turn in full_ledger["turns"]] == list(zip(
        expected_ids, [100, 200, 300, 400, 500], strict=True,
    ))
    assert kept_bytes(path) == view_before_read


def test_legacy_ledger_migrates_and_remains_readable(token_owner, monkeypatch):
    from agent_py_agent.agent.memory_archive import tokens
    from agent_py_agent.agent.memory_archive.compact import _token_summary

    path = tokens.token_ledger_dir(token_owner) / "session.json"
    path.parent.mkdir(parents=True)
    old_turns = [
        {"turn_id": "previous", "turn_total": 31, "created_at": "2026-12-03T11:00:00Z"},
        {"turn_id": "previous", "turn_total": 43, "created_at": "2026-12-03T10:00:00Z"},
    ]
    path.write_text(json.dumps({
        "session_id": "session", "turn_count": 2, "cumulative_tokens": 74, "turns": old_turns,
    }), encoding="utf-8")
    current = tokens.TurnTokenUsage("session", "current", 4, 5, 6, "2026-12-03T09:00:00Z")
    result = tokens.append_session_token_usage(token_owner, usage=current)
    assert result == {
        "path": str(path), "session_id": "session", "turn_id": "current",
        "turn_total": 15, "turn_count": 3, "cumulative_tokens": 89,
    }
    summary = _token_summary(token_owner, "session")
    assert summary["ledger_count"] == 1
    assert summary["turn_count"] == 3
    assert summary["cumulative_tokens"] == 89
    assert summary["latest"][0]["created_at"] == "2026-12-03T11:00:00Z"
    projection = kept_json(path)
    assert [turn["turn_total"] for turn in projection["turns"]] == [74, 15]

    def reject_legacy_read(*args, **kwargs):
        pytest.fail("已迁移的旧账不得再次全量读取")

    monkeypatch.setattr(tokens, "_missing_token_turns", reject_legacy_read)
    monkeypatch.setattr(tokens, "_missing_runtime_token_turns", reject_legacy_read)
    retry = tokens.TurnTokenUsage("session", "previous", 80, 0, 0, "2026-12-03T12:00:00Z")
    receipt = tokens.append_session_token_usage(token_owner, usage=retry)
    assert (receipt["turn_total"], receipt["turn_count"], receipt["cumulative_tokens"]) == (31, 3, 89)
    with closing(sqlite3.connect(token_owner / "runtime.db")) as db:
        rows = [json.loads(row[0]) for row in db.execute(
            "SELECT payload FROM tok_turns WHERE session_id = ? AND ordinal > ? ORDER BY ordinal LIMIT ?",
            ("session", 0, 2),
        )]
    assert rows == old_turns


def test_concurrent_turns_are_committed_once_per_owner(token_owner, monkeypatch):
    from agent_py_agent.agent.memory_archive import tokens

    publish = tokens.write_private_text_file_if_changed_unlocked
    acquire = tokens.locked_json_path
    writing_first = threading.Event()
    allow_publish = threading.Event()
    waiting_to_append = threading.Barrier(3)

    def pause_first(path, content):
        if json.loads(content)["turn_count"] == 1:
            writing_first.set()
            assert allow_publish.wait(timeout=5)
        return publish(path, content)

    @contextmanager
    def observe_waiters(path):
        if writing_first.is_set():
            waiting_to_append.wait(timeout=5)
        with acquire(path):
            yield

    monkeypatch.setattr(tokens, "write_private_text_file_if_changed_unlocked", pause_first)
    monkeypatch.setattr(tokens, "locked_json_path", observe_waiters)
    first = tokens.TurnTokenUsage("session", "first", 10, 0, 0, "2026-12-04")
    retry = tokens.TurnTokenUsage("session", "first", 20, 0, 0, "2026-12-04")
    next_turn = tokens.TurnTokenUsage("session", "second", 30, 0, 0, "2026-12-04")

    with ThreadPoolExecutor(max_workers=3) as pool:
        original = pool.submit(tokens.append_session_token_usage, token_owner, usage=first)
        try:
            assert writing_first.wait(timeout=5)
            replayed = pool.submit(tokens.append_session_token_usage, token_owner, usage=retry)
            distinct = pool.submit(tokens.append_session_token_usage, token_owner, usage=next_turn)
            waiting_to_append.wait(timeout=5)
        finally:
            allow_publish.set()
        assert original.result(timeout=5)["turn_total"] == 10
        assert replayed.result(timeout=5)["turn_total"] == 10
        latest = distinct.result(timeout=5)
    assert (latest["turn_count"], latest["cumulative_tokens"]) == (2, 40)
    written = kept_json(Path(latest["path"]))
    assert (written["turn_count"], written["cumulative_tokens"]) == (2, 40)


def test_failed_token_projection_preserves_committed_history(token_owner, monkeypatch):
    from agent_py_agent.agent.memory_archive import tokens
    from agent_py_agent.agent.user_space import kept_files

    path = tokens.token_ledger_dir(token_owner) / "session.json"
    path.parent.mkdir(parents=True)
    old_payload = json.dumps({"session_id": "session", "turn_count": 1, "cumulative_tokens": 11,
                              "turns": [{"turn_id": "previous", "turn_total": 11}]})
    path.write_text(old_payload, encoding="utf-8")
    current = tokens.TurnTokenUsage("session", "current", 4, 5, 6, "2026-12-04")

    def fail_publish(*args, **kwargs):
        raise OSError("test interruption")

    with monkeypatch.context() as patch_publish:
        patch_publish.setattr(tokens, "write_private_text_file_if_changed_unlocked", fail_publish)
        with pytest.raises(OSError, match="TOKEN_LEDGER_PROJECTION_FAILED"):
            tokens.append_session_token_usage(token_owner, usage=current)
    assert kept_text(path) == old_payload
    database = token_owner / "runtime.db"
    assert not Path(f"{database}-journal").exists()
    kept_files.close_connections(token_owner, scope="user")
    # 获取 SQLite 原生写锁，证明失败出口没有遗留事务或句柄占用。
    db = sqlite3.connect(database, timeout=0)
    try:
        db.execute("BEGIN EXCLUSIVE")
        assert db.execute(
            "SELECT turn_id FROM tok_turns WHERE session_id = ? ORDER BY ordinal", ("session",),
        ).fetchall() == [
            ("previous",), ("current",),
        ]
    finally:
        db.close()
    receipt = tokens.append_session_token_usage(token_owner, usage=current)
    assert (receipt["turn_count"], receipt["cumulative_tokens"]) == (2, 26)
    assert kept_json(path)["cumulative_tokens"] == 26


class TestPayloadEstimation:
    """通过 estimate_tokens 验证不同输入类型，不绑定内部编码方式。"""

    def test_string_payload(self):
        """测试字符串输入直接返回。"""
        from agent_py_agent.agent.memory_archive.tokens import estimate_tokens

        text = "hello world"
        result = estimate_tokens(text)
        assert result >= 1

    def test_dict_payload(self):
        """测试字典转 JSON。"""
        from agent_py_agent.agent.memory_archive.tokens import estimate_tokens

        data = {"key": "value"}
        result = estimate_tokens(data)
        assert result >= 1

    def test_list_payload(self):
        """测试列表转 JSON。"""
        from agent_py_agent.agent.memory_archive.tokens import estimate_tokens

        data = [1, 2, 3]
        result = estimate_tokens(data)
        assert result >= 1


class TestStructuredOverhead:
    """测试结构化数据开销计算。"""

    def test_dict_overhead(self):
        """测试字典开销（字段数/2）。"""
        from agent_py_agent.agent.memory_archive.tokens import estimate_tokens

        data = {"a": 1, "b": 2, "c": 3, "d": 4}
        result = estimate_tokens(data)
        # 应该有额外的结构化开销
        assert result >= 1

    def test_list_overhead(self):
        """测试列表开销（元素数/4）。"""
        from agent_py_agent.agent.memory_archive.tokens import estimate_tokens

        data = [1, 2, 3, 4, 5, 6, 7, 8]
        result = estimate_tokens(data)
        assert result >= 1

    def test_tuple_overhead(self):
        """测试元组开销。"""
        from agent_py_agent.agent.memory_archive.tokens import estimate_tokens

        data = (1, 2, 3, 4)
        result = estimate_tokens(data)
        assert result >= 1

    def test_set_overhead(self):
        """测试集合开销。"""
        from agent_py_agent.agent.memory_archive.tokens import estimate_tokens

        data = {"a", "b", "c"}
        result = estimate_tokens(data)
        assert result >= 1

    def test_string_no_overhead(self):
        """测试字符串无结构化开销。"""
        from agent_py_agent.agent.memory_archive.tokens import estimate_tokens

        text = "plain text"
        result = estimate_tokens(text)
        assert result >= 1


# LLM: 保留原完整JSON及UTF8顺序作为独立数值基准，不调用产品内部长度或结构上界帮助函数。
# 函数用途: 对照编码优化前的预算口径及异常优先级，只在隔离测试内计算，不写账或发请求。
def _legacy_token_estimate(payload: object) -> int:
    try:
        text = payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str)
    except (TypeError, ValueError):
        text = str(payload)
    overhead = max(1, len(payload) // 2) if isinstance(payload, dict) else max(1, len(payload) // 4) if isinstance(payload, (list, tuple, set)) else 0
    return max(1, math.ceil(len(text.encode("utf-8")) / 3), math.ceil(len(text) / 3)) + overhead if text else 1


@pytest.mark.parametrize("payload", [
    "", "中文🪴\\\"\n", None, True, 123, float("nan"), float("inf"),
    {"z": [1, "甲", {"b": "🪴"}], "a": False}, ("a", "b"), {1, 2},
    {"mixed": 1, 2: "key"}, {None: "null key"}, Path("example/file.txt"),
    {"a": "\ud800", "b": {1: "x", "str": "y"}},
])
def test_estimator_preserves_original_numeric_contract(payload):
    from agent_py_agent.agent.memory_archive.tokens import estimate_tokens

    assert estimate_tokens(payload) == _legacy_token_estimate(payload)


def test_streamed_estimator_circular_fallback_and_utf8_error_stay_distinct():
    from agent_py_agent.agent.memory_archive.tokens import estimate_tokens

    circular = []
    circular.append(circular)
    assert estimate_tokens(circular) == 4  # 旧str回退"[[...]]"：7字节/3向上取整+1结构开销。
    for payload in ("\ud800", {"value": "\ud800"}, ["\ud800"]):
        with pytest.raises(UnicodeEncodeError):
            estimate_tokens(payload)


def test_small_json_uses_direct_encoding_and_large_payload_stays_streamed(monkeypatch):
    from agent_py_agent.agent.memory_archive import tokens

    small = {"history": ["正文🪴\n" * 100], "counts": (None, True, -1000, 1.25)}
    large = {"history": ["x" * (tokens._SMALL_JSON_MAX_BYTES + 1)]}
    expected = [_legacy_token_estimate(payload) for payload in (small, large)]
    original = json.dumps
    calls = []

    def bounded_dumps(payload, **kwargs):
        # 合成路径逐元素物化；记录必须在任何断言前，否则断言失败会被合成层回退捕获吞掉。
        calls.append(payload)
        return original(payload, **kwargs)

    monkeypatch.setattr(json, "dumps", bounded_dumps)
    assert [tokens.estimate_tokens(payload) for payload in (small, large)] == expected
    assert calls, "小来源仍应走有界直接编码"
    for call in calls:
        assert call is not large, "大来源不能恢复整份JSON副本"
        assert tokens._bounded_json_size(call, tokens._SMALL_JSON_MAX_BYTES) is not None, (
            "不能物化未证明有界的来源"
        )


@pytest.mark.parametrize("payload", [
    {"value": "\x00\x01\t\n\r\\\"中🪴"},
    {1: -10**70, 2: [None, False, -5e-324, 1.7976931348623157e308]},
    {None: (float("nan"), float("inf"))},
    {False: "布尔键"},
    {-1.25: "浮点键"},
])
def test_small_json_upper_bound_covers_encoded_utf8(payload):
    from agent_py_agent.agent.memory_archive import tokens

    size = tokens._bounded_json_size(payload, tokens._SMALL_JSON_MAX_BYTES)
    assert size is not None
    assert len(json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str).encode("utf-8")) <= size
    assert tokens._bounded_json_size(payload, size) == size
    assert tokens._bounded_json_size(payload, size - 1) is None


@pytest.mark.parametrize("shape", ["circular", "deep", "unknown", "subclass"])
def test_unproven_shapes_keep_original_streaming_semantics(monkeypatch, shape):
    from agent_py_agent.agent.memory_archive import tokens

    class CustomList(list):
        pass

    if shape == "circular":
        payload = []
        payload.append(payload)
    elif shape == "deep":
        payload = "leaf"
        for _ in range(tokens._SMALL_JSON_MAX_DEPTH + 1):
            payload = [payload]
    else:
        payload = Path("example/file.txt") if shape == "unknown" else CustomList([1, "中文"])
    expected = _legacy_token_estimate(payload)
    calls = []

    def reject_direct_encoding(*args, **_kwargs):
        # 记录必须在抛出前：合成层会把异常吞成回退，末尾的 calls 断言才是可靠守卫。
        calls.append(args[0])
        raise TypeError("未证明有界的结构必须保留流式编码")

    monkeypatch.setattr(json, "dumps", reject_direct_encoding)
    assert tokens.estimate_tokens(payload) == expected
    assert calls == [], "未证明有界的结构不能被合成路径物化编码"


def test_size_probe_does_not_invoke_custom_conversion_or_type_comparison():
    from agent_py_agent.agent.memory_archive import tokens

    calls = []

    class CustomType(type):
        def __eq__(cls, other):
            pytest.fail("上界检查只能按类型身份判断，不能执行自定义比较")

    class CustomValue(metaclass=CustomType):
        def __str__(self):
            calls.append(True)
            return "完整内容"

    payload = {"value": CustomValue()}
    assert tokens._bounded_json_size(payload, tokens._SMALL_JSON_MAX_BYTES) is None
    assert not calls
    actual = tokens.estimate_tokens(payload)
    assert calls == [True]
    assert actual == _legacy_token_estimate(payload)
    assert calls == [True, True]


@pytest.mark.parametrize("large", [False, True])
@pytest.mark.parametrize("json_failure", [False, True])
def test_json_failure_still_precedes_utf8_failure_in_both_encoding_paths(large, json_failure):
    from agent_py_agent.agent.memory_archive import tokens

    payload = {"a": "\ud800"}
    if json_failure:
        payload["b"] = {1: "integer", "key": "string"}
    if large:
        payload["padding"] = "x" * (tokens._SMALL_JSON_MAX_BYTES + 1)
    if json_failure:
        assert tokens.estimate_tokens(payload) == _legacy_token_estimate(payload)
    else:
        with pytest.raises(UnicodeEncodeError):
            tokens.estimate_tokens(payload)


# LLM: estcache2 固定对拍集：50+ 个刁钻形状（float 特例、混合键、非 BMP、嵌套、空容器、长串），
#   钉住"缓存版与原口径逐位一致"在类型边界上不回归；孤立 surrogate 不在参数化里（pytest id 编码
#   受限），由 test_json_failure_still_precedes_utf8_failure_in_both_encoding_paths 覆盖。
_TRICKY_SHAPES = [
    # float 特例：-0.0/NaN/Inf/极值与精度边界
    -0.0, 0.0, float("nan"), float("inf"), float("-inf"), 5e-324,
    1.7976931348623157e308, 1.5, -1.25, 1e-10,
    # 标量、布尔与大小整数
    True, False, None, 0, 1, -1, -2, 10**70, -10**70, 2**63,
    # 字符串边界：空串、转义、控制符、非 BMP、长串
    "", "a", '"\\\n\t\r', "\x00\x01\x02\x1f", "中文🪴🌱", "mixed 文本",
    "x" * 5000,
    # 空与浅容器
    [], {}, (), [[]], [{}], {"a": []}, {"a": {}}, [(), {}],
    # 非 str 键（原逻辑路径）
    {1: "x"}, {None: 1}, {True: 1}, {-1.25: "f"}, {"a": 1, 2: "b"},
    # 嵌套
    [[[[["deep"]]]]], {"a": {"b": {"c": [1, 2, {"d": None}]}}},
    [1, "a", None, True, 1.5], {"m": [1, "a", None, True, 1.5, {"n": []}]},
    # 重复与同内容
    [{"v": "same"}, {"v": "same"}], {"x": [1, 1, 1], "y": (2, 2)},
    # 长容器
    list(range(50)), {f"k{i}": i for i in range(30)},
    # 转义与标点
    {"k": "值 with \"quotes\" and \\slash"}, ["a:b", "c,d"], ["[", "]", "{", "}"],
    # 浮点键/值混合
    {1.5: [0.1, 0.2]}, [1e300, -1e300],
]


# LLM: estcache 契约：合成缓存必须与逐段编码逐位一致（冷/热都相等）、命中后不再编码、内容变化
#   必须失效、上限按 LRU 淘汰；随机结构用固定种子保证可复现。清缓存保证用例间确定性。
class TestComposedLengthCache:
    """缓存版估算与原口径的等价性与缓存行为。"""

    @pytest.fixture(autouse=True)
    def _isolate_length_cache(self):
        from agent_py_agent.agent.memory_archive import tokens

        tokens._ITEM_LENGTH_CACHE.clear()
        yield
        tokens._ITEM_LENGTH_CACHE.clear()

    @staticmethod
    def _legacy(payload):
        from agent_py_agent.agent.memory_archive import tokens

        return tokens._tokens_from_lengths(*tokens._payload_lengths(payload), payload)

    def _assert_matches_legacy(self, payload):
        from agent_py_agent.agent.memory_archive.tokens import estimate_tokens

        assert estimate_tokens(payload) == self._legacy(payload)

    def test_mixed_message_shapes_match_legacy_cold_and_warm(self):
        body = "工具结果内容与中文说明" * 60
        messages = [
            {"role": "user", "content": "第一问"},
            {"role": "assistant", "content": "", "tool_calls": [
                {"id": "call_1", "type": "function",
                 "function": {"name": "read_file", "arguments": '{"path": "a.py"}'}},
            ]},
            {"role": "tool", "tool_call_id": "call_1", "content": body},
            {"role": "assistant", "content": "🪴非BMP🧪" * 40},
            {"role": "user", "content": [
                {"type": "text", "text": "看这张图"},
                {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}},
            ]},
            {"role": "tool", "tool_call_id": "call_9", "content": "x" * 600_000},
        ]
        payload = {
            "system_instruction": "系统提示" * 100,
            "prompt_adjunct": "提示附件🪴" * 50,
            "messages": messages,
            "tools": [{"type": "function", "function": {"name": "read_file"}}],
        }
        for shape in (messages, payload, [], {}, (1, "a", None)):
            self._assert_matches_legacy(shape)  # 冷
            self._assert_matches_legacy(shape)  # 热（命中缓存）

    def test_random_structures_match_legacy(self):
        import random

        rng = random.Random(20261005)

        def rand_value(depth):
            if depth > 3:
                return rng.choice([rng.randint(-10**6, 10**6), rng.random(), "字" * rng.randint(0, 30),
                                   True, False, None, "🪴"])
            kind = rng.randint(0, 7)
            if kind <= 2:
                return rng.choice([rng.randint(-10**6, 10**6), rng.random(), "文" * rng.randint(0, 50),
                                   True, None, float(rng.randint(-5, 5)), "🪴🌱"])
            if kind == 3:
                return [rand_value(depth + 1) for _ in range(rng.randint(0, 5))]
            if kind <= 5:
                return {f"k{rng.randint(0, 9)}": rand_value(depth + 1) for _ in range(rng.randint(0, 5))}
            return (rand_value(depth + 1), rand_value(depth + 1))

        for _ in range(200):
            self._assert_matches_legacy(rand_value(0))

    def test_repeated_estimate_hits_cache_without_reencoding(self, monkeypatch):
        from agent_py_agent.agent.memory_archive import tokens

        messages = [
            {"role": "tool", "tool_call_id": f"call-{index}", "content": "结果" * 60}
            for index in range(50)
        ]
        calls = []
        original = tokens._encode_element_lengths

        def counting_encode(item):
            calls.append(1)
            return original(item)

        monkeypatch.setattr(tokens, "_encode_element_lengths", counting_encode)
        first = tokens.estimate_tokens(messages)
        assert calls, "冷缓存必须实际编码"
        calls.clear()
        assert tokens.estimate_tokens(messages) == first
        assert calls == [], "同对象重复估算必须全部命中、零编码"
        fresh = [dict(message) for message in messages]
        calls.clear()
        assert tokens.estimate_tokens(fresh) == first
        assert calls == [], "内容相同的新对象也必须命中（指纹按内容）"

    def test_mutated_message_invalidates_cached_lengths(self):
        from agent_py_agent.agent.memory_archive.tokens import estimate_tokens

        message = {"role": "tool", "content": "原始内容" * 20}
        messages = [message]
        first = estimate_tokens(messages)
        message["content"] = "修改后的内容明显更长" * 20
        second = estimate_tokens(messages)
        assert second != first
        assert second == self._legacy(messages)

    def test_cache_eviction_is_bounded_and_lru(self, monkeypatch):
        from agent_py_agent.agent.memory_archive import tokens

        monkeypatch.setattr(tokens, "_ITEM_LENGTH_CACHE_MAX_ENTRY_COUNT", 2)
        first = {"v": "A" * 50}
        second = {"v": "B" * 50}
        third = {"v": "C" * 50}
        tokens.estimate_tokens([first, second])
        tokens.estimate_tokens([first])  # 访问 A，刷新 LRU
        tokens.estimate_tokens([third])  # 插入 C，应淘汰最久未用的 B
        assert len(tokens._ITEM_LENGTH_CACHE) <= 2
        key_first = tokens._item_length_fingerprint(first)
        key_second = tokens._item_length_fingerprint(second)
        assert key_first in tokens._ITEM_LENGTH_CACHE
        assert key_second not in tokens._ITEM_LENGTH_CACHE
        # 淘汰后重算仍与旧口径一致
        assert tokens.estimate_tokens([first, second, third]) == self._legacy([first, second, third])

    @pytest.mark.parametrize("payload", _TRICKY_SHAPES)
    def test_tricky_shapes_match_legacy(self, payload):
        self._assert_matches_legacy(payload)

    def test_estimate_cache_memory_stays_below_share_of_json(self):
        """estcache2：估算缓存有可测上界——1200 条 2KB 消息估算后留存 < 整段 JSON 的 10%。"""
        import gc
        import tracemalloc

        from agent_py_agent.agent.memory_archive import tokens

        messages = [
            {"role": "user", "content": [{"type": "text", "text": f"行{i}:" + "x" * 2000}]}
            for i in range(1200)
        ]
        whole_json_bytes = len(json.dumps(messages, ensure_ascii=False).encode("utf-8"))
        tokens._ITEM_LENGTH_CACHE.clear()
        gc.collect()
        tracemalloc.start()
        try:
            tokens.estimate_tokens(messages)
            gc.collect()
            current, _peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
        assert current < whole_json_bytes // 10, (current, whole_json_bytes)
