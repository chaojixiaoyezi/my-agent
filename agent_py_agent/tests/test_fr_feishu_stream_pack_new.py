"""主人 12-17：更新后新受理的飞书等非 sealed_v1 请求，终态进度流满 7 天后随同一 cohort 发表进既有日/周段，再移走原件。

更新前的旧存量保持原样，只保证能读；正常进度读口从冷段逐字节读回。回退 1208 能读回，1117 看不到但不崩、不重跑、不重发。
红（基线 ffdbb3840）：维护车道经 K0 见证取得本户启用时刻，8 天前结清的新飞书请求在一轮维护后原流移走、读回逐字节相同、
cohort 行删除。合成数据，两种渠道（local/main 与合成飞书户）走同一生产写口和维护入口。
"""
from __future__ import annotations

import json
import os
import statistics
import subprocess
import sys
import time
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.gateway_parts import input_delivery_service as delivery
from agent_py_agent.agent.gateway_parts import kept_archive
from agent_py_agent.agent.gateway_parts import runtime_file_retention as segments
from agent_py_agent.agent.gateway_parts.io import (
    gateway_lock_retirement_scope,
    write_json_file_atomic,
)
from agent_py_agent.agent.gateway_parts.owner_retention import (
    _lookup_legacy_sealed_receipt,
    lookup_sealed_receipt,
)
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.gateway_parts.progress_reader import (
    open_request_progress,
    read_request_progress_lines,
)
from agent_py_agent.agent.gateway_parts.request_client import GatewayAskExecutionOptions
from agent_py_agent.agent.gateway_parts.standalone_lifecycle import standalone_lifecycle_guard
from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.cli.kept_export import export_gateway
from agent_py_agent.tests.kept_helpers import kept_bytes, kept_exists, put_kept
from agent_py_agent.tests.test_stage12_gateway_loose_file_packing import _finish
from agent_py_agent.tests.test_takeover_p1_sidecar_lifecycle import _old_birth, _write_stop_fact

_NOW = 1770000000
_DAY = 86400
_WEEK = 7 * _DAY
_ACTIVATED = _NOW - 3600
_RAW = b'{"event":"delta","text":"\\u65b0\\u6d41"}\n{"event":"delta","text":"answer"}\n{"event":"done"}\n'
_OLD_RAW = b'{"event":"delta","text":"old stock"}\n{"event":"done"}\n'
R1208 = "155d6e71a514093a82a6c9c988487b53176a606f"


@pytest.fixture(params=["local/main", "providers/feishu/users/w4-user"])
def paths(tmp_path, request):
    root = tmp_path / "owners" / request.param / "workspace/runtime/services/gateway"
    root.mkdir(parents=True, mode=0o700)
    paths = gateway_paths_from_root(root)
    kept_archive._ROUNDS.clear()
    assert not segments.compact_legacy_gateway_terminal_slice(
        paths, now=_NOW - 600, max_ms=5000, unlink_grace_seconds=_WEEK)["errors"]
    kept_archive._ROUNDS.clear()
    return paths


def _values(paths, key, *, created_at, completed_at=_NOW, sealed=False, **flags):
    channel = "feishu" if "feishu" in paths.root.parts else "local"
    submitted = {"id": key, "kind": "ask", "user_id": "w4-user" if channel == "feishu" else "main",
                 "prompt": "新流打包", "created_at": created_at, "submitted_at": created_at,
                 "metadata": {"channel": channel, "client_input_digest": key}, **flags}
    if sealed:
        submitted.update(GatewayAskExecutionOptions(sealed_chunk_replay=True).to_payload())
    response = {"id": key, "ok": True, "status": "done", "ended_at": completed_at, "output": key}
    receipt = delivery.GatewayInputReceipt(
        request_id=key, client_input_digest=delivery._prepared_request_digest(submitted),
        client_message_id=key, state="consumed", prepared_request=submitted,
        prepared_payload_digest=delivery._prepared_payload_digest(submitted),
        guidance_dedupe_key=key, target_turn_id=key, updated_at=completed_at,
    )
    return submitted, response, receipt


def _request(paths, key, *, created_at=_NOW - 60, completed_at=_NOW, raw=_RAW, sealed=False, **flags):
    _finish(paths, key, new=True, values=_values(paths, key, created_at=created_at, completed_at=completed_at,
                                                 sealed=sealed, **flags))
    stream = paths.done / f"{key}.chunks.jsonl"
    put_kept(stream, raw, mtime_ns=int(completed_at * 1_000_000_000))
    return stream


