"""E8 终态投影扫描提速的回归测试。

覆盖：
- 稳态（目录时间戳没变且已沿文件名追平目录末尾）不再全量 glob 终态目录：打桩计数证明；
- 未追平（积压多于每轮上限）时继续推进，直到追平后才允许跳过；
- 新终态文件出现（目录变化）后限定轮数内补齐投影；
- 每轮工作量上限（limit）；
- 崩溃场景：终态已写但投影缺失 / 标记被改坏 / 回执缺失，由启动全扫或低频全量复核补齐；
- 调用方（gateway_loops）启动后第一次投影扫描强制全量，之后走稳态节流。

背景：修复前 repair_gateway_terminal_projections 每 0.75 秒 sorted(glob("*.json")) 全部历史终态
（测试机几千个、本机生产约 4400 个），已确认完整的投影被永远循环复查。现在按"目录增删时间戳 +
游标追平状态"节流，1 小时低频全量复核兜住运行中被外部改坏的情况。
"""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path

import pytest

from agent_py_agent.agent.gateway_parts import (
    GatewayAskParams,
    _process_gateway_requests,
    gateway_paths,
    read_json_file,
    submit_gateway_ask,
    write_json_file,
)
from agent_py_agent.agent.gateway_parts.io import (
    gateway_request_fingerprint,
    read_json_file_report,
)
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.gateway_parts.recovery import (
    _terminal_projection_settled,
    repair_gateway_terminal_projections,
)
from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.cli import gateway_loops
from agent_py_agent.tests.test_gateway_admission_wait import _paths
from agent_py_agent.tests.test_gateway_dispatcher_resilience import _stub_dispatcher
from agent_py_agent.tests.test_local_store_gateway_recovery import (
    _ensure_gateway_dirs,
    _make_recovery_agent,
)

_CURSOR_RELATIVE = Path("projection_state") / "terminal_cursor.json"


@pytest.fixture(params=[False, True], ids=["files", "rows"])
def stored_in_db(request):
    with kept_files.writable_process_scope(request.param):
        yield request.param


def _cursor(paths):
    from agent_py_agent.agent.gateway_parts import recovery

    path = paths.root / _CURSOR_RELATIVE
    if kept_files.is_enabled(paths.root):
        return dict(recovery._KEPT_TERMINAL_CURSORS[path])
    return read_json_file(path)


def _replace_cursor(paths, cursor):
    from agent_py_agent.agent.gateway_parts import recovery

    path = paths.root / _CURSOR_RELATIVE
    if kept_files.is_enabled(paths.root):
        recovery._KEPT_TERMINAL_CURSORS[path] = cursor
    else:
        write_json_file(path, cursor)


def _submit_real_terminal(agent, paths) -> str:
    """走真实流程造一个完整终态请求（完成目录投影、回执、历史、标记都齐）。"""
    request_id, _request_path, _created = submit_gateway_ask(
        paths, params=GatewayAskParams(prompt="终态扫描样本", save=False)
    )
    assert _process_gateway_requests(agent, paths, worker_id="terminal-scan") == 1
    return request_id


def _copy_terminal_as(agent, paths, source_id: str, new_id: str) -> None:
    """经原提交/执行链生成独立终态，再移去投影模拟崩溃，不复制旧执行绑定。"""
    from agent_py_agent.agent.gateway_parts import request_client
    from agent_py_agent.agent.gateway_parts.request_binding import gateway_runtime_authority

    source = read_json_file(paths.terminal / f"{source_id}.json")
    # 仅固定新请求的编号；owner、claim、RuntimeDB与执行代次仍由原生产者签发。
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(request_client, "new_gateway_request_id", lambda: new_id)
        request_id, _, _ = submit_gateway_ask(
            paths, params=GatewayAskParams(prompt=source["prompt"], save=False),
        )
    assert request_id == new_id
    assert _process_gateway_requests(agent, paths, worker_id="terminal-scan") == 1
    payload = read_json_file(paths.terminal / f"{new_id}.json")
    binding = gateway_runtime_authority(payload, new_id)
    assert binding["request_id"] == new_id
    assert binding["gateway_execution_attempt_id"] == payload["execution_attempt_id"]
    assert binding != gateway_runtime_authority(source, source_id)
    _projection_path(paths, new_id).unlink()
    _marker_path(paths, new_id).unlink()
    (paths.responses / f"{new_id}.json").unlink()


