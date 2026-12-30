from __future__ import annotations

import io
import json
import os
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.conversation import display_archive as archive
from agent_py_agent.agent.conversation.display_archive import (
    DISPLAY_PAGE_CHARS,
    DISPLAY_PAGE_ROWS_COUNT,
    DisplayArchiveError,
    archive_display_rows,
    read_display_archive_page,
)
from agent_py_agent.agent.conversation.store import ConversationStore
from agent_py_agent.agent.gateway_parts import display_archive_service
from agent_py_agent.agent.gateway_parts.client_credentials import GatewayClientCredentials
from agent_py_agent.agent.gateway_parts.control_service import GatewayControlScope
from agent_py_agent.agent.gateway_parts.display_archive_service import read_gateway_display_page
from agent_py_agent.agent.user_space.home_layout import home_paths


# LLM: Helpers construct real owner-scoped canonical stores only under pytest temporary roots.
# 函数用途: 生成测试专用会话和存储，不加载模型或访问真实用户资料。
def _owner(root, *, session="session", user="user"):
    store = ConversationStore(root)
    thread = store.threads.get_or_create({
        "canonical_user_id": user, "channel": "chat",
        "channel_conversation_id": session, "channel_user_id": user,
    })
    return SimpleNamespace(conversation_store=store, home_paths=home_paths(root / "agent-home")), thread


def test_pages_reconstruct_all_long_unicode_rows_and_keep_snapshots(tmp_path):
    agent, thread = _owner(tmp_path)
    rows = [{"kind": "add", "text": "中🙂e\u0301\t " * 4500},
            {"kind": "remove", "text": ""},
            *({"kind": "text", "text": f"第{index}行\n原样"} for index in range(750))]
    expected = [dict(row) for row in rows]
    ref = archive_display_rows(agent, thread_id=thread.thread_id, rows=rows)
    rows[0]["text"] = "业务文件稍后已被改写"
    restored = ["" for _ in expected]
    assert ref["row_count"] == len(expected)
    assert ref["page_count"] >= 5
    for index in range(ref["page_count"]):
        page = read_display_archive_page(agent.conversation_store, ref, index)
        assert len(page["rows"]) <= DISPLAY_PAGE_ROWS_COUNT
        assert sum(len(row["text"]) for row in page["rows"]) <= DISPLAY_PAGE_CHARS
        assert page["has_next"] == (index + 1 < ref["page_count"])
        for row in page["rows"]:
            restored[row["row_index"]] += row["text"]
            assert row["kind"] == expected[row["row_index"]]["kind"]
    assert restored == [row["text"] for row in expected]
    assert ref["char_count"] == sum(map(len, restored))
    assert "path" not in ref


@pytest.mark.parametrize("page", [-1, True, "0", 10000, None])
def test_invalid_page_is_rejected(tmp_path, page):
    agent, thread = _owner(tmp_path)
    ref = archive_display_rows(agent, thread_id=thread.thread_id, rows=[{"text": "x"}])
    with pytest.raises(DisplayArchiveError, match="页码"):
        read_display_archive_page(agent.conversation_store, ref, page)


@pytest.mark.parametrize("patch", [
    {"archive_id": "../secret"}, {"thread_id": "../../another"}, {"path": "/etc/passwd"},
    {"schema": "unknown"}, {"archive_id": 0},
])
def test_path_like_and_unknown_refs_rejected_before_owner_lookup(tmp_path, monkeypatch, patch):
    agent, thread = _owner(tmp_path)
    ref = archive_display_rows(agent, thread_id=thread.thread_id, rows=[])
    monkeypatch.setattr(display_archive_service, "resolve_gateway_scope_agent", lambda *_: pytest.fail("owner lookup"))
    with pytest.raises(DisplayArchiveError) as error:
        read_gateway_display_page(agent, scope=GatewayControlScope("user", "chat", "session"),
                                  reference={**ref, **patch}, page_index=0)
    assert error.value.code == "DISPLAY_REF_INVALID"