def _pass(paths, now, *, since=_ACTIVATED, calls=None, max_entries=31):
    def stream_since():
        if calls is not None:
            calls.append(now)
        return since

    kept_archive._ROUNDS.clear()
    reports = []
    for _ in range(200):
        report = segments.compact_legacy_gateway_terminal_slice(
            paths, now=now, max_entries=max_entries, max_ms=5000, unlink_grace_seconds=_WEEK,
            new_stream_since=stream_since)
        assert not report["errors"], report
        reports.append(report)
        if report["complete"]:
            return {key: sum(r[key] for r in reports) for key in reports[0] if type(reports[0][key]) is int}
    pytest.fail("终态片未走完")


@contextmanager
def _drained(paths):
    _, identity = _old_birth(True)
    _write_stop_fact(paths, identity=identity)
    with standalone_lifecycle_guard(paths.root) as held, gateway_lock_retirement_scope(paths, held) as drained:
        assert drained
        yield


def _archived_keys(paths):
    if not kept_files.has_archive(paths.root):
        return set()
    with segments._segment_index(paths) as db:
        return {(directory, name) for directory, name in db.execute("SELECT directory, name FROM gw_seg_files").fetchall()}


def _read(paths, key):
    with open_request_progress(paths, key, strict=True) as source:
        return None if source is None else source.read()


def _relative(paths, path):
    return path.relative_to(paths.root).as_posix()


# ---- 红：生产维护车道（K0 见证取启用时刻）----

@pytest.fixture(params=["local_main", "feishu"])
def owner_home(tmp_path, request):
    from agent_py_agent.agent.runtime_db.repository import RuntimeRepository
    from agent_py_agent.agent.user_space.home_layout import ensure_my_agent_home
    from agent_py_agent.agent.user_space.owner_resolver import (
        OwnerIdentity,
        ensure_owner_home,
        home_paths_with_owner,
    )

    home = ensure_my_agent_home(tmp_path.resolve() / "home")
    main = Path(home.owner_home_dir)
    scoped, root = home, main
    if request.param == "feishu":
        owner = ensure_owner_home(home.root, OwnerIdentity.provider_user("feishu", "ou_synthetic_stream"))
        scoped, root = home_paths_with_owner(home, owner), Path(owner.home_dir)
    for each in {main, root}:
        with RuntimeRepository(each / "runtime.db").transaction() as conn:
            conn.execute("INSERT INTO metadata VALUES('schema_generation','1')")
    gateway = gateway_paths_from_root(Path(scoped.owner_workspace_dir) / "runtime/services/gateway")
    gateway.root.mkdir(parents=True, mode=0o700, exist_ok=True)
    return SimpleNamespace(home=scoped, root=root, main=main, gateway=gateway, channel=request.param)


def _activate(env):
    """这一版在本户启用：升代，并由首个域导入发布 K0 见证（同 SA-1/SA-5 的夹具）。"""
    from agent_py_agent.agent.runtime_db.storage_generation import raise_storage_generation
    from agent_py_agent.agent.user_space import owner_state as state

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


def _controller(env, tmp_path, monkeypatch, future):
    from agent_py_agent.agent.settings.config import load_config
    from agent_py_agent.cli import gateway_loops
    from agent_py_agent.cli.models import GatewayRunContext

    config_path = tmp_path / "agent.yaml"
    config_path.write_text("retention_scan_slice_ms: 5000\nowner_maintenance_scan_interval_seconds: 60\n")
    agent = SimpleNamespace(home_paths=env.home, config=load_config(config_path))
    context = GatewayRunContext(agent=agent, paths=env.gateway, config_path=config_path)
    object.__setattr__(context, "cold_start_ready_event", SimpleNamespace(is_set=lambda: True))
    clock = [time.monotonic()]
    monkeypatch.setattr(gateway_loops, "time", SimpleNamespace(**{**vars(time), "monotonic": lambda: clock[0]}))
    # 维护车道按墙钟算 7 天：只把终态片看到的“现在”拨到结清后第 8 天。
    monkeypatch.setattr(segments, "time", SimpleNamespace(**{**vars(time), "time": lambda: future}))
    controller = gateway_loops._GatewayStorageMigrationController(context)
    controller._steady = True
    controller._audit_at = clock[0] + 3600
    return controller, clock


