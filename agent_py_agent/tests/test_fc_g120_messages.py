"""合成的同线程历史：记录实际清单调用和 JSONL 读取字节，保留原行、游标及错误。"""
import time
from contextlib import contextmanager
from io import BytesIO
from unittest.mock import call, patch

import pytest

from agent_py_agent.agent.common.cache_freshness import CACHE_TRUST_AGE_SECONDS
from agent_py_agent.agent.conversation import history_page, message_cursor, message_scan
from agent_py_agent.agent.conversation.models import MessageLogEntry
from agent_py_agent.agent.runtime_errors import DataCorruptionError
from agent_py_agent.tests.support.curator_scan_cases import encode_row, observe_reads, settle_files


@contextmanager
def _killed_during_adoption(cutpoint: str):
    """接手旧存储时死在两处：写完行还没提交，或者已经提交、旧文件还没收走。"""
    from agent_py_agent.agent.user_space import kept_files

    def killed(*_args, **_kwargs):
        raise RuntimeError(f"killed_at_{cutpoint}")

    where = (kept_files, "_Adoption") if cutpoint == "after_import" else (kept_files.OlderFiles, "retire")
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(*where, killed)
        yield


@pytest.fixture
def transcript(tmp_path):
    path = tmp_path / "thread-120.jsonl"
    rows = [MessageLogEntry("m1", path.stem, "user", "问题"),
            MessageLogEntry("m2", path.stem, "assistant", "回答🙂")]
    raw = b"".join(encode_row(row.to_dict()) for row in rows)
    path.write_bytes(raw)
    return path, rows, raw


@pytest.mark.parametrize(("target", "start"), [("", 0), ("m1", 1)])
def test_cursor_without_tail_hint_only_reads_manifest_around_open(transcript, target, start):
    path, rows, _raw = transcript
    if target:
        settle_files([path])
        # m1 的已知位置不在 EOF；它可定位，却不能证明没有后续消息。
        assert message_cursor.read_after_rows(path, "", 8) == ([row.to_dict() for row in rows], [])
    with patch.object(message_scan, "transcript_manifest", wraps=message_scan.transcript_manifest) as reads:
        found, errors = message_cursor.read_after_rows(path, target, 8)
    assert (found, errors) == ([row.to_dict() for row in rows[start:]], [])
    assert reads.call_args_list == [call(path)]


@pytest.mark.parametrize("prime_tail_hint", [False, True])
def test_invalid_manifest_never_becomes_an_empty_tail(tmp_path, prime_tail_hint):
    path = tmp_path / "thread-120.jsonl"
    path.touch()
    if prime_tail_hint:
        settle_files([path])
        assert message_cursor.read_after_rows(path, "", 8) == ([], [])
        with patch.object(message_scan, "transcript_manifest", wraps=message_scan.transcript_manifest) as reads:
            assert message_cursor.read_after_rows(path, "", 8) == ([], [])
        reads.assert_called_once_with(path)
    path.with_suffix(".manifest.json").write_bytes(b"{broken")
    with pytest.raises(DataCorruptionError, match="canonical transcript segment manifest is invalid"):
        message_cursor.read_after_rows(path, "", 8)


def test_latest_page_reads_the_block_once(transcript, monkeypatch):
    path, rows, raw = transcript
    counts = observe_reads(monkeypatch, [path])
    page = history_page.read_conversation_history_page(path, path.stem, limit=2)
    assert (page.rows, page.before, page.after, page.errors) == (tuple(rows), 0, len(raw), ())
    # 单块样本：实际正文，加打开时和使用游标时各一次末字节核对。
    assert counts.bytes <= len(raw) + 2


def test_unterminated_tail_and_midrow_cursor(transcript):
    path, rows, raw = transcript
    with path.open("ab") as out:
        out.write(b'{"unfinished":')
    page = history_page.read_conversation_history_page(path, path.stem)
    assert (page.rows, page.before, page.after, page.errors) == (tuple(rows), 0, len(raw), ())
    bad = history_page.read_conversation_history_page(path, path.stem, before=len(raw) - 1)
    assert not bad.rows
    assert bad.errors == ({"error_code": "CLIENT_HISTORY_LOAD_FAILED", "error_type": "ValueError"},)


