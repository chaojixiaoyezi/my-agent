"""Independent SA-8 storage contracts. No gateway, adapter, provider or installer is started.

Fixtures describe ordinary owners and separate on-disk states. In particular no test installs a
stop proof, raises the storage generation, patches a drain predicate, or supplies a release date.
"""

from __future__ import annotations

import errno
import hashlib
import json
import os
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path

import pytest

from agent_py_agent.agent.gateway_parts import owner_retention
from agent_py_agent.agent.gateway_parts import runtime_file_retention as seg
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.gateway_parts.progress_reader import (
    open_request_progress,
    read_request_progress_lines,
)
from agent_py_agent.agent.gateway_parts.request_event_routes import RequestReplayReader
from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.agent.user_space.fr_export_old import FrozenReaders
from agent_py_agent.cli.gateway_loops import owner_storage_activated_at
from agent_py_agent.cli.kept_export import export_gateway
from agent_py_agent.tests.helper_reviewed_git_source import has_local_review_commit

PRE = "ffdbb38402178abfbf07f523db04e5ed55a1b181"
REVIEWED = "b75f446744fcae4f5012098cddb20fa04ce0d8e6"
R1208 = "155d6e71a514093a82a6c9c988487b53176a606f"
R1117 = "3db9d1300851c18e5ef0d3d45e9e5d9f801b3d1c"
DAY = 86400
BODY = (
    '{"kind":"assistant_text_delta","text":"first"}\n'
    '{"kind":"assistant_text_delta","text":"第二行"}\n'
    '{"kind":"assistant_final","text":"last"}\n'
).encode()
OLDER = b'{"kind":"assistant_text_delta","text":"other archive"}\n'
MAX_VOLUME = 50 * 1024 * 1024
CHANNELS = ("local", "feishu")
# Cold historical imports share this fixed watchdog. A slow host may finish; a stuck child still fails.
_CHILD_TIMEOUT_SECONDS = 600


@pytest.fixture(scope="module")
def frozen():
    if not (Path(__file__).resolve().parents[2] / ".git").exists():
        pytest.skip("Reader sources require local pinned Git objects; not a rollback pass.")
    with FrozenReaders() as originals:
        yield originals