def _seed_terminal_archive(agent, paths, copies: int) -> str:
    """真实终态 1 个 + 复制 copies 个待补副本，返回真实请求 id。"""
    request_id = _submit_real_terminal(agent, paths)
    for index in range(copies):
        _copy_terminal_as(agent, paths, request_id, f"gwreq-probe-{index:03d}")
    return request_id


def _warm_terminal_locks(paths) -> None:
    """先读一遍全部终态文件，让 <name>.json.lock sidecar 先落盘。

    锁文件是终态目录里的新条目；先创建它们，之后 repair 轮次之间的目录时间戳才稳定，
    测试才能证明"继续推进"来自游标的追平状态，而不是锁文件带来的目录变化。
    """
    for path in sorted(paths.terminal.glob("*.json")):
        read_json_file_report(path, context="tests.terminal_projection_scan.warm")


def _directory_stamp(directory: Path) -> tuple[int, int]:
    if kept_files.active_dir(directory) is not None:
        return kept_files.change_token(directory), 0
    stat = directory.stat()
    return (int(stat.st_mtime_ns), int(stat.st_size))


def _marker_path(paths, request_id: str) -> Path:
    return paths.root / "projection_state" / "terminal_complete" / f"{request_id}.json"


def _projection_path(paths, request_id: str) -> Path:
    payload = read_json_file(paths.terminal / f"{request_id}.json")
    ok = bool(payload.get("terminal_response", {}).get("ok"))
    return (paths.done if ok else paths.failed) / f"{request_id}.json"


def _terminal_file_stamp(path: Path) -> dict[str, int]:
    stat = path.stat()
    return {"size": int(stat.st_size), "mtime_ns": int(stat.st_mtime_ns)}


def _counting_terminal_glob(monkeypatch, paths) -> list[str]:
    """给 pathlib.Path.glob 打桩：只记录针对终态目录的调用，其余原样转发。"""
    calls: list[str] = []
    original = Path.glob

    def counting(self, pattern, *args, **kwargs):
        if str(self) == str(paths.terminal):
            calls.append(pattern)
        return original(self, pattern, *args, **kwargs)

    monkeypatch.setattr(Path, "glob", counting)
    return calls


# LLM: 单条终态结算受产品 2 秒收尾期限约束（gateway_terminal_cleanup_scope）。CI 负载下整段可超期：期限耗尽后取锁不再
#   尝试（"取锁超时"）或 IO 期限检查报"budget expired"，产品都记成可恢复的 BlockingIOError、不写完成标记，留给下一拍
#   修复（有期限的维护拍直接按 _retryable_recovery_io 延后）——这是合同内的延后，不是漏看。
#   被测的是"本拍看得见并补齐"：本拍若只因这种可恢复 IO 失败，按产品下一拍的口径再跑有界几拍；跳过、其它错误或
#   每拍都超期（注入的持续变慢）都原样交给断言。
# 函数用途: 跑一拍终态投影修复，只为收尾期限超期的可恢复失败补跑有界几拍，返回合并的补齐数与最后一拍的错误。
def _repair_round(paths, **options):
    projected, errors = repair_gateway_terminal_projections(paths, **options)
    for _ in range(4):
        if not errors or not all(_transient_io_failure(error) for error in errors):
            break
        more, errors = repair_gateway_terminal_projections(paths, **options)
        projected += more
    return projected, errors


def _transient_io_failure(error: dict) -> bool:
    return error.get("error_type") == "BlockingIOError" and error.get("recoverable") is True


