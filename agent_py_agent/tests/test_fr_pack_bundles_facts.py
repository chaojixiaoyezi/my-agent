"""每轮上下文包(D)与运行事实(F)结算后打包进本户月段：两种渠道（local/main 与合成飞书户）同一路径。

只在测试临时根上用真实写者、真实 K0 见证、升代门和 owner 维护入口；不读宿主 home，不启动服务。
红（基线）：结算回合过宽限并经 owner 维护后不留原件与锁，各读者答案逐字节不变；打包后
export-back 不再因这两个流拒绝（主人 12-17：回退不导回，旧版看不到新回合）；30 拍维护每流每月只一片、
新写者继续同一已发表尾片；导回交接门关着时全留原件，门开后才打包。
绿（两边）：未结算/保全不打包；打包中途被杀后重跑不丢不重。
"""
from __future__ import annotations

import importlib.util
import json
import sqlite3
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.memory_archive.compact_context_bundle import load_main_context_bundle_ref
from agent_py_agent.agent.memory_archive.compact_work_state.run_intent_sources import (
    _run_intent_from_task_json_report,
)
from agent_py_agent.agent.memory_archive.runtime_fact_source import (
    RuntimeFactSourceRequest,
    write_runtime_fact_source,
)
from agent_py_agent.agent.run_intent import _runtime_fact_payload
from agent_py_agent.agent.run_intent_index import intent_candidates
from agent_py_agent.agent.runtime_db.repository import RuntimeRepository
from agent_py_agent.agent.runtime_db.storage_generation import raise_storage_generation
from agent_py_agent.agent.user_space import owner_maintenance
from agent_py_agent.agent.user_space import owner_state as state
from agent_py_agent.agent.user_space.context_bundle import (
    MainContextBundleRequest,
    build_main_context_bundle,
    latest_main_context_bundle_path,
)
from agent_py_agent.agent.user_space.context_bundle_artifacts import _read_bundle_report
from agent_py_agent.agent.user_space.home_layout import ensure_my_agent_home
from agent_py_agent.agent.user_space.owner_resolver import (
    OwnerIdentity,
    ensure_owner_home,
    home_paths_with_owner,
)
from agent_py_agent.tests._storage_page_clock import StoragePageClock

GRACE = 3600
CHANNELS = ("local_main", "feishu")
PACK = "agent_py_agent.agent.user_space.turn_file_pack"


@pytest.fixture(autouse=True)
def _legacy_loose_turn_pack_fixture():
    from agent_py_agent.agent.user_space import kept_files

    with kept_files.writable_process_scope(False):
        yield


def _seed(root):
    with RuntimeRepository(root / "runtime.db").transaction() as conn:
        conn.execute("INSERT INTO metadata VALUES('schema_generation','1')")


def _witness(root):
    def decode(key, raw):
        return (state.Row(key, 1, raw),)

    anchor = root / "toy.json"
    anchor.write_bytes(b"{}")
    anchor.chmod(0o600)
    toy = state.Domain("toy", 1, (state.Source("toy.json"),), decode,
                       lambda key, raw: state.canonical_digest(decode(key, raw)),
                       lambda rows: ((r.key, r.value) for r in rows), lambda rows: ())
    assert state.activate(root, toy, ready=True).state == "imported"


def _env(tmp_path, channel):
    home = ensure_my_agent_home(tmp_path.resolve() / "demo")
    main = Path(home.owner_home_dir)
    paths, root = home, main
    if channel == "feishu":
        owner = ensure_owner_home(home.root, OwnerIdentity.provider_user("feishu", "ou_synthetic"))
        paths, root = home_paths_with_owner(home, owner), Path(owner.home_dir)
        _seed(main)
        assert raise_storage_generation(main / "runtime.db")
    _seed(root)
    assert raise_storage_generation(root / "runtime.db")
    _witness(root)
    # 每次 _maintain 都是一次到期维护（生产默认一天一次，打包续片照常逐拍续）。
    policy = json.loads(Path(paths.owner_retention_json).read_text())
    policy["maintenance_interval_seconds"] = 60
    Path(paths.owner_retention_json).write_text(json.dumps(policy))
    return SimpleNamespace(home=paths, root=root, main=main, workspace=Path(paths.owner_workspace_dir))