def test_default_page_keeps_last_complete_line_if_frozen_lf_changed(transcript):
    path, rows, raw = transcript
    # 固定“打开时完整、分页时末 LF 不在”的次序，不依赖线程时序。
    snapshot = BytesIO(raw[:-1] + b" ")
    snapshot.complete_end = snapshot.end = len(raw)
    with patch.object(history_page, "TranscriptReader", return_value=snapshot):
        page = history_page.read_conversation_history_page(path, path.stem)
    boundary = len(encode_row(rows[0].to_dict()))
    assert (page.rows, page.before, page.after, page.errors) == ((rows[0],), 0, boundary, ())


def test_single_open_append_creates_no_lock_sidecar_and_bounds_manifest_reads(tmp_path):
    from agent_py_agent.agent.conversation import ConversationStore, store_messages

    store = ConversationStore(tmp_path / "owners" / "local" / "main" / "conversations")
    thread = store.threads.get_or_create({"canonical_user_id": "u1"})
    path = store.storage.message_path(thread.thread_id)
    first = store.messages.append({"thread_id": thread.thread_id, "role": "user", "content": "第一句"})
    settle_files([path.parent, path])

    raw_opens = []
    real_os_open = store_messages.os.open

    def track_open(target, flags, *args, **kwargs):
        if str(target) == str(path):
            raw_opens.append(flags)
        return real_os_open(target, flags, *args, **kwargs)

    with patch.object(store_messages.os, "open", side_effect=track_open):
        with patch.object(message_scan, "transcript_manifest", wraps=message_scan.transcript_manifest) as manifests:
            second = store.messages.append({"thread_id": thread.thread_id, "role": "assistant", "content": "第二句"})

    assert len(raw_opens) == 1
    assert raw_opens[0] & store_messages.os.O_APPEND
    assert manifests.call_count <= 1
    assert not list(path.parent.glob("*.lock"))
    assert not list(path.parent.glob(".*.lock"))
    assert not path.with_suffix(".manifest.json").exists()
    assert [row.message_id for row in store.messages.recent(thread.thread_id, limit=10)] == [
        first.message_id,
        second.message_id,
    ]