def test_steady_state_skips_without_terminal_glob(monkeypatch, tmp_path):
    agent = _make_recovery_agent(tmp_path)
    paths = gateway_paths(agent)
    _ensure_gateway_dirs(paths)
    request_id = _seed_terminal_archive(agent, paths, copies=0)

    # 启动全扫建立游标；单个文件一轮即追平。负载下原请求的历史归档等收尾可超出期限、留给修复：
    #   按产品自己的完成判定定预期——已收尾的终态不得重投影，未收尾的只补这一次。
    settled = _terminal_projection_settled(paths, paths.terminal / f"{request_id}.json")
    projected, errors = _repair_round(paths, agent=agent, limit=16, full_scan=True)
    assert (projected, errors) == (0 if settled else 1, [])
    calls = _counting_terminal_glob(monkeypatch, paths)

    for _ in range(2):
        projected, errors = repair_gateway_terminal_projections(paths, agent=agent, limit=16)
        assert (projected, errors) == (0, [])

    assert calls == [], "稳态（目录时间戳没变且已追平）不允许再 glob 终态目录"
    assert _marker_path(paths, request_id).exists()


def test_new_terminal_file_is_projected_after_directory_change(tmp_path):
    agent = _make_recovery_agent(tmp_path)
    paths = gateway_paths(agent)
    _ensure_gateway_dirs(paths)
    request_id = _seed_terminal_archive(agent, paths, copies=0)
    repair_gateway_terminal_projections(paths, agent=agent, limit=16, full_scan=True)

    # 行模式必须核对真实标记。游标落在新请求后面时，新请求仍要补齐。
    assert kept_files.is_enabled(paths.root)
    cursor = _cursor(paths)
    assert cursor["caught_up"] is True
    _replace_cursor(paths, {**cursor, "last_name": "gwreq-probe-001.json"})
    _copy_terminal_as(agent, paths, request_id, "gwreq-probe-000")

    projected, errors = _repair_round(paths, agent=agent, limit=16)
    assert (projected, errors) == (1, [])
    assert _marker_path(paths, "gwreq-probe-000").exists()
    assert _projection_path(paths, "gwreq-probe-000").exists()
    assert _cursor(paths)["caught_up"] is True