def test_maintenance_lane_packs_new_nonsealed_stream_after_seven_days(owner_home, tmp_path, monkeypatch):
    env = owner_home
    paths = env.gateway
    _activate(env)
    kept_archive._ROUNDS.clear()
    assert not segments.compact_legacy_gateway_terminal_slice(
        paths, max_ms=5000, unlink_grace_seconds=_WEEK)["errors"]
    created = time.time()
    stream = _request(paths, "new-turn", created_at=created, completed_at=created + 1)
    members = [paths.done / "new-turn.json", stream]
    assert all(kept_exists(path) for path in members) and not _archived_keys(paths)

    kept_archive._ROUNDS.clear()
    controller, clock = _controller(env, tmp_path, monkeypatch, created + 1 + 8 * _DAY)
    with _drained(paths):
        for _ in range(12):
            clock[0] += 61
            controller.tick()
            if not kept_exists(stream):
                break
    assert not any(kept_exists(path) for path in members)
    assert _read(paths, "new-turn") == _RAW
    assert read_request_progress_lines(paths, "new-turn", 1) == (tuple(_RAW.decode().splitlines()[1:]), 3)
    assert lookup_sealed_receipt(paths, _relative(paths, stream)) == _RAW
    assert {("requests/done", "new-turn.json"), ("requests/done", "new-turn.chunks.jsonl")} <= _archived_keys(paths)
    # 飞书等非 sealed_v1 客户端不按旧定位器回放：不另写逐请求回执。
    assert _lookup_legacy_sealed_receipt(paths, _relative(paths, stream), deadline=None) is None


def test_activation_stamp_reads_k0_witness_once(owner_home, tmp_path, monkeypatch):
    from agent_py_agent.cli import gateway_loops

    env = owner_home
    assert gateway_loops.owner_storage_activated_at(env.root) is None
    before = time.time()
    _activate(env)
    stamp = gateway_loops.owner_storage_activated_at(env.root)
    assert stamp is not None and before - 1 <= stamp <= time.time() + 1
    controller, _ = _controller(env, tmp_path, monkeypatch, time.time())
    reads = []
    real = gateway_loops.owner_storage_activated_at
    monkeypatch.setattr(gateway_loops, "owner_storage_activated_at", lambda root: reads.append(root) or real(root))
    assert controller._new_stream_since(env.root) == stamp
    assert controller._new_stream_since(env.root) == stamp
    assert reads == [env.root]


# ---- 绿：门槛、旧存量、歧义、sealed_v1 不变 ----

def test_young_inflight_and_pending_requests_keep_their_streams(paths):
    young = _request(paths, "young", completed_at=_NOW + 2 * _DAY)
    inflight = _request(paths, "inflight")
    write_json_file_atomic(paths.processing / "inflight.json", {"id": "inflight"})
    pending = {flag: _request(paths, flag.replace("_", "-"), **{flag: True})
               for flag in ("delivery_pending", "replay_pending", "outbox_pending", "unconsumed")}
    originals = {path: kept_bytes(path) for path in (young, inflight, *pending.values())}
    with _drained(paths):
        _pass(paths, _NOW + 8 * _DAY)
    for path, raw in originals.items():
        assert kept_bytes(path) == raw
        assert lookup_sealed_receipt(paths, _relative(paths, path)) is None
    assert not {entry for entry in _archived_keys(paths) if entry[0] != "input_receipts"}
    assert kept_exists(paths.done / "young.json")


def test_old_stock_stream_is_archived_like_every_other_and_stays_readable(paths):
    """过程记录进库以后不再分新旧：满七天一样收进归档，读回来一个字节不差。"""
    stream = _request(paths, "old-stock", created_at=_ACTIVATED - 60, raw=_OLD_RAW)
    with _drained(paths):
        _pass(paths, _NOW + 8 * _DAY)
    assert not kept_exists(stream)
    assert _read(paths, "old-stock") == _OLD_RAW
    assert lookup_sealed_receipt(paths, _relative(paths, stream)) == _OLD_RAW


def test_unknown_activation_does_not_hold_a_stream_back(paths):
    stream = _request(paths, "unknown")
    with _drained(paths):
        _pass(paths, _NOW + 8 * _DAY, since=None)
    assert not kept_exists(stream) and _read(paths, "unknown") == _RAW
    assert lookup_sealed_receipt(paths, _relative(paths, stream)) == _RAW