def test_scope_accepts_own_root_and_descendants_not_other_sessions_or_owners(tmp_path, monkeypatch):
    agent, thread = _owner(tmp_path / "owner-a")
    other, other_thread = _owner(tmp_path / "owner-b")
    second = agent.conversation_store.threads.get_or_create({
        "canonical_user_id": "user", "channel": "chat", "channel_user_id": "user",
        "channel_conversation_id": "different-session",
    })
    child = agent.conversation_store.threads.ensure_agent({
        "thread_id": "agent-child", "agent_run_id": "run-child", "canonical_user_id": "user",
        "parent_agent_thread_id": thread.thread_id, "root_agent_thread_id": thread.thread_id,
    })
    root_ref, child_ref, different_ref = [
        archive_display_rows(agent, thread_id=value.thread_id, rows=[{"text": value.thread_id}])
        for value in (thread, child, second)
    ]
    foreign_ref = archive_display_rows(other, thread_id=other_thread.thread_id, rows=[{"text": "private"}])
    monkeypatch.setattr(display_archive_service, "resolve_gateway_scope_agent", lambda *_: agent)
    scope = GatewayControlScope("user", "chat", "session")
    for ref in (root_ref, child_ref):
        assert read_gateway_display_page(object(), scope=scope, reference=ref, page_index=0)["ok"]
    for ref in (different_ref, foreign_ref):
        with pytest.raises(DisplayArchiveError) as error:
            read_gateway_display_page(object(), scope=scope, reference=ref, page_index=0)
        assert error.value.code == "DISPLAY_SCOPE_DENIED"
    # A stolen valid id cannot select another owner's directory even when the attacker changes thread_id.
    with pytest.raises(DisplayArchiveError) as error:
        read_gateway_display_page(object(), scope=scope, reference={**foreign_ref, "thread_id": thread.thread_id}, page_index=0)
    assert error.value.code == "DISPLAY_ARCHIVE_INVALID"


def test_disk_counts_are_authoritative_and_missing_archive_is_explicit(tmp_path):
    agent, thread = _owner(tmp_path)
    ref = archive_display_rows(agent, thread_id=thread.thread_id, rows=[])
    page = read_display_archive_page(agent.conversation_store, {**ref, "page_count": 10**8}, 0)
    assert page["page_count"] == 1
    with pytest.raises(DisplayArchiveError):
        read_display_archive_page(agent.conversation_store, {**ref, "archive_id": "0" * 32}, 0)
    assert not list(tmp_path.rglob("*.jsonl")), "display must not enter model/message ledgers"


@pytest.mark.parametrize("level", ["root", "directory", "file"])
def test_symlink_archive_paths_are_rejected(tmp_path, level):
    agent, thread = _owner(tmp_path / "owners/local/main/conversations")
    ref = archive_display_rows(agent, thread_id=thread.thread_id, rows=[{"text": "x"}])
    root = agent.conversation_store.storage.root
    directory = root / "display_days"
    path = {"root": root, "directory": directory, "file": next(directory.iterdir())}[level]
    moved = tmp_path / f"moved-{level}"
    path.rename(moved)
    path.symlink_to(moved, target_is_directory=level != "file")
    with pytest.raises(DisplayArchiveError):
        read_display_archive_page(agent.conversation_store, ref, 0)


def test_corrupt_oversized_or_invalid_page_is_rejected(tmp_path):
    agent, thread = _owner(tmp_path)
    ref = archive_display_rows(agent, thread_id=thread.thread_id, rows=[])
    path, = (tmp_path / "display_days").iterdir()
    for value in ("x" * 300000, json.dumps({"rows": [{"text": "x"}]})):
        path.write_text(value)
        with pytest.raises(DisplayArchiveError):
            read_display_archive_page(agent.conversation_store, ref, 0)


def test_client_requests_page_via_canonical_gateway_identity(tmp_path, monkeypatch):
    from agent_py_agent.cli.chat_client_context import GatewayChatClientAgent

    client = GatewayChatClientAgent(SimpleNamespace(), SimpleNamespace(), tmp_path, [], SimpleNamespace())
    captured = []
    monkeypatch.setattr(client, "post_gateway_json", lambda path, body, **options: (captured.append((path, body, options)) or (200, {"ok": True})))
    ref = {"schema": "display_archive_ref.v1", "archive_id": "a" * 32, "thread_id": "thread"}
    assert client.request_display_page(session_id="session", reference=ref, page_index=4) == {"ok": True}
    assert captured == [("/client/display-page", {"conversation_id": "session", "reference": ref, "page_index": 4}, {"timeout": 10.0})]


