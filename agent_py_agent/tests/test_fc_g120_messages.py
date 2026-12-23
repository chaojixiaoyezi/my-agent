"""合成的同线程历史：记录实际清单调用和 JSONL 读取字节，保留原行、游标及错误。"""
from io import BytesIO
from unittest.mock import call, patch

import pytest

from agent_py_agent.agent.conversation import history_page, message_cursor, message_scan
from agent_py_agent.agent.conversation.models import MessageLogEntry
from agent_py_agent.agent.runtime_errors import DataCorruptionError
from agent_py_agent.tests.support.curator_scan_cases import encode_row, observe_reads, settle_files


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

    def simulate_kill(stage: str) -> None:
        if stage == cutpoint:
            raise RuntimeError(f"killed_at_{stage}")

    kept_files.close_connections()
    with pytest.raises(RuntimeError, match=f"killed_at_{cutpoint}"):
        message_scan.switch_owner_message_dedupe(owner_root, crash_hook=simulate_kill)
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