def _child(frozen, revision, body, args):
    if revision is None:
        tree = Path(__file__).resolve().parents[2]
        _, isolated = frozen._tree(PRE)
        env = {**isolated, "PYTHONPATH": str(tree)}
    else:
        tree, env = frozen._tree(revision)
    # The archive helper authenticates the selected commit; the current arm uses the actual checkout.
    check = (
        "import json, sys\nfrom pathlib import Path\nimport agent_py_agent\n"
        "assert Path(agent_py_agent.__file__).resolve().parent.parent == Path.cwd().resolve()\n"
        "arg = json.load(sys.stdin)\n"
    )
    completed = subprocess.run(
        [sys.executable, "-B", "-X", "gil=0", "-c", check + body],
        cwd=tree,
        env=env,
        input=json.dumps(args),
        text=True,
        capture_output=True,
        timeout=_CHILD_TIMEOUT_SECONDS,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr[-1200:]
    return json.loads(completed.stdout.splitlines()[-1])


# The previous and current producers use their own already-supported core domain and ordinary
# file-queue admission path. Neither fixture sets a schema/stop/epoch/stamp row. Both clocks and
# the request's created_at come from the selected producer, not from a post-hoc file time.
_PREVIOUS_PRODUCER = """
import time
from agent_py_agent.agent.gateway_parts import recovery, runtime_file_retention as seg
from agent_py_agent.agent.gateway_parts.io import write_json_file_atomic
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.gateway_parts.request_client import GatewayAskParams, submit_gateway_ask
from agent_py_agent.agent.runtime_db.repository import RuntimeRepository
from agent_py_agent.agent.user_space import core_state, owner_state
from agent_py_agent.agent.user_space.home_layout import ensure_my_agent_home
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity, ensure_owner_home, home_paths_with_owner
home = ensure_my_agent_home(Path(arg['home']))
channel = arg['channel']
user = 'main' if channel == 'local' else 'ou_review_stream'
if channel == 'feishu':
    home = home_paths_with_owner(home, ensure_owner_home(home.root, OwnerIdentity.provider_user('feishu', user)))
root = Path(home.owner_home_dir)
RuntimeRepository(root / 'runtime.db', instance_id='synthetic-538')
source = root / 'data/maintenance.json'
write_json_file_atomic(source, {'maintenance_epoch': 1})
def import_core():
    ready = core_state.CoreStateMigration.eligible(root)
    assert ready is True and owner_state.activate(root, core_state.MAINTENANCE, ready=ready).state == 'imported'
if not arg.get('late_core'):
    import_core()
gw = Path(home.owner_workspace_dir) / 'runtime/services/gateway'
gw.mkdir(mode=0o700, parents=True, exist_ok=True)
paths = gateway_paths_from_root(gw)
assert not seg.compact_legacy_gateway_terminal_slice(paths, max_ms=5000, unlink_grace_seconds=7*86400)['errors']
rid, request, response = submit_gateway_ask(paths, params=GatewayAskParams(
    prompt='offline fixture', channel=channel, channel_user_id=user, canonical_user_id=user))
accepted = json.loads(request.read_bytes())
when = time.time()
failed = arg.get('failed', False)
answer = {'id':rid, 'ok':not failed, 'status':'failed' if failed else 'done', 'response':'final', 'ended_at':when}
if failed: answer.update(error='synthetic failure', error_code='WORKER_FAILURE')
folder = paths.failed if failed else paths.done
terminal = recovery._terminal_gateway_request_payload(rid, accepted, answer)
recovery._commit_gateway_terminal_request(paths, request, folder, rid, terminal)
write_json_file_atomic(response, answer)
recovery.mark_gateway_terminal_projection_complete(paths, rid, answer, settlement_pending=False)
(folder / (rid+'.chunks.jsonl')).write_bytes(arg['body'].encode())
if arg.get('late_core'):
    import_core()
print(json.dumps(dict(owner=str(root), gateway=str(gw), rid=rid, created=accepted['created_at'], ended=when)))
"""


def _produced(frozen, base, channel, revision, *, failed=False, late_core=False):
    evidence = _child(
        frozen,
        revision,
        _PREVIOUS_PRODUCER,
        dict(
            home=str(base.resolve() / "home"),
            channel=channel,
            body=BODY.decode(),
            failed=failed,
            late_core=late_core,
        ),
    )
    return gateway_paths_from_root(Path(evidence["gateway"])), evidence


@pytest.fixture(params=CHANNELS)
def incumbent(tmp_path, request, frozen):
    return _produced(frozen, tmp_path, request.param, PRE)


@pytest.fixture(params=CHANNELS)
def new_turn(tmp_path, request, frozen):
    return _produced(frozen, tmp_path, request.param, None)


def _pages(paths, after, stamp, owner):
    from agent_py_agent.agent.user_space.storage_migration import (
        legacy_segment_owner_allows_unlink,
        legacy_segment_unlink_guard,
    )

    # The fixture's real owner policy must exist and allow maintenance. Retain the same
    # non-blocking owner lock/recheck as the production component. All primary rows here are
    # native (including those written by the incumbent); they do not need a legacy-file waiver.
    assert legacy_segment_owner_allows_unlink(owner)

    def guard(packed_at):
        assert packed_at is None, "unexpected legacy primary in native fixture"
        return legacy_segment_unlink_guard(None, owner, 0)

    ambiguous = 0
    for _ in range(32):
        r = seg.compact_legacy_gateway_terminal_slice(
            paths,
            max_entries=32,
            max_ms=2000,
            unlink_grace_seconds=7 * DAY,
            now=after,
            new_stream_since=stamp,
            unlink_guard=guard,
        )
        assert not r["errors"], r["errors"]
        ambiguous += r["cohort_streams_ambiguous"]
        if r["complete"]:
            return ambiguous
    pytest.fail("terminal component did not settle within 32 pages")


def _phase(paths, rid):
    # 新版接手后，终态段位置表在网关库 gateway_state.sqlite3（gw_seg_cohort）；接手前还在旧版自己的 terminal-segments.sqlite3。
    db = kept_files.db_path_for_root(paths.root, "gateway")
    if os.path.lexists(db):
        source, table = db, "gw_seg_cohort"
    else:
        source, table = paths.receipt_archive / "terminal-segments.sqlite3", "terminal_cohort"
    with closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True)) as conn:
        return conn.execute(
            f"SELECT stream_only FROM {table} WHERE name=?", (rid + ".json",)
        ).fetchone()