@pytest.mark.parametrize("other", ["loose_response", "published_failed"])
def test_second_copy_elsewhere_is_never_touched_and_nothing_is_lost(paths, other):
    stream = _request(paths, "twin")
    other_raw = b'{"event":"delta","text":"other copy"}\n'
    if other == "loose_response":
        paths.responses.mkdir(parents=True, exist_ok=True)
        (paths.responses / "twin.chunks.jsonl").write_bytes(other_raw)
    else:
        segments._publish(paths, [("requests/failed", "twin.chunks.jsonl", other_raw, None)], legacy=False,
                          now=_NOW, period="day", max_bytes=50 * 1024 * 1024)
    with _drained(paths):
        _pass(paths, _NOW + 8 * _DAY)
    assert not kept_exists(stream)
    assert lookup_sealed_receipt(paths, _relative(paths, stream)) == _RAW
    # 早年放在 responses/ 的散件照旧排在归档前面读；现在没有代码再往那里写，真有一份也原样留着。
    assert _read(paths, "twin") == (other_raw if other == "loose_response" else _RAW)
    if other == "loose_response":
        assert (paths.responses / "twin.chunks.jsonl").read_bytes() == other_raw


def test_closed_stream_has_no_writers_to_wait_for(paths):
    """在库里的过程记录是收尾时一次写好的，没有别的进程还拿着文件在追加：不必等旧进程都退出。"""
    stream = _request(paths, "later")
    _pass(paths, _NOW + 8 * _DAY)
    assert not kept_exists(stream)
    assert _read(paths, "later") == _RAW
    assert lookup_sealed_receipt(paths, _relative(paths, stream)) == _RAW


def test_sealed_tui_stream_is_found_in_the_archive(paths):
    stream = _request(paths, "tui", sealed=True)
    with _drained(paths):
        _pass(paths, _NOW + 8 * _DAY)
    assert not kept_exists(stream) and _read(paths, "tui") == _RAW
    assert lookup_sealed_receipt(paths, _relative(paths, stream)) == _RAW


class _Killed(BaseException):
    pass


@pytest.mark.parametrize("stage", ["after_append_before_commit", "during_delete", "after_commit_before_confirm"])
def test_crash_at_each_step_then_rerun(paths, monkeypatch, stage):
    stream = _request(paths, "crash")
    if stage == "after_append_before_commit":
        target, name, real = kept_files, "revisions", kept_files.revisions

        def killed(*args, **kwargs):
            raise _Killed(stage)
    elif stage == "during_delete":
        target, name, real = kept_files, "delete_batch_cas", kept_files.delete_batch_cas

        def killed(*args, **kwargs):
            real(*args, **kwargs)
            raise _Killed(stage)
    else:
        target, name, real = kept_archive, "_confirm", kept_archive._confirm

        def killed(*args, **kwargs):
            raise _Killed(stage)
    monkeypatch.setattr(target, name, killed)
    with _drained(paths), pytest.raises(_Killed):
        _pass(paths, _NOW + 8 * _DAY)
    monkeypatch.setattr(target, name, real)
    assert _read(paths, "crash") == _RAW
    with _drained(paths):
        _pass(paths, _NOW + 8 * _DAY + 60)
    assert not kept_exists(stream) and _read(paths, "crash") == _RAW
    assert lookup_sealed_receipt(paths, _relative(paths, stream)) == _RAW
    archived = {entry for entry in _archived_keys(paths) if entry[1].startswith("crash.")}
    assert len(archived) == 6