# LLM: 真实终态跨页改用SQL keyset；保留原每轮数量、总修复数与追平合同，并禁止旧glob。
# 函数用途: 验证有界页与持久keyset定位，不再要求复用完整目录名称元组。
def test_backlog_drains_across_rounds_with_stable_directory_stamp(tmp_path, monkeypatch, stored_in_db):
    from agent_py_agent.agent.gateway_parts import recovery

    agent = _make_recovery_agent(tmp_path)
    paths = gateway_paths(agent)
    _ensure_gateway_dirs(paths)
    request_id = _seed_terminal_archive(agent, paths, copies=5)
    _warm_terminal_locks(paths)
    stamp = _directory_stamp(paths.terminal)
    calls = _counting_terminal_glob(monkeypatch, paths)
    seeks = []

    original_page = recovery.RecoveryPendingIndex.page_with_terminal_work_state

    # LLM: 页与游标来自产品，不改查询结果或终态证明。
    # 函数用途: 记录每轮真实keyset条件及候选数量。
    def seek(index, **options):
        page, work = original_page(index, **options)
        seeks.append((options["after"], options["limit"], len(page)))
        return page, work

    monkeypatch.setattr(recovery.RecoveryPendingIndex, "page_with_terminal_work_state", seek)

    rounds: list[tuple[int, int, bool]] = []
    for _ in range(3):
        projected, errors = repair_gateway_terminal_projections(paths, agent=agent, limit=2)
        rounds.append((projected, len(errors), _directory_stamp(paths.terminal) == stamp))

    # 文件首轮还要核对已完成原件，库里这一行随完成标记结清，待核页只剩五项。
    assert kept_files.is_enabled(paths.root) is stored_in_db
    if stored_in_db:
        assert rounds == [(2, 0, True), (2, 0, True), (1, 0, True)]
        assert seeks == [("", 2, 2), ("gwreq-probe-001", 2, 2), ("gwreq-probe-003", 2, 1)]
    else:
        assert rounds == [(1, 0, True), (2, 0, True), (2, 0, True)]
        assert seeks == [("", 2, 2), ("gwreq-probe-000", 2, 2), ("gwreq-probe-002", 2, 2)]
    assert all(_marker_path(paths, f"gwreq-probe-{index:03d}").exists() for index in range(5))
    cursor = _cursor(paths)
    assert cursor["caught_up"] is True
    assert calls == [], "包括首次迁移在内均不允许全量glob"
    assert all(len(value[1]) <= 128 for value in recovery._TERMINAL_CANDIDATES_CACHE.values())

    # 追平后恢复稳态跳过。
    projected, errors = repair_gateway_terminal_projections(paths, agent=agent, limit=2)
    assert (projected, errors) == (0, [])
    assert calls == []

    # 只预热新文件的真实读锁，不用glob辅助函数污染产品枚举计数。
    new_id = "gwreq-probe-005"
    _copy_terminal_as(agent, paths, request_id, new_id)
    read_json_file_report(paths.terminal / f"{new_id}.json", context="tests.terminal_projection_scan.warm")
    assert _directory_stamp(paths.terminal) != stamp
    projected, errors = _repair_round(paths, agent=agent, limit=2)
    assert (projected, errors) == (1, [])
    assert calls == [], "新canonical的写前责任首轮可见，无需全目录重枚举"
    for _ in range(3):
        _projected, errors = repair_gateway_terminal_projections(paths, agent=agent, limit=2)
        assert (_projected, errors) == (0, [])
    assert _marker_path(paths, new_id).exists()
    assert _projection_path(paths, new_id).exists()
    assert _cursor(paths)["caught_up"] is True
    assert calls == []


def test_round_limit_caps_files_examined_per_call(tmp_path, stored_in_db):
    agent = _make_recovery_agent(tmp_path)
    paths = gateway_paths(agent)
    _ensure_gateway_dirs(paths)
    _seed_terminal_archive(agent, paths, copies=5)
    _warm_terminal_locks(paths)

    per_round: list[tuple[int, int]] = []
    for _ in range(3):
        projected, errors = repair_gateway_terminal_projections(paths, agent=agent, limit=3)
        per_round.append((projected, len(errors)))

    assert kept_files.is_enabled(paths.root) is stored_in_db
    assert per_round == ([(3, 0), (2, 0), (0, 0)] if stored_in_db else [(2, 0), (3, 0), (0, 0)])


def test_missing_projection_is_repaired_on_startup_full_scan(tmp_path):
    agent = _make_recovery_agent(tmp_path)
    paths = gateway_paths(agent)
    _ensure_gateway_dirs(paths)
    request_id = _submit_real_terminal(agent, paths)
    projection = _projection_path(paths, request_id)
    marker = _marker_path(paths, request_id)
    assert projection.exists() and marker.exists()

    # 崩溃残留：终态已写，投影和标记缺失。
    projection.unlink()
    marker.unlink()

    projected, errors = _repair_round(
        paths, agent=agent, limit=16, full_scan=True
    )
    assert (projected, errors) == (1, [])
    assert projection.exists()
    assert marker.exists()