# 今天的约定：旧版留下的原件由网关库接收一次，字节、大小、时间都不变，接收后原件删掉。
def _taken_over_once(path, raw, size, mtime_ns):
    assert not os.path.lexists(path), "原件还在：没有被网关库接收"
    ref = kept_files.active_ref(path)
    assert ref is not None
    with closing(
        sqlite3.connect(kept_files.db_path_for_root(ref.root, "gateway").as_uri() + "?mode=ro", uri=True)
    ) as conn:
        assert conn.execute("SELECT count(*) FROM kept_files WHERE key=?", (ref.key,)).fetchone() == (1,)
    assert kept_files.read(path) == raw
    info = kept_files.stat_file(path)
    assert (info.st_size, info.st_mtime_ns) == (size, mtime_ns)


def _members(directory, rid, raw):
    return [(directory, rid + ".chunks.jsonl", raw, None)]


def _publish(paths, members):
    rows, added = seg._publish(
        paths, members, legacy=False, now=1700000000, period="day", max_bytes=MAX_VOLUME
    )
    seg._verify_publication(paths, members, rows)
    return added


def _read(paths, rid):
    with open_request_progress(paths, rid, strict=True) as handle:
        return handle.read() if handle is not None else None


def test_post_import_incumbent_can_be_pending_without_changing_original(incumbent, tmp_path):
    paths, prior = incumbent
    rid, owner = prior["rid"], Path(prior["owner"])
    stamp = owner_storage_activated_at(owner)
    assert stamp is not None and stamp <= prior["created"]
    # 538 P1-1：首个 K0 导入界定候选，不是删除升级前实物的证明。
    loose = paths.done / (rid + ".chunks.jsonl")
    before = loose.stat()
    assert _phase(paths, rid) == (0,)
    _pages(paths, prior["ended"] + 8 * DAY, lambda: owner_storage_activated_at(owner), owner)
    assert _phase(paths, rid) == (1,)
    assert _read(paths, rid) == BODY
    _taken_over_once(loose, BODY, before.st_size, before.st_mtime_ns)
    # Independently published synthetic after-layout. Never repack/rename the incumbent's bytes.
    cold = _root(tmp_path, "local" if "local" in paths.root.parts else "feishu", "cold-reader")
    assert _publish(cold, _members("requests/done", rid, BODY)) == 1
    assert _read(cold, rid) == BODY


@pytest.mark.parametrize("channel", CHANNELS)
def test_old_request_admitted_before_first_real_import_stays_unmodified(tmp_path, frozen, channel):
    p, prior = _produced(frozen, tmp_path, channel, PRE, late_core=True)
    owner, rid = Path(prior["owner"]), prior["rid"]
    stream = p.done / (rid + ".chunks.jsonl")
    stamp, before = owner_storage_activated_at(owner), stream.stat()
    assert stamp is not None and prior["created"] < stamp
    _pages(p, prior["ended"] + 8 * DAY, lambda: owner_storage_activated_at(owner), owner)
    assert _phase(p, rid) != (1,)
    assert _read(p, rid) == BODY
    _taken_over_once(stream, BODY, before.st_size, before.st_mtime_ns)


def _root(base, channel, label):
    root = (
        base
        / label
        / ("owners/local/main" if channel == "local" else "owners/providers/feishu/users/ou_review")
    )
    root = root / "workspace/runtime/services/gateway"
    root.mkdir(mode=0o700, parents=True)
    return gateway_paths_from_root(root)


def _legacy_stream(paths, directory, rid, raw):
    relative = f"{directory}/{rid}.chunks.jsonl"
    owner_retention._publish_receipt_segment(paths, [(rid, [(relative, raw)])])
    assert owner_retention.lookup_sealed_receipt(paths, relative) == raw