def _turn(env, index, *, phase="final", task=None):
    """一轮：开头写上下文包和起始事实，收尾写终态事实（与正式收尾同一写者）。phase=None 即未收尾。"""
    request, run, task = f"req-{index:03d}", f"run-{index:03d}", task or f"task-{index:03d}"
    result = build_main_context_bundle(MainContextBundleRequest(
        root=env.workspace, home_paths=env.home, user_prompt=f"turn {index}", request_id=request,
        run_id=run, task_id=task, save=True))
    write_runtime_fact_source(RuntimeFactSourceRequest(
        root=env.root, request_id=request, run_id=run, task_id=task, user_prompt=f"turn {index}",
        status="running", phase="started"))
    if phase:
        write_runtime_fact_source(RuntimeFactSourceRequest(
            root=env.root, request_id=request, run_id=run, task_id=task, user_prompt=f"turn {index}",
            response_text="done", status="ok", phase=phase))
    return Path(result.json_path), Path(result.markdown_path), env.root / "memory_archive/runtime_facts" / request


def _maintain(env, now, *, ticks=12):
    """与网关同一入口；打包续片跑到本步不再待续（基线没有该步，一拍即止）。"""
    for _ in range(ticks):
        owner_maintenance.run_owner_retention_if_due(env.home, now=now)
        marker = json.loads((Path(env.home.owner_data_dir) / "maintenance.json").read_text())
        step = marker.get("storage_maintenance", {}).get("turn_file_pack")
        if not isinstance(step, dict) or step.get("pending") is not True:
            return step
    pytest.fail("turn file packing did not settle")


def _per_turn_files(env):
    """每轮 D/F 原件与锁（不含每日 latest 副本、目录、locator 和家族锁）。"""
    found = []
    bundles = env.root / "memory_archive/snapshots/context_bundles"
    for path in sorted(bundles.rglob("*")) if bundles.exists() else ():
        if path.is_file() and not path.name.startswith("latest_context_bundle"):
            found.append(path.relative_to(env.root).as_posix())
    facts = env.root / "memory_archive/runtime_facts"
    for path in sorted(facts.glob("*/*")) if facts.exists() else ():
        found.append(path.relative_to(env.root).as_posix())
    return found


def _snapshot(turns):
    result = {}
    for json_path, md, fact in turns:
        for path in (json_path, md, fact / "task.json"):
            info = path.stat()
            result[path] = (path.read_bytes(), info.st_mtime_ns, info.st_mode & 0o777)
    return result


def _readers(env, turns):
    """各已切换读者对同一批回合的答案。"""
    answers = {"latest": latest_main_context_bundle_path(env.home)}
    facts_dir = env.root / "memory_archive/runtime_facts"
    for json_path, _md, fact_dir in turns:
        answers[json_path.name] = (
            load_main_context_bundle_ref(env.workspace, str(json_path)),
            _read_bundle_report(json_path).payload,
            _runtime_fact_payload(fact_dir / "task.json"),
            intent_candidates(facts_dir, limit=12, request_id=fact_dir.name),
            _run_intent_from_task_json_report(fact_dir / "task.json"),
        )
    return answers


def _lookup_rows(env):
    try:
        with sqlite3.connect(f"{(env.root / 'owner_state.sqlite3').as_uri()}?mode=ro", uri=True) as db:
            return db.execute("SELECT kind,id,revision FROM segment_lookup ORDER BY kind,id").fetchall()
    except sqlite3.OperationalError:
        return []


@pytest.mark.parametrize("channel", CHANNELS)
def test_settled_turns_leave_no_loose_bundle_or_fact_files(tmp_path, channel):
    env = _env(tmp_path, channel)
    turns = [_turn(env, index) for index in range(10)]
    originals = _snapshot(turns)
    before = _readers(env, turns)
    assert len(_per_turn_files(env)) == 10 * 6
    _maintain(env, time.time() + GRACE + 60)
    assert _per_turn_files(env) == []
    assert _readers(env, turns) == before
    from agent_py_agent.agent.user_space.turn_file_pack import read_turn_file

    for path, (data, mtime_ns, mode) in originals.items():
        found = read_turn_file(path)
        assert (found.data, found.mtime_ns, found.mode, found.packed) == (data, mtime_ns, mode, True)
    parts = sorted(p.relative_to(env.root).parts for p in (env.root / "archive").rglob("*.jsonl"))
    assert [p[:3] for p in parts] == [("archive", "segments", "context_bundle"), ("archive", "segments", "runtime_fact")]
    assert len(_lookup_rows(env)) == len(originals)