def test_http_route_reads_page_without_model_or_prompt_submission(tmp_path, monkeypatch):
    import socket
    import urllib.request

    from agent_py_agent.agent.gateway_parts.http_service import (
        GatewayHTTPServer,
        GatewayHTTPServerParams,
    )
    from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root

    agent, thread = _owner(tmp_path / "store", user="local-agent")
    ref = archive_display_rows(agent, thread_id=thread.thread_id, rows=[{"kind": "add", "text": "真实显示页"}])
    monkeypatch.setattr(display_archive_service, "resolve_gateway_scope_agent", lambda *_: agent)
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    server = GatewayHTTPServer(port, gateway_paths_from_root(tmp_path / "gateway"), params=GatewayHTTPServerParams(agent=agent))
    server.start()
    try:
        data = {"user_id": "local-agent", "channel": "chat", "conversation_id": "session", "reference": ref, "page_index": 0}
        request = urllib.request.Request(f"http://127.0.0.1:{port}/client/display-page",
                                         data=json.dumps(data).encode(), headers={"Content-Type": "application/json",
                                         **GatewayClientCredentials(agent.home_paths.root).headers(),
                                         "X-User-Id": "local-agent", "X-Channel": "chat"})
        with urllib.request.urlopen(request, timeout=3) as response:
            result = json.loads(response.read())
        assert result["ok"] and result["rows"][0]["text"] == "真实显示页"
    finally:
        server.stop()


def _file_calls(action):
    import sys
    calls = []
    previous = sys.getprofile()

    def record(frame, event, fn):
        if event == "c_call" and (fn.__module__ in ("posix", "nt", "fcntl") and fn.__name__ in {"open", "close", "read", "write", "pread", "lseek", "fcntl",
                "readlink", "mkdir", "stat", "lstat", "fstat", "scandir", "listdir", "fsync", "unlink", "rmdir"}
                or fn.__name__ in ("write", "read", "__exit__") and type(fn.__self__).__name__ in ("TextIOWrapper", "BufferedReader")):
            calls.append(fn.__name__)

    sys.setprofile(record)
    try:
        return action(), calls
    finally:
        sys.setprofile(previous)


@pytest.mark.parametrize("owner", ["local/main", "providers/feishu/users/synthetic"])
def test_short_output_file_calls(tmp_path, owner):
    root = tmp_path / "owners" / owner / "conversations"
    root.mkdir(parents=True)
    # 单独计归档开销，会话身份查验不计入展示副本的文件调用。
    store = SimpleNamespace(storage=SimpleNamespace(root=root), threads=SimpleNamespace(load=lambda _: True))
    agent = SimpleNamespace(conversation_store=store)

    def write():
        return archive_display_rows(agent, thread_id="thread", rows=[{"text": "短输出"}])

    counts = []
    for index in range(10001):
        if index in (10, 100, 10000):
            ref, calls = _file_calls(write)
            print(owner, index, len(calls), calls)
            counts.append(len(calls))
            assert read_display_archive_page(store, ref, 0)["rows"][0]["text"] == "短输出"
        else:
            write()
    assert len(set(counts)) == 1 and counts[0] <= 9


def _append_batch(root, gate, worker, output=None):
    store = SimpleNamespace(storage=SimpleNamespace(root=root), threads=SimpleNamespace(load=lambda _: True))
    agent = SimpleNamespace(conversation_store=store)
    gate.wait(timeout=60)
    refs = [archive_display_rows(agent, thread_id="shared", rows=[{"text": f"{worker}-{i}界" * 3000}])
            for i in range(32)]
    if output is not None:
        output.send(refs)
    return refs


def test_append_offsets_across_threads_and_processes(tmp_path):
    import multiprocessing
    from concurrent.futures import ThreadPoolExecutor

    root = tmp_path / "owners/providers/feishu/users/test/conversations"
    root.mkdir(parents=True)
    ctx = multiprocessing.get_context("spawn")
    gate = ctx.Barrier(10)
    receiver, sender = ctx.Pipe(False)
    process = ctx.Process(target=_append_batch, args=(root, gate, 9, sender))
    process.start()
    sender.close()
    try:
        with ThreadPoolExecutor(8) as pool:
            jobs = [pool.submit(_append_batch, root, gate, i) for i in range(8)]
            local = _append_batch(root, gate, 8)
            batches = [job.result() for job in jobs] + [local, receiver.recv()]
    finally:
        receiver.close()
        process.join(60)
    assert process.exitcode == 0
    store = SimpleNamespace(storage=SimpleNamespace(root=root))
    for worker, refs in enumerate(batches):
        for i, ref in enumerate(refs):
            pages = [read_display_archive_page(store, ref, p) for p in range(ref["page_count"])]
            assert all(page["reference"] == ref for page in pages)
            assert "".join(row["text"] for page in pages for row in page["rows"]) == f"{worker}-{i}界" * 3000