# LLM: 已知键有界审计更早发现丢投影；小时到期仍只能通过原修复链补齐。
# 函数用途: 验证普通审计及强制复核均修复真实缺失，不固定旧完整目录缓存的等待时间。
def test_missing_projection_is_repaired_by_low_frequency_rescan(tmp_path):
    agent = _make_recovery_agent(tmp_path)
    paths = gateway_paths(agent)
    _ensure_gateway_dirs(paths)
    request_id = _submit_real_terminal(agent, paths)
    repair_gateway_terminal_projections(paths, agent=agent, limit=16, full_scan=True)

    projection = _projection_path(paths, request_id)
    marker = _marker_path(paths, request_id)
    projection.unlink()
    marker.unlink()

    # canonical目录时间戳不变，有界已知键审计仍能发现marker/投影变化。
    projected, errors = _repair_round(paths, agent=agent, limit=16)
    assert (projected, errors) == (1, [])
    assert projection.exists() and marker.exists()
    projection.unlink()
    marker.unlink()

    # 推进游标里的全量复核时间（模拟 1 小时窗口到期）→ 必须补齐。
    cursor = _cursor(paths)
    cursor["full_scan_at"] = time.time() - 3700.0
    _replace_cursor(paths, cursor)

    projected, errors = _repair_round(paths, agent=agent, limit=16)
    assert (projected, errors) == (1, [])
    assert projection.exists()
    assert marker.exists()


def test_corrupt_marker_is_repaired_on_full_scan(tmp_path):
    agent = _make_recovery_agent(tmp_path)
    paths = gateway_paths(agent)
    _ensure_gateway_dirs(paths)
    request_id = _submit_real_terminal(agent, paths)
    marker = _marker_path(paths, request_id)
    payload = read_json_file(marker)
    payload["canonical_stamp"] = {"size": 0, "mtime_ns": 0}
    write_json_file(marker, payload)

    projected, errors = _repair_round(
        paths, agent=agent, limit=16, full_scan=True
    )
    assert (projected, errors) == (1, [])
    fixed = read_json_file(marker)
    assert fixed["canonical_stamp"] == _terminal_file_stamp(
        paths.terminal / f"{request_id}.json"
    )


def test_missing_response_receipt_is_repaired_on_full_scan(tmp_path):
    agent = _make_recovery_agent(tmp_path)
    paths = gateway_paths(agent)
    _ensure_gateway_dirs(paths)
    request_id = _submit_real_terminal(agent, paths)
    response_path = paths.responses / f"{request_id}.json"
    original = read_json_file(response_path)
    response_path.unlink()

    projected, errors = _repair_round(
        paths, agent=agent, limit=16, full_scan=True
    )
    assert (projected, errors) == (1, [])
    assert response_path.exists()
    assert read_json_file(response_path) == original


def test_first_projection_tick_forces_full_scan_then_steady(monkeypatch, tmp_path):
    paths = _paths(tmp_path)
    dispatcher = _stub_dispatcher(paths, [], threading.Event())
    dispatcher._terminal_projection_startup = True
    seen: list[bool] = []

    def fake_repair(*_args, **kwargs):
        seen.append(bool(kwargs.get("full_scan")))
        return (0, [])

    monkeypatch.setattr(
        gateway_loops, "repair_gateway_terminal_projections", fake_repair
    )
    dispatcher._project_terminals_once()
    dispatcher._project_terminals_once()

    assert seen == [True, False], (
        "启动后的第一次投影扫描必须全量（崩溃恢复保证）；之后交给稳态节流。"
        "撤修复：首次也不全量，崩溃残留永远等不到补齐"
    )


@kept_files.writable_process_scope(False)
def test_legacy_wrapped_cursor_cannot_hide_new_prefix(tmp_path, monkeypatch):
    from agent_py_agent.agent.gateway_parts import recovery

    # 规范写者只给 requests/terminal 登记新版本，临时目录也要走相同的写前责任入口。
    paths = gateway_paths_from_root(tmp_path)
    terminal = paths.terminal
    terminal.mkdir(parents=True)
    repaired = set()
    new_id = "gwreq-prefix-009a"
    for index in range(100):
        name = f"gwreq-prefix-{index:03d}"
        write_json_file(terminal / f"{name}.json", {"id": name})

    def marker(_paths, canonical):
        return canonical.stem != new_id or canonical.stem in repaired

    def repair(_paths, _canonical, request_id, **_kwargs):
        repaired.add(request_id)

    monkeypatch.setattr(recovery, "_terminal_projection_marker_matches", marker)
    monkeypatch.setattr(recovery, "_recover_committed_terminal_processing", repair)
    assert not kept_files.is_enabled(paths.root)
    cursor_path = tmp_path / _CURSOR_RELATIVE
    for _ in range(20):
        repair_gateway_terminal_projections(paths, agent=None, limit=16)
        if read_json_file(cursor_path).get("caught_up"):
            break
    cursor = read_json_file(cursor_path)
    assert cursor["caught_up"] is True
    cursor["last_name"] = "gwreq-prefix-011.json"
    write_json_file(cursor_path, cursor)
    write_json_file(terminal / f"{new_id}.json", {"id": new_id})
    for _ in range(20):
        repair_gateway_terminal_projections(paths, agent=None, limit=16)
        if read_json_file(cursor_path).get("caught_up"):
            break
    assert new_id in repaired
    assert read_json_file(cursor_path)["caught_up"] is True