def test_idle_pass_cost_within_one_millisecond(paths):
    _request(paths, "settled-young", completed_at=_NOW + 5 * _DAY)
    calls = []
    samples = {"base": [], "new": []}
    for tick in range(200):
        arm = ("base", "new")[(tick + tick // 2) % 2]
        start = time.thread_time()
        report = segments.compact_legacy_gateway_terminal_slice(
            paths, now=_NOW + _DAY + tick, max_ms=5000, unlink_grace_seconds=_WEEK,
            new_stream_since=None if arm == "base" else (lambda: calls.append(tick) or _ACTIVATED))
        samples[arm].append(time.thread_time() - start)
        assert not report["errors"]
    assert calls == []
    assert len(samples["base"]) == len(samples["new"]) == 100
    assert statistics.median(samples["new"]) - statistics.median(samples["base"]) <= 0.001


# ---- 回退：真实 1208 与 1117 源码在子进程里读和跑自己的维护 ----

_OLD = r"""
import json, sys, traceback
from pathlib import Path
import agent_py_agent
assert Path(agent_py_agent.__file__).resolve().is_relative_to(Path.cwd().resolve())
from agent_py_agent.agent.gateway_parts.paths import gateway_chunk_path, gateway_chunk_path_candidates, gateway_paths_from_root
buf = json.load(sys.stdin)
paths = gateway_paths_from_root(Path(buf['root']))
out = {'reads': {}, 'errors': []}
try:
    from agent_py_agent.agent.gateway_parts.progress_reader import open_request_progress
except ImportError:
    open_request_progress = None
for rid in buf['rids']:
    if open_request_progress is not None:
        with open_request_progress(paths, rid, strict=True) as source:
            out['reads'][rid] = None if source is None else source.read().decode()
    else:
        # 1117 的 HTTP 进度读口：只认松散候选，找不到就返回空事件。
        found = next((p for p in gateway_chunk_path_candidates(gateway_chunk_path(paths, rid)) if p.exists()), None)
        out['reads'][rid] = None if found is None else found.read_bytes().decode()
from agent_py_agent.agent.gateway_parts.recovery import repair_gateway_terminal_projections
projected, errors = repair_gateway_terminal_projections(paths, agent=None, full_scan=True)
out['projected'] = projected
out['repair_errors'] = [str(e.get('error_code') or e.get('reason') or e)[:120] for e in errors]
try:
    from agent_py_agent.agent.gateway_parts.runtime_file_retention import compact_legacy_gateway_terminal_slice
except ImportError:
    compact_legacy_gateway_terminal_slice = None
if compact_legacy_gateway_terminal_slice is not None:
    for _ in range(50):
        report = compact_legacy_gateway_terminal_slice(paths, now=buf['now'], max_ms=5000, unlink_grace_seconds=7 * 86400)
        out['errors'].extend(str(e.get('reason') or e)[:120] for e in report['errors'])
        if report['complete']:
            break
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
        assert (old / "agent_py_agent/agent/gateway_parts/recovery.py").is_file()
        yield {"1208": (tree, env), "1117": (old, {**env, "PYTHONPATH": str(old)})}


def _old(release, paths, rids, now):
    tree, base_env = release
    payload = {"root": str(paths.root), "rids": rids, "now": now}
    proc = subprocess.run([sys.executable, "-B", "-X", "gil=0", "-c", _OLD], cwd=tree, env=base_env,
                          input=json.dumps(payload), capture_output=True, text=True, timeout=300)
    assert proc.returncode == 0, proc.stderr[-3000:]
    return json.loads(proc.stdout.strip().splitlines()[-1])


def _hot_inventory(paths):
    # 回退后的旧版不能重跑请求或重新投影出待发结果：除旧版自己的索引/续点外，热目录不得多出文件。
    skip = {"archive", "projection_state"}
    return sorted(p.relative_to(paths.root).as_posix() for p in paths.root.rglob("*")
                  if p.is_file() and p.relative_to(paths.root).parts[0] not in skip
                  and not p.name.endswith(".lock"))


@pytest.mark.parametrize("release", ["1208", "1117"])
def test_rollback_reads_or_skips_packed_stream_without_rerun_or_resend(paths, releases, release):
    new = _request(paths, "new-turn")
    old = _request(paths, "old-stock", created_at=_ACTIVATED - 60, raw=_OLD_RAW)
    with _drained(paths):
        _pass(paths, _NOW + 8 * _DAY)
    # 自 bec289b16 起旧存量也和新流一样满七天进归档。
    assert not kept_exists(new) and not kept_exists(old)
    # 退回前先把网关库里的记录写回旧文件；旧版自己不读库。
    export_gateway(paths.root)
    before = _hot_inventory(paths)
    assert not any(name.startswith(("inbox/", "processing/")) for name in before)

    result = _old(releases[release], paths, ["new-turn", "old-stock"], _NOW + 9 * _DAY)
    kept_files.close_connections(paths.root, scope="gateway")
    assert result["reads"]["old-stock"] == _OLD_RAW.decode()
    if release == "1208":
        assert result["reads"]["new-turn"] == _RAW.decode()
        assert result["errors"] == []
    else:
        # 1117 不读冷段：新流看不到（主人已接受），但不报错。
        assert result["reads"]["new-turn"] is None
    assert result["projected"] == 0
    assert _hot_inventory(paths) == before
    # 重新升级：新版仍从冷段逐字节读回，旧存量原样。
    assert _read(paths, "new-turn") == _RAW and _read(paths, "old-stock") == _OLD_RAW
    with _drained(paths):
        _pass(paths, _NOW + 10 * _DAY)
    assert _read(paths, "new-turn") == _RAW and _read(paths, "old-stock") == _OLD_RAW