@pytest.mark.parametrize("channel", CHANNELS)
def test_retirement_must_preserve_normal_reader_with_older_done_locator(tmp_path, frozen, channel):
    # Genuine current producer, failed terminal and its loose stream. The old done receipt and
    # the new failed member use the two normal archive writers; no index row is hand-written.
    hot, facts = _produced(frozen, tmp_path / "writer", channel, None, failed=True)
    rid, owner = facts["rid"], Path(facts["owner"])
    _legacy_stream(hot, "requests/done", rid, OLDER)
    before = _read(hot, rid)
    assert before == BODY
    _pages(hot, facts["ended"] + 8 * DAY, lambda: owner_storage_activated_at(owner), owner)
    selected = _phase(hot, rid) == (1,)
    # 原件可能已被接收或收走；照常的读法必须还是原来的历史，不能变成较老的 done 那份。
    assert _read(hot, rid) == before

    # Construct the native-only read layout independently. No service-stop or writer-drain fact
    # is fabricated, and we do NOT delete the source to get a positive result. Either the
    # maintenance gate leaves the item alone or the normal reader MUST keep its exact history.
    cold = _root(tmp_path, channel, "equivalent-cold-layout")
    _legacy_stream(cold, "requests/done", rid, OLDER)
    assert _publish(cold, _members("requests/failed", rid, BODY)) == 1
    assert (
        owner_retention.lookup_sealed_receipt(cold, f"requests/failed/{rid}.chunks.jsonl") == BODY
    )
    assert not selected or _read(cold, rid) == before, "selected removal changes the normal history"


@pytest.mark.parametrize(
    "kind", ["processing-loose", "other-native", "other-legacy", "second-terminal-loose",
             "same-legacy-equal", "same-native-conflict"]
)
def test_ambiguous_candidates_must_not_enter_native_retirement(new_turn, kind):
    paths, prior = new_turn
    rid, owner = prior["rid"], Path(prior["owner"])
    leaf = rid + ".chunks.jsonl"
    # Both the ordinary K0 import and this request were genuinely created by the current code.
    stamp = owner_storage_activated_at(owner)
    assert stamp is not None and stamp <= prior["created"]
    if kind in ("processing-loose", "second-terminal-loose"):
        other = paths.processing if kind == "processing-loose" else paths.failed
        other.mkdir(parents=True, exist_ok=True)
        (other / leaf).write_bytes(OLDER)
    elif kind == "other-native":
        _publish(paths, _members("requests/failed", rid, OLDER))
    elif kind == "same-legacy-equal":
        _legacy_stream(paths, "requests/done", rid, BODY)
    elif kind == "same-native-conflict":
        _publish(paths, _members("requests/done", rid, OLDER))
    else:
        _legacy_stream(paths, "requests/failed", rid, OLDER)
    ambiguous = _pages(paths, prior["ended"] + 8 * DAY, lambda: owner_storage_activated_at(owner), owner)
    assert (paths.done / leaf).read_bytes() == BODY
    assert _phase(paths, rid) != (1,), "ambiguous native stream was selected for eventual unlink"
    assert ambiguous == 1


@pytest.mark.parametrize("channel", CHANNELS)
def test_after_unlink_readback_uses_normal_order_without_moving_source(tmp_path, channel):
    from agent_py_agent.agent.user_space import kept_files

    with kept_files.writable_process_scope(False):
        from agent_py_agent.agent.gateway_parts import progress_reader

        p = _root(tmp_path, channel, "prospective")
        p.failed.mkdir(parents=True)
        rid = "check-normal-order"
        loose = p.failed / (rid + ".chunks.jsonl")
        loose.write_bytes(BODY)
        first = loose.stat()
        assert _publish(p, _members("requests/failed", rid, BODY)) == 1
        assert progress_reader.progress_matches_without_loose(p, rid, loose, BODY)
        _legacy_stream(p, "requests/done", rid, OLDER)
        assert _read(p, rid) == BODY
        assert not progress_reader.progress_matches_without_loose(p, rid, loose, BODY)
        assert first.st_ino == loose.stat().st_ino and loose.read_bytes() == BODY