def test_changed_directory_does_not_starve_previous_backlog(tmp_path, monkeypatch, stored_in_db):
    from agent_py_agent.agent.gateway_parts import recovery

    paths = gateway_paths_from_root(tmp_path)
    terminal = paths.terminal
    terminal.mkdir(parents=True)
    repaired = set()
    for index in range(100):
        name = f"gwreq-backlog-{index:03d}"
        write_json_file(terminal / f"{name}.json", {"id": name})

    def repair(_paths, _canonical, request_id, **_kwargs):
        repaired.add(request_id)

    monkeypatch.setattr(recovery, "_terminal_projection_marker_matches", lambda _paths, canonical: canonical.stem in repaired)
    monkeypatch.setattr(recovery, "_recover_committed_terminal_processing", repair)
    for index in range(12):
        name = f"gwreq-added-{index:03d}"
        write_json_file(terminal / f"{name}.json", {"id": name})
        repair_gateway_terminal_projections(paths, agent=None, limit=16)
    assert kept_files.is_enabled(paths.root) is stored_in_db
    assert "gwreq-backlog-099" in repaired


# LLM: 仅准备临时目录与候选JSON；缓存测试另行将marker匹配置为真，不模拟业务执行或授予恢复权限。
# 函数用途: 为有界候选缓存测试提供小型真实文件目录。
def _opt6_scan_paths(root):
    from types import SimpleNamespace

    terminal = root / "terminal"
    terminal.mkdir(parents=True)
    (terminal / "gwreq-000.json").write_text('{"id":"gwreq-000"}', encoding="utf-8")
    return SimpleNamespace(root=root, terminal=terminal)


# LLM: 调用真实分页入口装入33个目录；只替换投影完成判定，缓存和glob都由产品实现管理。
# 函数用途: 验证缓存最多32个目录，最早目录被逐出后再次请求确实重枚举。
def test_opt6_terminal_candidate_cache_is_bounded(tmp_path, monkeypatch):
    from agent_py_agent.agent.gateway_parts import recovery

    cache = {}
    monkeypatch.setattr(recovery, "_TERMINAL_CANDIDATES_CACHE", cache, raising=False)
    monkeypatch.setattr(recovery, "_terminal_projection_marker_matches", lambda *_args: True)
    paths = [_opt6_scan_paths(tmp_path / str(index)) for index in range(33)]
    calls = _counting_terminal_glob(monkeypatch, paths[0])
    for item in paths:
        assert repair_gateway_terminal_projections(item, agent=None, full_scan=True) == (0, [])
    assert len(cache) == 32
    assert paths[0].terminal not in cache and paths[-1].terminal in cache
    assert repair_gateway_terminal_projections(paths[0], agent=None, full_scan=True) == (0, [])
    assert calls == []
    assert all(len(value[1]) <= 128 for value in cache.values())
    assert len(cache) == 32