@pytest.mark.parametrize("killed_tail", ["half_json", "complete_json_missing_lf"])
def test_mid_write_killed_tail_recovers_on_next_single_open_append(tmp_path, killed_tail):
    import json

    from agent_py_agent.agent.conversation import ConversationStore

    store = ConversationStore(tmp_path / "owners" / "providers" / "feishu" / "users" / "ou_1" / "conversations")
    thread = store.threads.get_or_create({"canonical_user_id": "ou_1"})
    path = store.storage.message_path(thread.thread_id)
    first = store.messages.append({"thread_id": thread.thread_id, "role": "user", "content": "完整首句"})
    killed_entry = MessageLogEntry("msg-killed", thread.thread_id, "assistant", "被强杀前的一句")
    encoded = json.dumps(killed_entry.to_dict(), ensure_ascii=False, sort_keys=True).encode("utf-8")
    with path.open("ab") as handle:
        handle.write(encoded[: len(encoded) // 2] if killed_tail == "half_json" else encoded)

    after = store.messages.append({"thread_id": thread.thread_id, "role": "user", "content": "恢复后新句"})
    rows, errors = store.messages.recent_report(thread.thread_id, limit=10)
    assert errors == []
    assert path.read_bytes().endswith(b"\n")
    if killed_tail == "half_json":
        assert [row.message_id for row in rows] == [first.message_id, after.message_id]
        assert len(list(path.parent.glob(f".{path.name}.torn-*"))) == 1
    else:
        assert [row.message_id for row in rows] == [first.message_id, "msg-killed", after.message_id]


def test_cross_process_o_append_preserves_every_line_without_lock_files(tmp_path):
    import subprocess
    import sys

    from agent_py_agent.agent.conversation import ConversationStore

    conv_root = tmp_path / "owners" / "local" / "main" / "conversations"
    store = ConversationStore(conv_root)
    thread = store.threads.get_or_create({"canonical_user_id": "u-mp"})
    path = store.storage.message_path(thread.thread_id)
    worker_code = (
        "import sys; from pathlib import Path; "
        "from agent_py_agent.agent.conversation import ConversationStore; "
        "from agent_py_agent.agent.user_space import kept_files; "
        "kept_files.declare_writable_process(); "
        "s = ConversationStore(Path(sys.argv[1])); tid = sys.argv[2]; tag = sys.argv[3]; "
        "[s.messages.append({'thread_id': tid, 'role': 'user', 'content': f'{tag}-{i}-' + '字'*80}) for i in range(12)]"
    )
    p1 = subprocess.Popen([sys.executable, "-c", worker_code, str(conv_root), thread.thread_id, "p1"])
    p2 = subprocess.Popen([sys.executable, "-c", worker_code, str(conv_root), thread.thread_id, "p2"])
    assert p1.wait(timeout=30) == 0
    assert p2.wait(timeout=30) == 0
    rows, errors = store.messages.recent_report(thread.thread_id, limit=0)
    assert errors == []
    assert len(rows) == 24
    assert {row.content.split("-")[0] for row in rows} == {"p1", "p2"}
    assert not list(path.parent.glob("*.lock"))
    assert not list(path.parent.glob(".*.lock"))


@pytest.mark.parametrize(
    "owner_rel",
    [
        ("owners", "local", "main"),
        ("owners", "providers", "feishu", "users", "ou_dedupe_1"),
    ],
)
def test_owner_message_dedupe_lives_in_runtime_db_without_sidecar_db(tmp_path, owner_rel):
    import sqlite3
    from contextlib import closing

    from agent_py_agent.agent.conversation import ConversationStore

    owner_root = tmp_path.joinpath(*owner_rel)
    store = ConversationStore(owner_root / "conversations")
    thread = store.threads.get_or_create({"canonical_user_id": owner_rel[-1]})
    path = store.storage.message_path(thread.thread_id)

    req = {"thread_id": thread.thread_id, "role": "assistant", "content": "幂等回复"}
    first = store.messages.append_once(req, dedupe_key="dup-key-1")
    again = store.messages.append_once(req, dedupe_key="dup-key-1")
    assert again.message_id == first.message_id
    assert not list(path.parent.glob("*.dedupe.sqlite3*"))
    assert not list(path.parent.glob(".*.dedupe.sqlite3*"))

    runtime_db = owner_root / "runtime.db"
    assert runtime_db.is_file()
    tkey = f"conversations/messages/{path.name}"
    with closing(sqlite3.connect(runtime_db)) as conn:
        dedupe_count = conn.execute(
            "SELECT COUNT(*) FROM message_dedupe WHERE transcript_key=?", (tkey,),
        ).fetchone()[0]
        state_kinds = {
            row[0]
            for row in conn.execute(
                "SELECT kind FROM message_dedupe_state WHERE transcript_key=?", (tkey,),
            ).fetchall()
        }
    assert dedupe_count == 1
    assert {"head", "hot_gen"} <= state_kinds


@pytest.mark.parametrize("cutpoint", ["after_import", "before_unlink"])
def test_legacy_dedupe_sqlite_switch_recovers_from_mid_write_kill_and_keeps_rotations(tmp_path, cutpoint):
    import hashlib
    import json
    import sqlite3
    from contextlib import closing

    from agent_py_agent.agent.conversation import ConversationStore
    from agent_py_agent.agent.user_space import kept_files

    owner_root = tmp_path / "owners" / "local" / "main"
    msg_dir = owner_root / "conversations" / "messages"
    msg_dir.mkdir(parents=True, exist_ok=True)
    hot = msg_dir / "thread-legacy.jsonl"
    entry = MessageLogEntry("m-old", "thread-legacy", "assistant", "历史消息", metadata={"dedupe_key": "k-old"})
    raw = encode_row(entry.to_dict())
    hot.write_bytes(raw)
    source = message_scan._path_generation(hot)
    legacy_db = msg_dir / ".thread-legacy.jsonl.dedupe.sqlite3"
    with closing(sqlite3.connect(legacy_db)) as conn, conn:
        conn.execute("CREATE TABLE dedupe_head (id INTEGER PRIMARY KEY, slot INTEGER NOT NULL, source TEXT NOT NULL)")
        conn.execute(
            "CREATE TABLE dedupe_rows (slot INTEGER NOT NULL, key BLOB NOT NULL, "
            "start INTEGER NOT NULL, size INTEGER NOT NULL, digest BLOB NOT NULL, PRIMARY KEY(slot,key))"
        )
        conn.execute(
            "CREATE TABLE hot_generation (id INTEGER PRIMARY KEY, token TEXT NOT NULL, "
            "origin TEXT NOT NULL, source TEXT NOT NULL, layout TEXT NOT NULL)"
        )
        conn.execute(
            "CREATE TABLE transcript_rotation_lineage ("
            "new_identity TEXT PRIMARY KEY, old_identity TEXT NOT NULL, "
            "old_source TEXT NOT NULL, new_source TEXT NOT NULL, "
            "old_token TEXT, old_origin TEXT, new_token TEXT NOT NULL, "
            "old_layout TEXT, new_layout TEXT NOT NULL)"
        )
        conn.execute("INSERT INTO dedupe_head VALUES (1, 0, ?)", (json.dumps(source),))
        conn.execute(
            "INSERT INTO dedupe_rows VALUES (0, ?, 0, ?, ?)",
            (message_scan._key_digest("k-old"), len(raw), hashlib.sha256(raw).digest()),
        )
        token = "a" * 32
        conn.execute(
            "INSERT INTO hot_generation VALUES (1, ?, '[]', ?, 'null')",
            (token, json.dumps(source)),
        )
        conn.execute(
            "INSERT INTO transcript_rotation_lineage VALUES (?,?,?,?,?,?,?,?,?)",
            ("[1,2,100,\"abc\"]", "[1,1,0,\"\"]", "[1,1,100,1,1,33152,1,1]", json.dumps(source),
             "b" * 32, "[]", token, None, "rot-1"),
        )

    kept_files.close_connections()
    with _killed_during_adoption(cutpoint), pytest.raises(RuntimeError, match=f"killed_at_{cutpoint}"):
        message_scan.ensure_owner_message_dedupe(owner_root)
    assert legacy_db.exists()

    # 模拟强杀重启后的新进程恢复：不丢跨段轮转血统、不重写历史幂等行、旧小库被清理。
    kept_files.close_connections()
    store = ConversationStore(owner_root / "conversations")
    store.threads.get_or_create({"thread_id": "thread-legacy", "canonical_user_id": "main"})
    found = store.messages.append_once(
        {"thread_id": "thread-legacy", "role": "assistant", "content": "历史消息"},
        dedupe_key="k-old",
    )
    assert found.message_id == "m-old"
    assert not legacy_db.exists()
    with closing(sqlite3.connect(owner_root / "runtime.db")) as conn:
        rot_rows = conn.execute(
            "SELECT new_identity, old_identity, new_layout FROM message_dedupe_rotations "
            "WHERE transcript_key='conversations/messages/thread-legacy.jsonl'"
        ).fetchall()
    assert rot_rows == [("[1,2,100,\"abc\"]", "[1,1,0,\"\"]", "rot-1")]


def test_cross_process_append_once_and_revision_cas_without_lock_files(tmp_path):
    import json
    import subprocess
    import sys

    from agent_py_agent.agent.conversation import ConversationStore

    owner_root = tmp_path / "owners" / "local" / "main"
    conv_root = owner_root / "conversations"
    store = ConversationStore(conv_root)
    thread = store.threads.get_or_create({"canonical_user_id": "u-cas"})
    path = store.storage.message_path(thread.thread_id)

    dedupe_worker = (
        "import json, sys; from pathlib import Path; "
        "from agent_py_agent.agent.conversation import ConversationStore; "
        "from agent_py_agent.agent.user_space import kept_files; "
        "kept_files.declare_writable_process(); "
        "s = ConversationStore(Path(sys.argv[1])); "
        "e = s.messages.append_once({'thread_id': sys.argv[2], 'role': 'assistant', 'content': '唯一回复'}, dedupe_key='shared-k'); "
        "print(e.message_id)"
    )
    p1 = subprocess.Popen([sys.executable, "-c", dedupe_worker, str(conv_root), thread.thread_id], stdout=subprocess.PIPE, text=True)
    p2 = subprocess.Popen([sys.executable, "-c", dedupe_worker, str(conv_root), thread.thread_id], stdout=subprocess.PIPE, text=True)
    out1, _ = p1.communicate(timeout=30)
    out2, _ = p2.communicate(timeout=30)
    assert p1.returncode == 0 and p2.returncode == 0
    assert out1.strip() == out2.strip()
    assert len(store.messages.recent(thread.thread_id, limit=10)) == 1

    rev = json.dumps(store.messages.history_revision(thread.thread_id))
    cas_worker = (
        "import json, sys\n"
        "from pathlib import Path\n"
        "from agent_py_agent.agent.conversation import ConversationStore\n"
        "from agent_py_agent.agent.conversation.store_messages import ConversationHistoryChanged\n"
        "from agent_py_agent.agent.user_space import kept_files\n"
        "kept_files.declare_writable_process()\n"
        "s = ConversationStore(Path(sys.argv[1]))\n"
        "rev = tuple(json.loads(sys.argv[3]))\n"
        "try:\n"
        "    s.messages.append({'thread_id': sys.argv[2], 'role': 'user', 'content': sys.argv[4]}, expected_history_revision=rev)\n"
        "    print('WON')\n"
        "except ConversationHistoryChanged:\n"
        "    print('CONFLICT')\n"
    )
    c1 = subprocess.Popen([sys.executable, "-c", cas_worker, str(conv_root), thread.thread_id, rev, "竞争者A"], stdout=subprocess.PIPE, text=True)
    c2 = subprocess.Popen([sys.executable, "-c", cas_worker, str(conv_root), thread.thread_id, rev, "竞争者B"], stdout=subprocess.PIPE, text=True)
    r1, _ = c1.communicate(timeout=30)
    r2, _ = c2.communicate(timeout=30)
    assert c1.returncode == 0 and c2.returncode == 0
    assert sorted([r1.strip(), r2.strip()]) == ["CONFLICT", "WON"]
    assert len(store.messages.recent(thread.thread_id, limit=10)) == 2
    assert not list(path.parent.glob("*.lock"))
    assert not list(path.parent.glob(".*.dedupe.sqlite3*"))


@pytest.mark.parametrize(
    "owner_rel",
    [
        ("owners", "local", "main"),
        ("owners", "providers", "feishu", "users", "ou_gw_turn_1"),
    ],
)
def test_gateway_turn_uses_runtime_db_same_tx_zero_new_sidecars_and_bounded_calls(tmp_path, owner_rel):
    import os
    import sqlite3
    from contextlib import closing
    from pathlib import Path
    from types import SimpleNamespace

    from agent_py_agent.agent.conversation import ConversationStore
    from agent_py_agent.agent.gateway_parts import request_context, request_history
    from agent_py_agent.agent.gateway_parts.history_ledger import GatewayHistoryLedger
    from agent_py_agent.agent.local_storage import LocalStore
    from agent_py_agent.tests.kept_helpers import kept_exists, kept_paths

    owner_root = tmp_path.joinpath(*owner_rel)
    conv_root = owner_root / "conversations"
    store = ConversationStore(conv_root)
    thread = store.threads.get_or_create({"canonical_user_id": owner_rel[-1]})
    local = LocalStore(owner_root / "local.db", enable_fts=False)
    agent = SimpleNamespace(conversation_store=store, local_store=local)
    path = store.storage.message_path(thread.thread_id)
    ledger = GatewayHistoryLedger(store)
    assert ledger.uses_runtime_db

    # 首轮预热建立会话文件与 runtime.db
    rev0 = store.messages.history_revision(thread.thread_id)
    ctx0 = SimpleNamespace(
        thread_id=thread.thread_id,
        history_revision=rev0,
        history_repair_progress={"legacy_complete": True, "legacy_source_stamp": None},
        learning_source=None,
    )
    assert request_history.append_gateway_conversation_message(
        agent, {"metadata": {"message_id": "m-u0"}}, ctx0,
        request_id="req-0", role="user", content="首轮提问", defer_index_pending=True,
    )
    assert request_history.append_gateway_conversation_message(
        agent, {}, ctx0, request_id="req-0", role="assistant", content="首轮回答",
    )
    # 量的是稳态：目录的变更时间改不了，只能真等它够旧；刚建的目录每次都要重新核对一眼，次数会多几次。
    time.sleep(CACHE_TRUST_AGE_SECONDS + 0.1)

    before_files = sorted(p.relative_to(owner_root) for p in owner_root.rglob("*") if p.is_file())

    # 计量稳态第二轮：准备核验 + 用户追加 + 助手追加 + 同轮产物投影
    msg_calls = []
    real_open = os.open
    real_stat = os.stat
    real_lstat = os.lstat
    tracked_prefix = str(conv_root / "messages")

    def wrap_open(target, *args, **kwargs):
        if str(target).startswith(tracked_prefix) or ".gateway-history" in str(target):
            msg_calls.append(("open", Path(target).name))
        return real_open(target, *args, **kwargs)

    def wrap_stat(target, *args, **kwargs):
        if isinstance(target, (str, os.PathLike)) and (
            str(target).startswith(tracked_prefix) or ".gateway-history" in str(target)
        ):
            msg_calls.append(("stat", Path(target).name))
        return real_stat(target, *args, **kwargs)

    def wrap_lstat(target, *args, **kwargs):
        if isinstance(target, (str, os.PathLike)) and (
            str(target).startswith(tracked_prefix) or ".gateway-history" in str(target)
        ):
            msg_calls.append(("lstat", Path(target).name))
        return real_lstat(target, *args, **kwargs)

    with (
        patch.object(os, "open", side_effect=wrap_open),
        patch.object(os, "stat", side_effect=wrap_stat),
        patch.object(os, "lstat", side_effect=wrap_lstat),
    ):
        rev1 = store.messages.history_revision(thread.thread_id)
        ctx1 = SimpleNamespace(
            thread_id=thread.thread_id,
            history_revision=rev1,
            history_repair_progress={"legacy_complete": True, "legacy_source_stamp": None},
            learning_source=None,
        )
        prep = request_history.verify_gateway_history_preparation(agent, {}, ctx1)
        assert prep["status"] == "ready"
        assert request_history.append_gateway_conversation_message(
            agent, {"metadata": {"message_id": "m-u1"}}, ctx1,
            request_id="req-1", role="user", content="第二轮提问", defer_index_pending=True,
        )
        assert request_history.append_gateway_conversation_message(
            agent,
            {},
            ctx1,
            request_id="req-1",
            role="assistant",
            content="第二轮回答",
            delivery_artifacts=[{"artifact_id": "a1", "path": "/tmp/a1.txt", "ok": True}],
        )
        # 同一轮刚核验完快照后读取近期产物投影不重开消息文件
        from agent_py_agent.agent.conversation.message_selection import select_message_snapshot

        snap = select_message_snapshot(store.messages, thread.thread_id)
        assert len(snap) == 4
        jsonl_opens_before = [item for item in msg_calls if item == ("open", path.name)]
        manifest_opens_before = len([item for item in msg_calls if item == ("open", path.with_suffix(".manifest.json").name)])
        artifacts = request_history.gateway_recent_artifacts(agent, thread.thread_id, "req-2", [])
        jsonl_opens_after = [item for item in msg_calls if item == ("open", path.name)]
        manifest_opens_after = len([item for item in msg_calls if item == ("open", path.with_suffix(".manifest.json").name)])
        assert len(artifacts) == 1
        assert jsonl_opens_after == jsonl_opens_before
        assert manifest_opens_after - manifest_opens_before <= 1

    after_files = sorted(p.relative_to(owner_root) for p in owner_root.rglob("*") if p.is_file())
    assert after_files == before_files
    assert not kept_exists(conv_root / ".gateway-history.sqlite3")
    assert not kept_paths(path.parent, "*.lock")
    assert not kept_paths(path.parent, ".*.dedupe.sqlite3*")
    assert not any(".gateway-history" in name for _, name in msg_calls)
    assert len(msg_calls) <= 28, msg_calls
    assert request_context.history_repair_status(store, thread.thread_id)["status"] == "ready"

    with closing(sqlite3.connect(owner_root / "runtime.db")) as conn:
        fact_count = conn.execute(
            "SELECT COUNT(*) FROM gateway_history_facts WHERE conv_scope='conversations' AND thread=?",
            (thread.thread_id,),
        ).fetchone()[0]
    assert fact_count == 4


def test_crash_after_jsonl_append_before_runtime_db_commit_never_loses_or_duplicates(tmp_path):
    from types import SimpleNamespace

    from agent_py_agent.agent.conversation import ConversationStore
    from agent_py_agent.agent.gateway_parts import request_history
    from agent_py_agent.agent.gateway_parts.history_ledger import GatewayHistoryLedger
    from agent_py_agent.agent.local_storage import LocalStore

    owner_root = tmp_path / "owners" / "local" / "main"
    store = ConversationStore(owner_root / "conversations")
    thread = store.threads.get_or_create({"canonical_user_id": "main"})
    agent = SimpleNamespace(
        conversation_store=store,
        local_store=LocalStore(owner_root / "local.db", enable_fts=False),
    )
    ledger = GatewayHistoryLedger(store)

    # 模拟：正文已单次 O_APPEND 写入规范 .jsonl，但在同一个 runtime.db 事务提交前进程被强杀回滚
    def crash_before_tx_commit(*_args):
        raise RuntimeError("killed_before_runtime_db_commit")

    with pytest.raises(RuntimeError, match="killed_before_runtime_db_commit"):
        store.messages.append(
            {
                "thread_id": thread.thread_id,
                "role": "user",
                "content": "只落了正文的一句",
                "channel_message_id": "cm-1",
                "metadata": {"conversation_request_id": "req-crash", "gateway_request_id": "req-crash"},
            },
            after_append_in_tx=crash_before_tx_commit,
        )

    # 规范文本文件是唯一权威：消息不能丢；重试同一请求时追平规范文件并判重，绝不写两遍
    assert len(store.messages.recent(thread.thread_id, limit=10)) == 1
    ctx = SimpleNamespace(
        thread_id=thread.thread_id,
        history_revision=None,
        history_repair_progress={},
        learning_source=None,
    )
    assert request_history.append_gateway_conversation_message(
        agent, {"metadata": {"message_id": "cm-1"}}, ctx,
        request_id="req-crash", role="user", content="只落了正文的一句",
    )
    rows = store.messages.recent(thread.thread_id, limit=10)
    assert [row.content for row in rows] == ["只落了正文的一句"]
    with ledger.read_connection() as ro_conn:
        assert ledger.matches(
            ro_conn, thread.thread_id, role="user", request_id="req-crash",
            channel_message_id="cm-1", assistant_part_id="",
        )


@pytest.mark.parametrize("cutpoint", ["after_import", "before_unlink"])
def test_gateway_history_repairs_survive_mid_switch_kill_and_export_back_to_1208(tmp_path, cutpoint):
    import json
    import sqlite3
    import subprocess
    import sys
    from contextlib import closing
    from pathlib import Path

    from agent_py_agent.agent.conversation import ConversationStore
    from agent_py_agent.agent.gateway_parts import history_ledger, request_history
    from agent_py_agent.agent.gateway_parts.history_ledger import (
        GatewayHistoryLedger,
        _prepare_history_schema,
    )
    from agent_py_agent.agent.user_space import kept_files
    from agent_py_agent.cli import prepare_runtime_db_rollback

    owner_root = tmp_path / "owners" / "providers" / "feishu" / "users" / "ou_repair_1208"
    conv_root = owner_root / "conversations"
    with kept_files.writable_process_scope(False):
        store = ConversationStore(conv_root)
        thread = store.threads.get_or_create({"canonical_user_id": "ou_repair_1208"})
        first = store.messages.append({"thread_id": thread.thread_id, "role": "user", "content": "已落盘首句"})

    # 构造旧版 .gateway-history.sqlite3，内含两条尚未写回正文的唯一证据 repairs
    legacy_ledger_path = conv_root / ".gateway-history.sqlite3"
    with closing(sqlite3.connect(legacy_ledger_path)) as conn:
        _prepare_history_schema(conn, empty_birth=True)
        with conn:
            for idx, text in enumerate(("未写回正文-1", "未写回正文-2"), start=1):
                payload = {
                    "thread_id": thread.thread_id,
                    "role": "assistant",
                    "content": text,
                    "channel": "feishu",
                    "channel_message_id": "",
                    "metadata": {
                        "conversation_request_id": f"req-rep-{idx}",
                        "gateway_request_id": f"req-rep-{idx}",
                        "assistant_part_id": "final",
                        "repair": True,
                        "gateway_repair_queued_at_ns": 1000 + idx,
                    },
                }
                conn.execute(
                    "INSERT INTO repairs(source,thread,request,final,queued,payload) VALUES(?,?,?,?,?,?)",
                    (f"rep-{idx}.json", thread.thread_id, f"req-rep-{idx}", 1, 1000 + idx, json.dumps(payload, ensure_ascii=False)),
                )

    kept_files.close_connections()
    with _killed_during_adoption(cutpoint), pytest.raises(RuntimeError, match=f"killed_at_{cutpoint}"):
        history_ledger.ensure_owner_gateway_history(owner_root)
    assert legacy_ledger_path.exists()

    # 重启恢复完成切换：两条 repairs 完整进入 runtime.db，旧 .gateway-history.sqlite3 被移除
    kept_files.close_connections()
    store = ConversationStore(conv_root)
    ledger = GatewayHistoryLedger(store)
    with ledger.read_connection() as ro_conn:
        queued = ro_conn.execute(
            "SELECT source FROM repairs WHERE thread=? ORDER BY queued,id", (thread.thread_id,),
        ).fetchall()
    assert queued == [("rep-1.json",), ("rep-2.json",)]
    assert not legacy_ledger_path.exists()

    # 执行回退导出命令，并用真实 1208 源码子进程验证能直接读取并消费导回的 repairs 写回正文！
    kept_files.close_connections()
    rc = prepare_runtime_db_rollback.main(["--owner-home", str(owner_root), "--skip-gateway", "--apply"])
    assert rc == 0
    assert legacy_ledger_path.is_file()

    rel1208 = next(
        (cand for cand in (Path("/content/w/rel1208"), Path("/private/tmp/xh/1208src")) if cand.is_dir()),
        None,
    )
    assert rel1208 is not None, "1208 source tree is required on test host"
    verify_1208 = (
        "import json, sys\n"
        "from pathlib import Path\n"
        "sys.path.insert(0, sys.argv[1])\n"
        "from agent_py_agent.agent.conversation import ConversationStore\n"
        "from agent_py_agent.agent.gateway_parts import history_ledger, request_history\n"
        "assert Path(history_ledger.__file__).resolve().is_relative_to(Path(sys.argv[1]).resolve())\n"
        "store = ConversationStore(Path(sys.argv[2]))\n"
        "tid = sys.argv[3]\n"
        "ledger = history_ledger.GatewayHistoryLedger(store)\n"
        "with ledger.connection() as conn:\n"
        "    cnt = conn.execute('SELECT COUNT(*) FROM repairs WHERE thread=?', (tid,)).fetchone()[0]\n"
        "assert cnt == 2, cnt\n"
        "errs = []\n"
        "request_history.repair_gateway_conversation_messages(store, tid, errs)\n"
        "assert not errs, errs\n"
        "rows = [r.content for r in store.messages.recent(tid, limit=10)]\n"
        "print(json.dumps(rows, ensure_ascii=False))\n"
    )
    proc = subprocess.run(
        [sys.executable, "-I", "-c", verify_1208, str(rel1208), str(conv_root), thread.thread_id],
        cwd=rel1208, capture_output=True, text=True, timeout=30,
    )
    assert proc.returncode == 0, proc.stderr
    assert json.loads(proc.stdout) == [first.content, "未写回正文-1", "未写回正文-2"]

    # 再次升级回当前版本：重新接管 1208 更新后的 .gateway-history.sqlite3 并删掉旧小库
    kept_files.declare_writable_process()
    kept_files.close_connections()
    store_reup = ConversationStore(conv_root)
    ledger_reup = GatewayHistoryLedger(store_reup)
    with ledger_reup.read_connection() as ro_conn:
        assert ledger_reup.matches(
            ro_conn, thread.thread_id, role="assistant", request_id="req-rep-2",
            channel_message_id="", assistant_part_id="final",
        )
    assert not legacy_ledger_path.exists()
    assert [r.content for r in store_reup.messages.recent(thread.thread_id, limit=10)] == [
        first.content, "未写回正文-1", "未写回正文-2",
    ]