@pytest.mark.parametrize("mode", ["missing", "busy"])
def test_unavailable_stamp_preserves_original_and_busy_retries(incumbent, mode):
    paths, prior = incumbent
    original = paths.done / (prior["rid"] + ".chunks.jsonl")
    first = original.stat()

    def unavailable():
        if mode == "busy":
            raise BlockingIOError(errno.EAGAIN, "synthetic transient read")
        return None

    _pages(paths, prior["ended"] + 8 * DAY, unavailable, Path(prior["owner"]))
    assert original.read_bytes() == BODY and first.st_ino == original.stat().st_ino
    if mode == "busy":
        assert _phase(paths, prior["rid"]) == (0,)


@pytest.mark.parametrize("phase", ["frame-appended", "index-committed", "frame-confirmed"])
def test_publication_interruption_keeps_source_and_retry_is_byte_exact(
    tmp_path, monkeypatch, phase
):
    rid = "publish-phases"
    paths = _root(tmp_path, "local", phase)
    paths.done.mkdir(parents=True)
    loose = paths.done / (rid + ".chunks.jsonl")
    loose.write_bytes(BODY)
    members = _members("requests/done", rid, BODY)
    symbol = "_append" if phase == "frame-appended" else "_confirm_frame"
    original = getattr(seg, symbol)

    class Interrupted(Exception):
        pass

    def stop(*args, **kwargs):
        if phase != "index-committed":
            original(*args, **kwargs)
        raise Interrupted

    with monkeypatch.context() as patch:
        patch.setattr(seg, symbol, stop)
        with pytest.raises(Interrupted):
            _publish(paths, members)
    assert loose.read_bytes() == BODY
    assert _publish(paths, members) in (0, 1)
    assert _publish(paths, members) == 0
    assert seg.lookup_gateway_terminal_segment(paths, "requests/done", loose.name) == BODY


_OLD_READER = """
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.gateway_parts.request_event_routes import RequestReplayReader
p = gateway_paths_from_root(Path(arg['gw']))
out = {}
for rid in ('new-valid','old-unmodified'):
    reader = RequestReplayReader(p,rid)
    rows, more = reader.read_page()
    tail = []
    if rows:
        nxt = RequestReplayReader(p,rid,rows[0][1])
        remaining, _ = nxt.read_page()
        tail = [text for text, _ in remaining]
        assert not nxt.reset_required
    out[rid] = [[x[0] for x in rows], tail]
print(json.dumps(out))
"""


@pytest.mark.parametrize("channel", CHANNELS)
@pytest.mark.parametrize("revision", [R1208, R1117])
def test_native_and_old_cursor_readers_across_layouts(frozen, tmp_path, channel, revision):
    p = _root(tmp_path, channel, "reader")
    p.done.mkdir(parents=True)
    (p.done / "old-unmodified.chunks.jsonl").write_bytes(OLDER)
    _publish(p, _members("requests/done", "new-valid", BODY))
    assert _read(p, "new-valid") == BODY and _read(p, "old-unmodified") == OLDER
    lines = BODY.decode().splitlines()
    assert read_request_progress_lines(p, "new-valid", 1) == (tuple(lines[1:]), len(lines))
    replay = RequestReplayReader(p, "new-valid")
    rows, _ = replay.read_page()
    tail, _ = RequestReplayReader(p, "new-valid", rows[0][1]).read_page()
    assert [v for v, _ in tail] == lines[1:]
    # 退回旧版：先把网关库里的记录和段索引写回旧文件，旧版读完再让新版接手。
    export_gateway(p.root)
    result = _child(frozen, revision, _OLD_READER, {"gw": str(p.root)})
    kept_files.close_connections(p.root, scope="gateway")
    assert result["old-unmodified"] == [OLDER.decode().splitlines(), []]
    assert result["new-valid"] == ([lines, lines[1:]] if revision == R1208 else [[], []])