def test_day_boundaries_and_long_read(tmp_path, monkeypatch):
    agent, thread = _owner(tmp_path)
    now = 20000 * 86400 - 0.01
    monkeypatch.setattr(archive, "time", lambda: now)
    first = archive_display_rows(agent, thread_id=thread.thread_id, rows=[])
    now += 0.01
    large = archive_display_rows(agent, thread_id=thread.thread_id, rows=({"text": str(i).zfill(12000)} for i in range(3000)))
    root = tmp_path / "display_days"
    assert {p.name for p in root.iterdir()} == {"2024-10-03.pages", "2024-10-04.pages"}
    assert root.stat().st_mode & 0o777 == 0o700
    assert all(p.stat().st_mode & 0o777 == 0o600 for p in root.iterdir())
    assert large["page_count"] == 3000 and large["archive_id"][:4] == "4e20"
    reads = []

    class Counted(io.FileIO):
        def read(self, size=-1):
            reads.append(len(data := super().read(size)))
            return data

    with monkeypatch.context() as patch:
        patch.setattr(archive.os, "fdopen", lambda fd, *_args, **_kwargs: Counted(fd, "rb"))
        page = read_display_archive_page(agent.conversation_store, large, 2999)
    # 整份 36 MB，翻最后一页只读页长表和这一页。
    assert len(reads) == 2 and sum(reads) < 100_000 and page["rows"][-1]["text"].endswith("2999")
    with monkeypatch.context() as patch:
        patch.setattr(archive, "open_private_regular", lambda _path: (_ for _ in ()).throw(OSError(5, "磁盘读不出")))
        with pytest.raises(DisplayArchiveError) as caught:
            read_display_archive_page(agent.conversation_store, large, 0)
    assert caught.value.code == "DISPLAY_ARCHIVE_UNAVAILABLE"
    path = root / "2024-10-03.pages"
    path.unlink()
    for delta, code in ((13, "DISPLAY_ARCHIVE_UNAVAILABLE"), (1, "DISPLAY_ARCHIVE_EXPIRED")):
        now += delta * 86400
        with pytest.raises(DisplayArchiveError) as caught:
            read_display_archive_page(agent.conversation_store, first, 0)
        assert caught.value.code == code