@pytest.mark.parametrize("channel", CHANNELS)
def test_export_back_does_not_refuse_once_packed(tmp_path, channel):
    from agent_py_agent.agent.user_space import fr_export, fr_export_state

    env = _env(tmp_path, channel)
    _turn(env, 0)
    _maintain(env, time.time() + GRACE + 60)
    assert _per_turn_files(env) == [] and _lookup_rows(env)
    with state._owner(env.root) as owner:
        ticket = state._confirmed_file_row_ticket(owner)
        with state._file_row_snapshot(owner, ticket) as db:
            # 不写 FileRows 标记：导回清点里没有这两个流，也不因已有分片拒绝。
            assert all(row[4] not in ("d_bundle", "f_fact") for row in fr_export.journal.namespaces(db))
            assert fr_export.collect(db, owner.key, ticket.epoch) == []
            assert fr_export_state.has_rows(db) is False


@pytest.mark.parametrize("channel", CHANNELS)
def test_unsettled_and_held_turns_stay_loose(tmp_path, channel):
    env = _env(tmp_path, channel)
    policy = json.loads(Path(env.home.owner_retention_json).read_text())
    policy["legal_hold_task_ids"] = ["task-held"]
    Path(env.home.owner_retention_json).write_text(json.dumps(policy))
    running = _turn(env, 0, phase=None)
    held = _turn(env, 1, task="task-held")
    fresh = _turn(env, 2)
    expected = _per_turn_files(env)
    before = _readers(env, [running, held, fresh])
    # 宽限内：结算了也不动。
    _maintain(env, time.time() + 60)
    assert _per_turn_files(env) == expected
    # 过宽限：未收尾的包和事实、保全任务都留原件；只有已结算的第 3 轮可以打包。
    _maintain(env, time.time() + GRACE + 180)
    remaining = set(_per_turn_files(env))
    for path in (*running[:2], running[2] / "task.json", *held[:2], held[2] / "task.json"):
        assert path.relative_to(env.root).as_posix() in remaining
    assert _readers(env, [running, held, fresh]) == before
    # 全户保全：再过一天也不动。
    policy["legal_hold"] = True
    Path(env.home.owner_retention_json).write_text(json.dumps(policy))
    kept = _per_turn_files(env)
    _maintain(env, time.time() + 2 * 86400)
    assert _per_turn_files(env) == kept


def _parts(env):
    """各流各月的片数；片名形如 month-YYYY-MM-01-part-000001-from-YYYY-MM-DD.jsonl。"""
    counts = {}
    for part in (env.root / "archive").rglob("*.jsonl"):
        key = (part.parent.name, part.name.partition("-part-")[0])
        counts[key] = counts.get(key, 0) + 1
    return counts


@pytest.mark.parametrize("channel", CHANNELS)
def test_thirty_ticks_and_new_writers_keep_one_part_per_month(tmp_path, channel, monkeypatch):
    from agent_py_agent.agent.contracts.storage_lane_budget import stream_segment_bucket
    from agent_py_agent.agent.user_space import turn_file_pack

    # 探测每步收费，仍走原 40ms/条数/字节上限；不改维护墙钟、宽限期或 12 次续页上限。
    StoragePageClock(monkeypatch, turn_file_pack)
    env = _env(tmp_path, channel)
    start = time.time() + GRACE + 60

    def tick(index):
        _turn(env, index)
        now = start + index * (GRACE + 10)
        _maintain(env, now)
        return stream_segment_bucket("month", now)

    for index in range(30):
        tick(index)
    parts = _parts(env)
    # 30 次到期维护各建一个写者实例：同进程续写同一尾片，每流每月仍只一片；30 拍都真追加了。
    assert {stream for stream, _ in parts} == {"context_bundle", "runtime_fact"}
    assert set(parts.values()) == {1}
    rows = _lookup_rows(env)
    assert sum(kind == "runtime_fact" for kind, _, _ in rows) == 30
    assert sum(kind == "context_bundle" for kind, _, _ in rows) == 2 * 30
    # 公用 SegmentStore 核已发表尾片，无家族级缓存。后续五轮写者也不得另开同月片。
    # 真正换进程的同一续写合同另见 compact 的 30 轮测试。
    for index in range(30, 35):
        tick(index)
    after = _parts(env)
    assert set(after.values()) == {1}
    assert set(after) >= set(parts)
    rows = _lookup_rows(env)
    assert sum(kind == "runtime_fact" for kind, _, _ in rows) == 35
    assert sum(kind == "context_bundle" for kind, _, _ in rows) == 2 * 35