@pytest.mark.parametrize("channel", CHANNELS)
def test_consumed_legacy_denial_cleanup_keeps_original_deadline_after_packing(
    tmp_path, frozen, channel
):
    from agent_py_agent.agent.contracts.tool_approval import (
        ToolApprovalDecision,
        ToolApprovalRequest,
    )
    from agent_py_agent.agent.gateway_parts import permission_bridge as permissions

    # A same-request historical *denial*. No approval is issued or waited upon, and no tool runs.
    hot, facts = _produced(frozen, tmp_path / "old-state", channel, PRE)
    rid, owner = facts["rid"], Path(facts["owner"])
    binding = dict(
        tool_name="fixture", run_id="r", operation_id="o", idempotency_key="i", args_hash="h"
    )
    req = ToolApprovalRequest(
        "permission-1",
        rid,
        "fixture",
        1,
        0,
        "fixture",
        "",
        binding,
        (
            {"id": "yes", "label": "yes", "decision": "approved"},
            {"id": "no", "label": "no", "decision": "denied"},
        ),
        requested_at=1000,
        expires_at=1060,
    )
    receipt = {
        **permissions._gateway_decision_receipt(
            req, ToolApprovalDecision("permission-1", "denied", decided_at=1040)
        ),
        "state": "consumed",
    }
    raw = json.dumps(receipt).encode()
    tail = (
        json.dumps({"kind": "permission_requested", "permission": req.to_dict()}) + "\n"
    ).encode()
    hot_target = permissions.gateway_permission_decision_path(
        hot.processing / (rid + ".chunks.jsonl"), req
    )
    hot_target.parent.mkdir(parents=True, exist_ok=True)
    hot_target.write_bytes(raw)  # historical *consumed denial*; no grant, no operation
    (hot.done / (rid + ".chunks.jsonl")).write_bytes(tail)
    assert permissions._approval_receipt_can_retire(hot_target, raw, 2000)
    _pages(hot, facts["ended"] + 8 * DAY, lambda: owner_storage_activated_at(owner), owner)
    assert (hot.done / (rid + ".chunks.jsonl")).read_bytes() == tail
    selected = _phase(hot, rid) == (1,)
    cold = _root(tmp_path, channel, "published-only")
    _publish(cold, _members("requests/done", rid, tail))
    cold_target = permissions.gateway_permission_decision_path(
        cold.processing / (rid + ".chunks.jsonl"), req
    )
    cold_target.parent.mkdir(parents=True, exist_ok=True)
    cold_target.write_bytes(raw)
    assert _read(cold, rid) == tail
    assert not selected or permissions._approval_receipt_can_retire(cold_target, raw, 2000), (
        "selected removal severs an otherwise verifiable historical expiry"
    )


@pytest.mark.parametrize("channel", ["api", "feishu"])
def test_finished_owner_read_boundary_is_independent_of_native_stream(tmp_path, frozen, channel):
    import shutil
    import time
    from types import SimpleNamespace

    from agent_py_agent.agent.auth.models import Permission, Role
    from agent_py_agent.agent.gateway_parts import http_handlers as http
    from agent_py_agent.agent.gateway_parts import recovery
    from agent_py_agent.agent.gateway_parts.io import write_json_file_atomic
    from agent_py_agent.agent.gateway_parts.request_client import supports_sealed_chunk_replay

    owner_channel = "local" if channel == "api" else channel
    p, prior = _produced(frozen, tmp_path / "normal-home", owner_channel, None)
    owner, rid = Path(prior["owner"]), "public-" + channel
    user = "main" if channel == "api" else "ou_review_stream"
    # Native POST body builder after ordinary owner authentication. A file-queue submission is
    # not that HTTP subject, so it must not be treated as the success control for this check.
    submitted = http._build_ask_request(
        http._AskRequestContext(
            {"goal": "synthetic plain task"}, "synthetic plain task", rid, user, channel
        )
    )
    assert not supports_sealed_chunk_replay(submitted)
    ended = time.time()
    answer = dict(id=rid, ok=True, status="done", response="stable answer", ended_at=ended)
    terminal = recovery._terminal_gateway_request_payload(rid, submitted, answer)
    recovery._commit_gateway_terminal_request(
        p, p.processing / (rid + ".json"), p.done, rid, terminal
    )
    write_json_file_atomic(p.responses / (rid + ".json"), answer)
    recovery.mark_gateway_terminal_projection_complete(p, rid, answer, settlement_pending=False)
    source = p.done / (rid + ".chunks.jsonl")
    source.write_bytes(BODY)
    _pages(p, ended + 8 * DAY, lambda: owner_storage_activated_at(owner), owner)
    assert source.read_bytes() == BODY
    _publish(p, _members("requests/done", rid, BODY))
    # Independent after-state omits precisely the already verified synthetic stream. The untouched
    # source proves this test cannot be mistaken for a genuine integrated stop/drain/unlink.
    target = tmp_path / "packed-only-read-layout"
    shutil.copytree(
        p.root, target, ignore=lambda parent, _: [source.name] if Path(parent) == p.done else []
    )
    access = http._ResultAccessContext(
        rid, user, Permission(Role.USER, user, [channel], False), channel
    )
    answers = []
    for state in (p, gateway_paths_from_root(target)):
        assert http._can_read_finished_request(state, access) is http._FinishedRequestAccess.ALLOWED
        sink = []
        handler = SimpleNamespace(_send_json=lambda code, payload: sink.append((code, payload)))
        assert http._send_archived_terminal_result(
            handler, SimpleNamespace(paths=state), access, include_sealed=True
        )
        assert len(sink) == 1 and sink[0][0] == 200 and sink[0][1]["status"] == "done"
        assert _read(state, rid) == BODY
        rows, _ = RequestReplayReader(state, rid).read_page()
        rest, _ = RequestReplayReader(state, rid, rows[0][1]).read_page()
        assert (len(rows), len(rest)) == (3, 2)
        changed, errors = recovery.repair_gateway_terminal_projections(
            state, agent=None, full_scan=True
        )
        assert changed == 0 and not errors
        assert not any(
            (folder / (rid + ".json")).exists() for folder in (state.processing, state.inbox)
        )
        answers.append(sink[0])
    assert answers[0] == answers[1]


