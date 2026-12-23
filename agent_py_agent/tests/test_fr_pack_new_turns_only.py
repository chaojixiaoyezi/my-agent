"""主人 12-17 22:2x：更新后新回合的上下文包(D)和运行事实(F)按月打包；更新前的旧存量不打包，只保证能读。

两种渠道（local/main 与合成飞书户）走同一真实写者、K0 见证、升代门和 owner 维护入口；不读宿主 home，不启动服务。
回退用真实 1208（本地 Git 归档 155d6e71a）与真实 1117（MY_AGENT_B2_LEGACY_EXPORT 指向的 3db9d1300 导出），
各在独立子进程里读写和跑自己的 owner 维护：旧回合全可见；已打包的新回合旧版看不到、只报缺失，不抛错；
之后重新升级，新版全部读回。没有任务或投递：1208/1117 的调度、投递和网关恢复不读这两类文件。
红（基线 20f2721dc）：启用后写的 10 个已结算回合经维护后，60 个原件与锁不在原处。
"""
from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import subprocess
import sys
import time
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.memory_archive.compact_context_bundle import load_main_context_bundle_ref
from agent_py_agent.agent.memory_archive.compact_work_state.run_intent_sources import (
    _run_intent_from_task_json_report,
)
from agent_py_agent.agent.memory_archive.runtime_fact_source import (
    TURN_PACK_ORIGIN,
    TURN_PACK_ORIGIN_KEY,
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

GRACE = 3600
CHANNELS = ("local_main", "feishu")
FEISHU = "ou_synthetic_pack"
PACK = "agent_py_agent.agent.user_space.turn_file_pack"
R1208 = "155d6e71a514093a82a6c9c988487b53176a606f"
R1117 = "3db9d1300851c18e5ef0d3d45e9e5d9f801b3d1c"


@pytest.fixture(autouse=True)
def _legacy_loose_turn_pack_fixture():
    from agent_py_agent.agent.user_space import kept_files

    with kept_files.writable_process_scope(False):
        yield


def _seed(root):
    with RuntimeRepository(root / "runtime.db").transaction() as conn:
        conn.execute("INSERT INTO metadata VALUES('schema_generation','1')")


def _home(tmp_path, channel):
    """更新前的家：运行库还在旧代，没有 K0 见证。"""
    home = ensure_my_agent_home(tmp_path.resolve() / "demo")
    main = Path(home.owner_home_dir)
    paths, root = home, main
    if channel == "feishu":
        owner = ensure_owner_home(home.root, OwnerIdentity.provider_user("feishu", FEISHU))
        paths, root = home_paths_with_owner(home, owner), Path(owner.home_dir)
        _seed(main)
    _seed(root)
    policy = json.loads(Path(paths.owner_retention_json).read_text())
    policy["maintenance_interval_seconds"] = 60
    Path(paths.owner_retention_json).write_text(json.dumps(policy))
    return SimpleNamespace(home=paths, root=root, main=main, channel=channel,
                           workspace=Path(paths.owner_workspace_dir))


def _activate(env):
    """这一版在本户启用：升代，并由首个域导入发布 K0 见证（同 SA-1 的夹具）。"""
    for root in {env.main, env.root}:
        assert raise_storage_generation(root / "runtime.db")

    def decode(key, raw):
        return (state.Row(key, 1, raw),)

    anchor = env.root / "toy.json"
    anchor.write_bytes(b"{}")
    anchor.chmod(0o600)
    toy = state.Domain("toy", 1, (state.Source("toy.json"),), decode,
                       lambda key, raw: state.canonical_digest(decode(key, raw)),
                       lambda rows: ((r.key, r.value) for r in rows), lambda rows: ())
    assert state.activate(env.root, toy, ready=True).state == "imported"


def _turn(env, index, *, phase="final"):
    request, run, task = f"req-{index:03d}", f"run-{index:03d}", f"task-{index:03d}"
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


def _old_turn(env, index):
    """更新前旧版写的回合：同样的三份正文和锁，只是事实里没有本版归属标记（旧版不写它）。"""
    turn = _turn(env, index)
    task = turn[2] / "task.json"
    payload = json.loads(task.read_text())
    assert payload.pop(TURN_PACK_ORIGIN_KEY) == TURN_PACK_ORIGIN
    task.write_text(json.dumps(payload))
    return turn


def _leaves(turns):
    """每轮 6 个：JSON、Markdown、task.json 及各自的锁。"""
    found = []
    for json_path, md, fact in turns:
        for body in (json_path, md, fact / "task.json"):
            found += [body, body.with_name(body.name + ".lock")]
    return found


def _stat(paths):
    return {p: (p.read_bytes(), p.stat().st_mtime_ns, p.stat().st_mode & 0o777) if p.exists() else None
            for p in paths}


def _readers(env, turns):
    facts_dir = env.root / "memory_archive/runtime_facts"
    answers = {}
    for json_path, _md, fact_dir in turns:
        answers[json_path.name] = (
            load_main_context_bundle_ref(env.workspace, str(json_path)),
            _read_bundle_report(json_path).payload,
            _runtime_fact_payload(fact_dir / "task.json"),
            intent_candidates(facts_dir, limit=12, request_id=fact_dir.name),
            _run_intent_from_task_json_report(fact_dir / "task.json"),
        )
    return answers


def _maintain(env, now, *, ticks=40):
    for _ in range(ticks):
        owner_maintenance.run_owner_retention_if_due(env.home, now=now)
        marker = json.loads((Path(env.home.owner_data_dir) / "maintenance.json").read_text())
        step = marker.get("storage_maintenance", {}).get("turn_file_pack")
        if not isinstance(step, dict) or step.get("pending") is not True:
            return step
    pytest.fail("turn file packing did not settle")


def _segments(root):
    base = root / "archive" / "segments"
    return {str(p.relative_to(root)): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in sorted(base.rglob("*.jsonl"))} if base.exists() else {}


@pytest.mark.parametrize("channel", CHANNELS)
def test_only_turns_written_after_activation_are_packed(tmp_path, channel):
    env = _home(tmp_path, channel)
    old = [_old_turn(env, index) for index in range(10)]
    old_leaves = _leaves(old)
    old_before = _stat(old_leaves)
    assert all(old_before.values())
    time.sleep(0.01)
    _activate(env)
    time.sleep(0.01)
    new = [_turn(env, 10 + index) for index in range(10)]
    new_leaves = _leaves(new)
    assert all(p.exists() for p in new_leaves) and len(new_leaves) == 60
    before = _readers(env, old + new)
    step = _maintain(env, time.time() + GRACE + 60)
    # 新回合：60 个原件与锁全部进本户月段；旧存量：原字节、mtime、权限和锁原样。
    assert [p for p in new_leaves if p.exists()] == []
    assert _stat(old_leaves) == old_before
    assert _readers(env, old + new) == before
    assert set(_segments(env.root)) and step.get("activated_ns", 0) > 0
    # 再过一天的维护也不碰旧存量。
    _maintain(env, time.time() + 2 * 86400)
    assert _stat(old_leaves) == old_before


@pytest.mark.parametrize("channel", CHANNELS)
def test_young_and_unsettled_new_turns_stay_loose(tmp_path, channel):
    env = _home(tmp_path, channel)
    _activate(env)
    time.sleep(0.01)
    running = _turn(env, 0, phase=None)
    young = _turn(env, 1)
    leaves = _leaves([running, young])
    before = _stat(leaves)
    _maintain(env, time.time() + 60)  # 宽限内：结算了也不动
    assert _stat(leaves) == before
    _maintain(env, time.time() + GRACE + 180)
    # 未收尾的回合（事实未到终态、包 24 小时内有写）留原件；已结算的第 2 轮过宽限才打包。
    assert _stat(_leaves([running])) == {p: before[p] for p in _leaves([running])}
    assert [p for p in _leaves([young]) if p.exists()] == []


@pytest.mark.parametrize("channel", CHANNELS)
def test_snapshot_newer_than_its_latest_copy_stays_the_latest_answer(tmp_path, channel):
    env = _home(tmp_path, channel)
    _activate(env)
    time.sleep(0.01)
    turns = [_turn(env, index) for index in range(3)]
    # 写完 JSON、还没刷新本日 latest 副本时进程停了：这一份比 latest 副本新，就是读者眼里的最新快照。
    newest_json, newest_md, _ = turns[-1]
    stamp = newest_json.with_name("latest_context_bundle.json").stat().st_mtime_ns + 1_000_000
    os.utime(newest_json, ns=(stamp, stamp))
    answer = latest_main_context_bundle_path(env.home)
    assert answer == str(newest_json)
    _maintain(env, time.time() + GRACE + 60)
    # 它和它的 MD 留原件，最新答案不变；不晚于 latest 副本的其余回合照常打包。
    assert latest_main_context_bundle_path(env.home) == answer
    assert newest_json.exists() and newest_md.exists()
    assert [p for p in _leaves(turns[:-1]) if p.exists()] == []


@pytest.mark.parametrize("channel", CHANNELS)
def test_old_stock_pass_is_bounded_and_idle_ticks_cost_under_a_millisecond(tmp_path, channel):
    import statistics

    from agent_py_agent.agent.user_space.turn_file_pack import pack_turn_files_slice

    env = _home(tmp_path, channel)
    old = [_old_turn(env, index) for index in range(60)]
    old_before = _stat(_leaves(old))
    time.sleep(0.01)
    _activate(env)
    now = time.time() + GRACE + 60
    # 只有旧存量：整轮几页走完，不读正文、不打包、不碰原件。
    prior, costs = {}, []
    while True:
        start = time.perf_counter()
        prior = pack_turn_files_slice(env.home, prior, now=now)
        costs.append(time.perf_counter() - start)
        if not prior.get("pending"):
            break
        assert len(costs) < 20
    assert prior.get("packed", 0) == 0 and prior.get("activated_ns", 0) > 0
    assert max(costs) < 0.5, costs
    assert _stat(_leaves(old)) == old_before and _segments(env.root) == {}
    # 整轮走完后的空闲拍：100 拍中位数不到 1 毫秒。
    idle = []
    for index in range(100):
        start = time.perf_counter()
        pack_turn_files_slice(env.home, prior, now=now + index)
        idle.append(time.perf_counter() - start)
    assert statistics.median(idle) < 0.001, statistics.median(idle)
    print(f"old-stock pass slices={len(costs)} max_ms={max(costs) * 1000:.1f} idle_p50_us={statistics.median(idle) * 1e6:.0f}")


class _Killed(BaseException):
    """模拟进程在打包中途被杀：不被任何 except Exception 吞掉。"""


@pytest.mark.parametrize("channel", CHANNELS)
@pytest.mark.parametrize("stage", ["after_append", "before_unlink", "after_unlink"])
def test_crash_at_each_step_then_rerun_keeps_old_stock_and_packs_once(tmp_path, monkeypatch, channel, stage):
    env = _home(tmp_path, channel)
    old = [_old_turn(env, index) for index in range(2)]
    old_before = _stat(_leaves(old))
    time.sleep(0.01)
    _activate(env)
    time.sleep(0.01)
    new = [_turn(env, 10 + index) for index in range(3)]
    bodies = [b for json_path, md, fact in new for b in (json_path, md, fact / "task.json")]
    originals = _stat(bodies)
    before = _readers(env, old + new)
    pack = importlib.import_module(PACK)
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
    _maintain(env, time.time() + GRACE + 180)
    assert _readers(env, old + new) == before
    assert _stat(_leaves(old)) == old_before
    for path, (data, mtime_ns, mode) in originals.items():
        found = pack.read_turn_file(path)
        assert (found.data, found.mtime_ns, found.mode, found.packed) == (data, mtime_ns, mode, True)
    with state._owner(env.root) as owner:
        ticket = state._confirmed_file_row_ticket(owner)
        with state._file_row_snapshot(owner, ticket) as db:
            rows = db.execute("SELECT kind,id,revision FROM segment_lookup").fetchall()
    assert len(rows) == len({(kind, key) for kind, key, _ in rows}) == len(bodies)


# ---- 回退到 1208 / 1117 再重新升级 ----

_OLD = r"""
import hashlib, json, sys, traceback
from pathlib import Path
import agent_py_agent
assert Path(agent_py_agent.__file__).resolve().is_relative_to(Path.cwd().resolve())
from agent_py_agent.agent.memory_archive.compact_context_bundle import load_main_context_bundle_ref
from agent_py_agent.agent.memory_archive.runtime_fact_source import RuntimeFactSourceRequest, write_runtime_fact_source
from agent_py_agent.agent.run_intent import _runtime_fact_payload
from agent_py_agent.agent.user_space.context_bundle import MainContextBundleRequest, build_main_context_bundle
from agent_py_agent.agent.user_space.context_bundle_artifacts import _read_bundle_report
from agent_py_agent.agent.user_space.home_layout import home_paths
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity, home_paths_with_owner, resolve_owner_home
buf = json.load(sys.stdin)
home = Path(buf['home'])
ident = OwnerIdentity.local_main() if buf['channel'] == 'local_main' else OwnerIdentity.provider_user('feishu', buf['owner'])
paths = home_paths_with_owner(home_paths(home), resolve_owner_home(home, ident))
root = Path(paths.owner_home_dir)
assert root == Path(buf['root']), (root, buf['root'])
out = {}
if buf['action'] == 'write':
    rid = buf['rid']
    result = build_main_context_bundle(MainContextBundleRequest(root=paths.owner_workspace_dir, home_paths=paths,
        request_id=rid, run_id=rid, task_id=rid, user_prompt='old release turn'))
    fact = Path(write_runtime_fact_source(RuntimeFactSourceRequest(root=root, request_id=rid, run_id=rid,
        task_id=rid, user_prompt='old release turn', response_text='stored', status='ok', phase='final')))
    out['keys'] = [str(Path(p).relative_to(root)) for p in (result.json_path, result.markdown_path, fact / 'task.json')]
elif buf['action'] == 'read':
    rows = []
    for json_key, md_key, fact_key in buf['turns']:
        bundle = _read_bundle_report(root / json_key)
        fact, error = _runtime_fact_payload(root / fact_key)
        memory = load_main_context_bundle_ref(paths.owner_workspace_dir, str(root / json_key))
        rows.append({'bundle': bool(bundle.payload), 'bundle_error': bool(bundle.load_error),
                     'markdown': (root / md_key).is_file(), 'fact': (fact or {}).get('request_id', ''),
                     'fact_error': bool(error), 'memory_error': memory.get('error') or ''})
    out['rows'] = rows
elif buf['action'] == 'maintain':
    from agent_py_agent.agent.user_space.owner_maintenance import run_owner_retention_if_due
    result = run_owner_retention_if_due(paths, now=buf['now'])
    out['ran'] = type(result).__name__
print(json.dumps(out))
"""


@pytest.fixture(scope="module")
def releases():
    from agent_py_agent.agent.user_space.fr_export_old import FrozenReaders

    if not (Path(__file__).resolve().parents[2] / ".git").exists():
        pytest.skip("1208 源码要从本地 Git 对象库归档；没有源码不算已验证。")
    legacy = os.getenv("MY_AGENT_B2_LEGACY_EXPORT")
    if not legacy:
        pytest.skip("set MY_AGENT_B2_LEGACY_EXPORT to an exact 1117 Git export")
    with FrozenReaders() as readers:
        tree, env = readers._tree(R1208)
        old = Path(legacy).resolve(strict=True)
        assert (old / "agent_py_agent/agent/user_space/context_bundle.py").is_file()
        yield {"1208": (tree, env), "1117": (old, {**env, "PYTHONPATH": str(old)})}


def _old(release, env, action, **data):
    tree, base_env = release
    payload = dict(home=str(env.home.root), channel=env.channel, owner=getattr(env, "owner_id", FEISHU), root=str(env.root),
                   action=action, **data)
    proc = subprocess.run([sys.executable, "-B", "-X", "gil=0", "-c", _OLD], cwd=tree, env=base_env,
                          input=json.dumps(payload), capture_output=True, text=True, timeout=120)
    assert proc.returncode == 0, proc.stderr[-3000:]
    return json.loads(proc.stdout.strip().splitlines()[-1])


def _toy_env(tmp_path, monkeypatch, channel):
    """与 test_storage_wiring 同一替身安装：真实启用流程升代并发布 K0 见证，真实 export-back --all 交接回旧代。"""
    from agent_py_agent.agent.user_space.owner_resolver import resolve_owner_home
    from agent_py_agent.tests import test_storage_wiring as wiring

    ctx = wiring.setup_toy(tmp_path.resolve(), monkeypatch)
    key = wiring.LOCAL if channel == "local_main" else wiring.USER
    ctx.before = {wiring.LOCAL: wiring.seed(ctx.home, wiring.LOCAL, None)}
    if channel == "feishu":
        ctx.before[key] = wiring.seed(ctx.home, key, "2")
    home = ensure_my_agent_home(ctx.home)
    ident = (OwnerIdentity.local_main() if channel == "local_main"
             else OwnerIdentity.provider_user("feishu", key.rsplit("/", 1)[-1]))
    owner = ensure_owner_home(ctx.home, ident) if channel == "feishu" else resolve_owner_home(ctx.home, ident)
    paths = home_paths_with_owner(home, owner)
    policy = json.loads(Path(paths.owner_retention_json).read_text())
    policy["maintenance_interval_seconds"] = 60
    Path(paths.owner_retention_json).write_text(json.dumps(policy))
    root = Path(paths.owner_home_dir)
    assert root == ctx.home / "owners" / key
    env = SimpleNamespace(home=paths, root=root, main=ctx.home / "owners" / wiring.LOCAL, channel=channel,
                          workspace=Path(paths.owner_workspace_dir), owner_id=key.rsplit("/", 1)[-1])
    return ctx, env, wiring


def _convert_for_1117(env):
    """1117 另需新版离线转换（发行指南 (a)/1117 第 3 步）；旧代户只做预览。"""
    from agent_py_agent.cli.prepare_runtime_db_rollback import main

    for root in sorted({env.main, env.root}):
        for apply in (False, True):
            out = StringIO()
            with redirect_stdout(out):
                code = main(["--owner-home", str(root), "--skip-gateway", *(["--apply"] if apply else [])])
            receipt = json.loads(out.getvalue())
            assert code == 0 and receipt["state"] in ("preview", "ready"), receipt


def _keys(env, turns):
    return [[str(p.relative_to(env.root)) for p in (j, m, f / "task.json")] for j, m, f in turns]


@pytest.mark.parametrize("channel", CHANNELS)
@pytest.mark.parametrize("name", ["1208", "1117"])
def test_rollback_hides_packed_new_turns_and_reupdate_reads_everything(tmp_path, monkeypatch, channel, name, releases):
    from agent_py_agent.agent.user_space.turn_file_pack import read_turn_file

    release = releases[name]
    ctx, env, wiring = _toy_env(tmp_path, monkeypatch, channel)
    # 旧版写的旧存量（更新前）。
    old_keys = [_old(release, env, "write", rid=f"old-{i}")["keys"] for i in range(2)]
    old_leaves = [env.root / k for keys in old_keys for k in keys]
    old_leaves += [p.with_name(p.name + ".lock") for p in old_leaves]
    old_before = _stat(old_leaves)
    time.sleep(0.01)
    # 更新：真实启用流程升代、发布见证；之后写的新回合结算后打包。
    wiring.finish(ctx)
    time.sleep(0.01)
    new = [_turn(env, 10 + index) for index in range(3)]
    new_bodies = {p: p.read_bytes() for j, m, f in new for p in (j, m, f / "task.json")}
    new_readers = _readers(env, new)
    _maintain(env, time.time() + GRACE + 60)
    assert [p for p in _leaves(new) if p.exists()] == [] and _stat(old_leaves) == old_before
    parts = _segments(env.root)
    assert parts
    # 回退：真实 export-back --all 交接回旧代（替身只代安装与停服），1117 另做离线转换。
    assert wiring.main(["storage", "export-back", "--all"]) == 0
    assert all(wiring.markers(ctx.home / "owners" / key) == old for key, old in ctx.before.items())
    if name == "1117":
        _convert_for_1117(env)
    seen = _old(release, env, "read", turns=old_keys + _keys(env, new))["rows"]
    # 旧回合：旧版照常全读；已打包的新回合：看不到，只报缺失（结构化），不抛错。
    assert all(r["bundle"] and r["markdown"] and r["fact"] == f"old-{i}" and not r["fact_error"]
               and not r["memory_error"] for i, r in enumerate(seen[:2])), seen
    assert all(not r["bundle"] and not r["markdown"] and r["fact"] == "" and r["fact_error"]
               and r["memory_error"] == "missing_context_bundle" for r in seen[2:]), seen
    # 旧版继续聊天写新回合、跑自己的 owner 维护：不报错，分片与旧存量原样。
    between = _old(release, env, "write", rid="between")["keys"]
    between_bodies = {key: (env.root / key).read_bytes() for key in between}
    assert _old(release, env, "maintain", now=time.time() + GRACE)["ran"]
    assert _segments(env.root) == parts
    assert _stat(old_leaves) == old_before
    # 重新升级：同一启用流程再升代；新版读回全部（新回合来自分片，旧回合与回退期间写的原件照旧）。
    wiring.finish(ctx)
    for path, data in new_bodies.items():
        found = read_turn_file(path)
        assert found is not None and found.data == data and found.packed
    assert _readers(env, new) == new_readers
    for key in (*[k for keys in old_keys for k in keys], *between):
        assert (env.root / key).is_file()
    # 再维护：回退期间旧版写的回合没有本版归属标记，永远留原件；新版逐字节读回；旧存量始终不动。
    _maintain(env, time.time() + 2 * GRACE + 120)
    assert _stat(old_leaves) == old_before
    # 新版逐字节读回：已打包的新回合，和回退期间旧版写的回合（无论此时已打包还是仍是原件）。
    for path, data in [*new_bodies.items(), *((env.root / key, data) for key, data in between_bodies.items())]:
        found = read_turn_file(path)
        assert found is not None and found.data == data, path