@pytest.mark.parametrize("channel", CHANNELS)
def test_expired_pack_page_keeps_sources_then_resumes(tmp_path, channel, monkeypatch):
    from agent_py_agent.agent.user_space import turn_file_pack as pack

    env = _env(tmp_path, channel)
    turn = _turn(env, 0)
    before = _snapshot([turn])
    answers = _readers(env, [turn])
    now = time.time() + GRACE + 60
    clock = StoragePageClock(monkeypatch, pack, step_ns=(pack._TURN_FILE_PACK_PAGE_MS + 1) * 1_000_000)
    page = pack.pack_turn_files_slice(env.home, {}, now=now)
    assert page["pending"] and page["packed"] == page["bytes"] == page["locks"] == 0
    assert page["bundle_after"] == page["fact_after"] == ""
    assert _snapshot([turn]) == before and _lookup_rows(env) == []

    clock.step_ns = 10_000
    for _ in range(12):
        page = pack.pack_turn_files_slice(env.home, page, now=now)
        if not page["pending"]:
            break
    assert not page["pending"] and _per_turn_files(env) == []
    assert _readers(env, [turn]) == answers and len(_lookup_rows(env)) == len(before)
    for path, original in before.items():
        assert _packed(path) == original


@pytest.mark.parametrize("channel", CHANNELS)
def test_export_handoff_fence_keeps_turn_files_loose_until_lifted(tmp_path, channel):
    from agent_py_agent.agent.runtime_db.storage_generation import EXPORT_TOKEN_KEY

    env = _env(tmp_path, channel)
    # local/main 核本户的门；飞书户另核主户的门：交接令牌在哪一边都不打包。
    fenced = env.main if channel == "feishu" else env.root
    with RuntimeRepository(fenced / "runtime.db").transaction() as conn:
        conn.execute("INSERT INTO metadata VALUES(?,?)", (EXPORT_TOKEN_KEY, "synthetic-handoff"))
    turns = [_turn(env, index) for index in range(3)]
    expected, before = _per_turn_files(env), _readers(env, turns)
    now = time.time() + GRACE + 60
    _maintain(env, now)
    assert _per_turn_files(env) == expected and _lookup_rows(env) == []
    with RuntimeRepository(fenced / "runtime.db").transaction() as conn:
        conn.execute("DELETE FROM metadata WHERE key=?", (EXPORT_TOKEN_KEY,))
    _maintain(env, now + GRACE + 60)
    assert _per_turn_files(env) == []
    assert _readers(env, turns) == before


class _Killed(BaseException):
    """模拟进程在打包中途被杀：不被任何 except Exception 吞掉。"""


@pytest.mark.parametrize("channel", CHANNELS)
@pytest.mark.parametrize("stage", ["after_append", "before_unlink", "after_unlink"])
def test_kill_mid_pack_then_rerun_loses_and_duplicates_nothing(tmp_path, monkeypatch, channel, stage):
    env = _env(tmp_path, channel)
    turns = [_turn(env, index) for index in range(3)]
    originals = _snapshot(turns)
    before = _readers(env, turns)
    if importlib.util.find_spec(PACK) is not None:
        pack = importlib.import_module(PACK)
        # 追加帧后、发表定位前；读回核对后、删原件前；删原件后、删锁前。
        target = (pack.SegmentStore, "_publish") if stage == "after_append" else (pack, "unlink_verified_leaf")
        real = getattr(*target)
        armed = []

        def killed(*args, **kwargs):
            if armed:
                return real(*args, **kwargs)
            armed.append(True)
            if stage == "after_unlink":
                real(*args, **kwargs)
            raise _Killed(stage)

        monkeypatch.setattr(*target, killed)
        with pytest.raises(_Killed):
            _maintain(env, time.time() + GRACE + 60)
        monkeypatch.setattr(*target, real)
    # 被杀后：每份原件要么仍在原处，要么已有可读回的同字节打包件。
    for path, (data, mtime_ns, mode) in originals.items():
        assert path.read_bytes() == data if path.exists() else _packed(path) == (data, mtime_ns, mode)
    _maintain(env, time.time() + GRACE + 180)
    assert _readers(env, turns) == before
    for path, (data, mtime_ns, mode) in originals.items():
        assert path.read_bytes() == data if path.exists() else _packed(path) == (data, mtime_ns, mode)
    rows = _lookup_rows(env)
    assert len({(kind, key) for kind, key, _ in rows}) == len(rows)


def _packed(path):
    from agent_py_agent.agent.user_space.turn_file_pack import read_packed_turn_file

    found = read_packed_turn_file(path)
    return (found.data, found.mtime_ns, found.mode) if found is not None else None