_DELIVERY = """
from dataclasses import replace
from agent_py_agent.agent.adapter.delivery import GatewayReplyDeliveryStore, PendingGatewayReply
from agent_py_agent.agent.adapter.manager import _gateway_delivery_key
import time
root = Path(arg['gw']) / 'delivery'
rid = arg['rid']
store = GatewayReplyDeliveryStore(root)
rec = PendingGatewayReply(request_id=rid, channel='feishu', user_id='ou_review_stream', message_id='fixture-msg',
                          created_at=time.time(), conversation_id='synthetic-conv', channel_chat_type='p2p')
if arg['op'] == 'prepare':
    # A synthetic final delivery acknowledgement written by the ordinary local store. There is no
    # adapter or remote acknowledgement in this test; a progress stream is never used as evidence of send.
    assert store.put_if_absent(rec)[1]
    claim = store.claim(rec, owner='review-local', now=rec.created_at, ttl=60)
    key = _gateway_delivery_key(message_id=rec.message_id, request_id=rid, phase='final')
    assert claim is not None
    dispatch = {'owner':claim.claim_owner,'claim_epoch':claim.claim_epoch,'state':'dispatch-started',
                'message_sequence':'final','message_key':key,'started_at':rec.created_at,
                'completed_at':time.time(),'next_cursor':0,'payload_sha256':'a'*64}
    started = store.commit_claim(claim, replace(claim, dispatch=dispatch), owner=claim.claim_owner,
                                 epoch=claim.claim_epoch, release=False)
    assert started is not None
    assert store.mark_terminal_claimed(started, owner=claim.claim_owner, epoch=claim.claim_epoch, disposition='sent')
    rr = store.terminal_receipt(rid)
    out = {'sent_at':rr['sent_at'],'key':rr['message_key']}
else:
    prior = store.terminal_receipt(rid)
    assert prior is not None and prior['message_sequence']=='final'
    if arg['op'] == 'expire':
        cutoff = prior['sent_at'] + 8*86400
        if hasattr(store, 'maintain_sent_receipts'):
            for _ in range(50):
                if store.maintain_sent_receipts(now=cutoff,force=True).get('complete'):
                    break
        else:
            store.prune_sent_receipts(now=cutoff)
    # Inspect spontaneous persisted work first. Only then offer ONE duplicate fixture to measure
    # eligibility. The store cannot send, and no delivery worker is constructed.
    after = store.terminal_receipt(rid)
    spontaneous = len(store.pending())
    _, admitted = store.put_if_absent(rec)
    out = {'spontaneous':spontaneous, 'present': bool(after), 'admitted':admitted,
           'prior_at':prior['sent_at'], 'prior_key':prior['message_key']}
print(json.dumps(out))
"""