def test_short_write_truncation_and_invalid_location(tmp_path, monkeypatch):
    agent, thread = _owner(tmp_path)
    write = os.write
    with monkeypatch.context() as patch:
        patch.setattr(os, "write", lambda fd, data: write(fd, data[:10]))
        with pytest.raises(OSError, match="不完整"):
            archive_display_rows(agent, thread_id=thread.thread_id, rows=[])
    ref = archive_display_rows(agent, thread_id=thread.thread_id, rows=[{"text": "甲" * 50000}])
    store, key = agent.conversation_store, ref["archive_id"]
    assert int(key[13:24], 16) == 10 and read_display_archive_page(store, ref, 0)["reference"] == ref
    wrong = key[:-1] + ("1" if key[-1] == "0" else "0")
    for patch in ({"thread_id": "other"}, {"archive_id": wrong}, {"archive_id": key[:13] + "f" * 11 + key[24:]},
                  {"archive_id": key[:4] + "ffffffff" + key[12:]}):
        with pytest.raises(DisplayArchiveError, match="损坏"):
            read_display_archive_page(store, {**ref, **patch}, 0)
    path, = (tmp_path / "display_days").iterdir()
    os.truncate(path, path.stat().st_size // 2)
    with pytest.raises(DisplayArchiveError, match="损坏"):
        read_display_archive_page(store, ref, 0)


def test_header_read_limit_and_page_validation(tmp_path):
    agent, thread = _owner(tmp_path)
    store = agent.conversation_store
    ref = archive_display_rows(agent, thread_id=thread.thread_id, rows=[{"text": "行"}])
    path, = (tmp_path / "display_days").iterdir()
    header, page = path.read_bytes().splitlines(keepends=True)
    for count, damage in ((25000, False), (25000, True), (360000, False)):
        head = dict(json.loads(header), page_count=count, page_bytes=[len(page)] * count)
        line = page.replace(b'"part_count":1', b'"part_count":0') if damage else page
        raw = archive._line(head) + line * count
        path.write_bytes(raw)
        key = ref["archive_id"]
        expanded = dict(ref, page_count=count, archive_id=key[:4] + f"{len(raw):08x}" + key[12:])
        if damage or count == 360000:
            with pytest.raises(DisplayArchiveError, match="损坏"):
                read_display_archive_page(store, expanded, count - 1)
        else:
            assert read_display_archive_page(store, expanded, count - 1)["reference"] == expanded


@pytest.mark.parametrize("owner", ["local/main", "providers/feishu/users/synthetic"])
def test_day_reader_releases_descriptor_when_fdopen_fails(tmp_path, monkeypatch, owner):
    import errno

    root = tmp_path / "owners" / owner
    agent, thread = _owner(root / ("conversations" if owner == "local/main" else "workspace/runtime/workspaces/scope/conversations"))
    ref = archive_display_rows(agent, thread_id=thread.thread_id, rows=[{"text": "原文"}])
    captured = []

    def fail(fd, mode, *, buffering):
        captured.append(fd)
        raise OSError(errno.EIO, "无法接管展示页")

    with monkeypatch.context() as patch:
        patch.setattr(archive.os, "fdopen", fail)
        with pytest.raises(DisplayArchiveError) as caught:
            read_display_archive_page(agent.conversation_store, ref, 0)
    assert caught.value.code == "DISPLAY_ARCHIVE_UNAVAILABLE"
    fd, = captured
    try:
        os.fstat(fd)
    except OSError as exc:
        assert exc.errno == errno.EBADF
    else:
        os.close(fd)
        pytest.fail("展示页打开失败后仍持有文件描述符")
    assert read_display_archive_page(agent.conversation_store, ref, 0)["rows"][0]["text"] == "原文"


def test_export_back_restores_display_pages_for_older_readers(tmp_path, monkeypatch, capsys):
    from agent_py_agent.tests import test_storage_wiring as wiring

    ctx = wiring.setup_toy(tmp_path.resolve(), monkeypatch)
    saved = []
    for owner, folder in ((wiring.LOCAL, "conversations"), (wiring.USER, "workspace/runtime/workspaces/scope/conversations")):
        root = ctx.home / "owners" / owner / folder
        agent, thread = _owner(root)
        for text in (owner, "逐页读回\n" * 7000):
            ref = archive_display_rows(agent, thread_id=thread.thread_id, rows=[{"text": text}])
            saved.append((agent.conversation_store, ref, text))
    assert wiring.main(["storage", "export-back", "--all", "--json"]) == 0, capsys.readouterr().out
    for store, ref, text in saved:
        rows = []
        for index in range(ref["page_count"]):
            manifest, page = archive._read_legacy(store, ref["archive_id"], ref["thread_id"], index)
            assert manifest == ref
            assert page == read_display_archive_page(store, ref, index)["rows"]
            rows.extend(page)
        assert "".join(row["text"] for row in rows) == text


@pytest.mark.parametrize("scoped", [False, True], ids=["tui", "feishu"])
def test_interrupted_display_handoff_can_resume(tmp_path, monkeypatch, scoped):
    from agent_py_agent.agent.common import nofollow_fs
    from agent_py_agent.tests import test_storage_wiring as wiring

    ctx = wiring.setup_toy(tmp_path.resolve(), monkeypatch)
    owner = ctx.home / "owners" / (wiring.USER if scoped else wiring.LOCAL)
    root = owner / ("workspace/runtime/workspaces/scope/conversations" if scoped else "conversations")
    agent, thread = _owner(root)
    first = archive_display_rows(agent, thread_id=thread.thread_id, rows=[{"text": "第一次"}])
    day, = (root / "display_days").glob("*.pages")
    # 短写只留半条索引，下一条记录仍有自己的偏移和引用。
    with day.open("ab") as stream:
        stream.write(b'{"schema":"display_day.v1","key":"')
    second = archive_display_rows(agent, thread_id=thread.thread_id, rows=[{"text": "新内容"}])
    before = day.read_bytes()
    dest = archive.display_archive_dir(root / "display_archives", second["archive_id"])
    command = ["storage", "export-back", "--all", "--json"]
    write = nofollow_fs.write_chunks_atomic_beneath

    class Cut(BaseException):
        pass

    def cut(base, parts, chunks, **options):
        if base.joinpath(*parts) == dest / "manifest.json":
            raise Cut
        return write(base, parts, chunks, **options)

    with monkeypatch.context() as patch, pytest.raises(Cut):
        patch.setattr(nofollow_fs, "write_chunks_atomic_beneath", cut)
        wiring.main(command)
    assert (dest / "0.json").is_file() and not (dest / "manifest.json").exists()
    store = agent.conversation_store
    published = archive.display_archive_dir(root / "display_archives", first["archive_id"]) / "manifest.json"
    identity = published.stat().st_ino
    assert archive._read_legacy(store, first["archive_id"], thread.thread_id, 0)[1][0]["text"] == "第一次"
    assert wiring.main(command) == 0
    assert published.stat().st_ino == identity and day.read_bytes() == before
    assert archive._read_legacy(store, second["archive_id"], thread.thread_id, 0)[1][0]["text"] == "新内容"