# LLM: stamp未知时不能借旧缓存或误命中稳态跳过；只在首次预热使用full_scan，后续走默认入口。
# 函数用途: 验证缺少目录代次时移除旧缓存，追平后新增文件仍逐次重新枚举。
def test_opt6_unknown_stamp_discards_terminal_candidate_cache(tmp_path, monkeypatch):
    from agent_py_agent.agent.gateway_parts import recovery

    paths = _opt6_scan_paths(tmp_path)
    cache = {}
    monkeypatch.setattr(recovery, "_TERMINAL_CANDIDATES_CACHE", cache, raising=False)
    monkeypatch.setattr(recovery, "_terminal_projection_marker_matches", lambda *_args: True)
    calls = _counting_terminal_glob(monkeypatch, paths)
    assert repair_gateway_terminal_projections(paths, agent=None, full_scan=True) == (0, [])
    assert paths.terminal in cache
    monkeypatch.setattr(recovery, "_terminal_directory_stamp", lambda _directory: None)
    for index in range(2):
        request_id = f"gwreq-new-{index}"
        (paths.terminal / f"{request_id}.json").write_text(json.dumps({"id": request_id}), encoding="utf-8")
        assert repair_gateway_terminal_projections(paths, agent=None) == (0, [])
        assert paths.terminal not in cache
    assert calls == []


# LLM: 空目录候选也是可复用的不可变快照，但持久游标不得保留已消失的last_name。
# 函数用途: 验证空目录清空旧游标，并在代次稳定时复用空候选。
def test_opt6_empty_terminal_candidates_reset_cursor_and_are_cached(tmp_path, monkeypatch):
    from agent_py_agent.agent.gateway_parts import recovery

    paths = _opt6_scan_paths(tmp_path)
    (paths.terminal / "gwreq-000.json").unlink()
    monkeypatch.setattr(recovery, "_TERMINAL_CANDIDATES_CACHE", {}, raising=False)
    write_json_file(paths.root / _CURSOR_RELATIVE, {"last_name": "gwreq-old.json", "caught_up": False})
    calls = _counting_terminal_glob(monkeypatch, paths)
    assert repair_gateway_terminal_projections(paths, agent=None, full_scan=True) == (0, [])
    cursor = read_json_file(paths.root / _CURSOR_RELATIVE)
    assert cursor["last_name"] == "" and cursor["caught_up"] is False
    assert repair_gateway_terminal_projections(paths, agent=None, full_scan=True) == (0, [])
    assert read_json_file(paths.root / _CURSOR_RELATIVE)["caught_up"] is True
    assert calls == []


def test_terminal_copy_cannot_reuse_source_runtime_authority(tmp_path):
    """保留旧失败输入作反例：改编号和指纹不等于取得另一回合的执行绑定。"""
    agent = _make_recovery_agent(tmp_path)
    paths = gateway_paths(agent)
    _ensure_gateway_dirs(paths)
    source_id = _submit_real_terminal(agent, paths)
    source_path = paths.terminal / f"{source_id}.json"
    source_bytes = source_path.read_bytes()
    payload = json.loads(source_bytes)
    request_id = "gwreq-stale-binding"
    payload["id"] = request_id
    payload["terminal_response"]["id"] = request_id
    claim = payload.get("conversation_claim")
    if isinstance(claim, dict):
        claim["request_id"] = request_id
        claim["task_id"] = f"gateway:{request_id}"
    payload["request_fingerprint"] = gateway_request_fingerprint(payload, request_id)
    assert payload["runtime_authority"]["request_id"] == source_id
    canonical = paths.terminal / f"{request_id}.json"
    write_json_file(canonical, payload)
    rejected_bytes = canonical.read_bytes()

    projected, errors = repair_gateway_terminal_projections(paths, agent=agent, full_scan=True)
    assert projected == 0 and len(errors) == 1
    assert errors[0]["error_type"] == "ConversationPersistenceError"
    assert not _marker_path(paths, request_id).exists()
    assert not _projection_path(paths, request_id).exists()
    assert not (paths.responses / f"{request_id}.json").exists()
    assert source_path.read_bytes() == source_bytes and canonical.read_bytes() == rejected_bytes