@pytest.mark.parametrize("revision", [REVIEWED, R1208, R1117])
@pytest.mark.parametrize("state", ["loose", "packed"])
def test_delivery_eligibility_depends_on_unchanged_receipt_not_stream(
    frozen, tmp_path, revision, state
):
    # 跟随 SA-8 审定版本 b75f44674：仅本地确实没有这个提交才跳过，归档、读取和回执错误照常失败。
    if revision == REVIEWED and not has_local_review_commit(Path(__file__).resolve().parents[2], revision):
        pytest.skip(f"Reviewed commit {revision} is absent locally; delivery readback was not verified.")
    rid = "delivery-case"
    p = _root(tmp_path, "feishu", state)

    def record(op):
        return _child(frozen, revision, _DELIVERY, {"rid": rid, "gw": str(p.root), "op": op})

    start = record("prepare")
    if state == "loose":
        p.done.mkdir(parents=True)
        (p.done / (rid + ".chunks.jsonl")).write_bytes(BODY)
    else:
        _publish(p, _members("requests/done", rid, BODY))
    kept = record("keep")
    expired = record("expire")
    assert kept["prior_at"] == expired["prior_at"] == start["sent_at"]
    assert kept["prior_key"] == expired["prior_key"] == start["key"]
    assert kept["spontaneous"] == expired["spontaneous"] == 0
    assert (kept["present"], kept["admitted"]) == (True, False)
    assert (expired["present"], expired["admitted"]) == (False, True)


_WRITE_OLD = """
import hashlib, time
from agent_py_agent.agent.gateway_parts import recovery
from agent_py_agent.agent.gateway_parts.io import write_json_file_atomic
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.gateway_parts.request_client import GatewayAskParams, submit_gateway_ask
from agent_py_agent.agent.gateway_parts.stream_writer import open_chunk_stream, write_chunk_event
p = gateway_paths_from_root(Path(arg['gw']))
channel = arg['channel']
user = 'main' if channel=='local' else 'ou_review_stream'
rid, request, response_path = submit_gateway_ask(p,params=GatewayAskParams(prompt='historical fixture',
                                                           channel=channel,channel_user_id=user,canonical_user_id=user))
submitted = json.loads(request.read_bytes())
answer = {'id':rid,'ok':True,'response':'old final','status':'done','ended_at':time.time()}
terminal = recovery._terminal_gateway_request_payload(rid, submitted, answer)
recovery._commit_gateway_terminal_request(p,request,p.done,rid,terminal)
write_json_file_atomic(response_path,answer)
recovery.mark_gateway_terminal_projection_complete(p,rid,answer)
stream = p.done / (rid+'.chunks.jsonl')
open_chunk_stream(stream)
for i in range(3):
    write_chunk_event(stream, {'kind':'assistant_text_delta','text':str(i)})
raw = stream.read_bytes()
info = stream.stat()
print(json.dumps(dict(rid=rid,sha=hashlib.sha256(raw).hexdigest(),lines=len(raw.splitlines()),
                      inode=info.st_ino, size=info.st_size,mtime_ns=info.st_mtime_ns)))
"""


@pytest.mark.parametrize("revision", [R1208, R1117])
@pytest.mark.parametrize("channel", CHANNELS)
def test_current_reads_actual_old_producer_without_rewriting(frozen, tmp_path, revision, channel):
    from agent_py_agent.agent.gateway_parts.response_renderer import (
        read_gateway_terminal_response_file,
    )

    p = _root(tmp_path, channel, "unmodified-old")
    item = _child(frozen, revision, _WRITE_OLD, {"gw": str(p.root), "channel": channel})
    rid = item["rid"]
    before = p.done / (rid + ".chunks.jsonl")
    assert item["lines"] == 3
    raw = _read(p, rid)
    assert hashlib.sha256(raw).hexdigest() == item["sha"]
    assert read_request_progress_lines(p, rid, 1) == (tuple(raw.decode().splitlines()[1:]), 3)
    assert (
        read_gateway_terminal_response_file(
            p.terminal / (rid + ".json"), request_id=rid, require_exists=True, include_sealed=True
        )["response"]
        == "old final"
    )
    _taken_over_once(before, raw, item["size"], item["mtime_ns"])
    assert not (p.receipt_archive / "terminal-segments.sqlite3").exists()
