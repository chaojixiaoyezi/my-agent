"""WB-P1：四份共享 global_index 只有一个宿主级压缩者。

各 owner 的 global_indexes 通道只做本 owner 的位置引用对账；owners / active_tasks / active_runs / active_agents 的
物理压缩由 home_index_compact.run_global_index_compaction_slice 承担：global_index 目录下自己的游标、失败退避与
非阻塞选举锁，Gateway 维护拍与 CLI 维护入口推进同一份游标，在任何 owner 的 maintenance.json 锁之外执行。
提交阶段在共享追加锁外按片追平窗口期追加，锁内只接不超过一片的尾差并原子替换。
"""
from __future__ import annotations

import json
import os
import time
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.common import json_io
from agent_py_agent.agent.io import sqlite_pool
from agent_py_agent.agent.user_space import home_index_compact as compact
from agent_py_agent.agent.user_space.home_index_rebuild import (
    maintain_home_indexes_lane,
    reconcile_home_index_page,
)
from agent_py_agent.agent.user_space.home_indexes import (
    INDEX_KEY_FIELDS_BY_FILE,
    TaskIndexRef,
    register_task_ref,
)
from agent_py_agent.agent.user_space.home_layout import ensure_my_agent_home
from agent_py_agent.agent.user_space.owner_maintenance import maybe_run_cli_owner_maintenance
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity, ensure_owner_home
from agent_py_agent.agent.user_space.storage_lanes import StorageLaneBudget, validate_lane_receipt
from agent_py_agent.cli import gateway_loops

pytestmark = pytest.mark.skipif(compact.fcntl is None, reason="POSIX flock required")

SHARED = ("owners.jsonl", "active_tasks.jsonl", "active_runs.jsonl", "active_agents.jsonl")
# 测试用的一片字节预算（retention_scan_slice_bytes），让几十行的索引也要跨多页。
SLICE = 4096


# 函数用途: 生成某份共享索引里一行合法记录（含该文件自己的 key 字段）。
def _row(name: str, owner: str, n: int, version: int) -> bytes:
    if name == "owners.jsonl":
        row = {"owner_id": f"{owner}-{n}", "owner_home": f"/nonexistent/{owner}-{n}"}
    elif name == "active_tasks.jsonl":
        row = {"owner_id": owner, "task_id": f"t{n}", "task_path": f"/nonexistent/{owner}/t{n}"}
    elif name == "active_runs.jsonl":
        row = {"owner_id": owner, "run_id": f"r{n}", "task_id": f"t{n}",
               "run_path": f"/nonexistent/{owner}/r{n}/run.json"}
    else:
        row = {"owner_id": owner, "agent_id": f"a{n}"}
    row.update(status=f"v{version}", title="x" * 40)
    return (json.dumps(row, sort_keys=True) + "\n").encode()


# 函数用途: 按版本轮次交错生成历史：同一 key 的多个版本散布全文件；bad 为 (插入位置, 原始字节) 的坏行。
def _history(name: str, owners, keys: int, versions: int, bad=()) -> bytes:
    lines = [_row(name, owner, n, version) for version in range(versions) for owner in owners for n in range(keys)]
    for index, raw in bad:
        lines.insert(index, raw)
    return b"".join(lines)


# 函数用途: 读取侧语义的期望压缩结果：每个 key 只留最后一行（原字节、原顺序），解析不出完整 key 的行原样保留。
def _compacted(data: bytes, name: str) -> bytes:
    fields = INDEX_KEY_FIELDS_BY_FILE[name]
    lines = [raw + b"\n" for raw in data.split(b"\n")[:-1]]
    keys = []
    for raw in lines:
        try:
            record = json.loads(raw)
        except ValueError:
            record = None
        key = tuple(str(record.get(field) or "") for field in fields) if isinstance(record, dict) else None
        keys.append(key if key is not None and all(key) else None)
    last = {key: index for index, key in enumerate(keys) if key is not None}
    return b"".join(raw for index, (raw, key) in enumerate(zip(lines, keys)) if key is None or last[key] == index)


# 函数用途: 直接写入一份共享索引的历史字节。
def _seed(home, name: str, data: bytes) -> Path:
    path = home.global_index_dir / name
    path.write_bytes(data)
    return path


# 函数用途: 列出 global_index 目录里每份共享索引旁现存的分拍暂存 token。
def _stage_tokens(home) -> dict[str, set[str]]:
    found: dict[str, set[str]] = {}
    for entry in home.global_index_dir.iterdir():
        for name in SHARED:
            prefix = "." + name + "."
            if entry.name.startswith(prefix) and ".stage." in entry.name:
                found.setdefault(name, set()).add(entry.name[len(prefix):].split(".", 1)[0])
    return found


# 函数用途: 读宿主压缩通道落盘的状态；不存在时为空。
def _lane(home) -> dict:
    path = home.global_index_dir / "compaction_lane.json"
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}


# 函数用途: 列出某个 token 的整组暂存文件名。
def _group(path: Path, token: str) -> list[str]:
    return sorted(item.name for item in path.parent.iterdir() if item.name.startswith(f".{path.name}.{token}."))


# 函数用途: 另开一个描述符非阻塞试排他 flock；拿不到即有人（含本进程别的描述符）正持有该锁。
def _held(lock: Path) -> bool:
    try:
        fd = os.open(lock, os.O_RDWR)
    except FileNotFoundError:
        return False
    try:
        compact.fcntl.flock(fd, compact.fcntl.LOCK_EX | compact.fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    finally:
        os.close(fd)
    return False


# 函数用途: 维护用配置：既有扫描预算键取小值，让分拍跨多页。
def _config():
    return SimpleNamespace(owner_maintenance_scan_interval_seconds=60, owner_agent_pool_max_agents=64,
                           retention_scan_slice_entries=128, retention_scan_slice_bytes=SLICE,
                           retention_scan_slice_ms=1000)


# LLM: 与 test_issues_w14_lane_wiring_e2e 同一夹具手法：只替换 Gateway 上下文取 Agent 与本模块单调时钟（越过启动保护），
#   owner 分页、due 判定、owner 维护与宿主压缩通道全部真实。
# 函数用途: 构造一个真实的 Gateway owner 维护控制器。
def _controller(home, monkeypatch, config):
    agent = SimpleNamespace(home_paths=home, config=config)
    monkeypatch.setattr(gateway_loops, "_gateway_agent_from_context", lambda context: agent)
    clock = SimpleNamespace(now=1000.0)
    proxy = SimpleNamespace(**vars(gateway_loops.time))
    proxy.monotonic = lambda: clock.now
    monkeypatch.setattr(gateway_loops, "time", proxy)
    controller = gateway_loops._GatewayOwnerMaintenanceController(SimpleNamespace())
    clock.now += gateway_loops.STARTUP_GRACE_WINDOW_SECONDS + 1
    return controller


# 函数用途: 由真实写者追加一批唯一 key 的任务引用，返回这批追加的原字节。
def _append_tasks(home, path: Path, prefix: str, count: int) -> bytes:
    start = path.stat().st_size
    for index in range(count):
        register_task_ref(home, TaskIndexRef(owner_id="local/peer", task_id=f"{prefix}-{index}",
                                             task_path=f"/nonexistent/{prefix}-{index}", status="active",
                                             title=prefix * 8))
    with path.open("rb") as source:
        source.seek(start)
        return source.read()


def test_owner_ticks_stage_nothing_and_host_lane_compacts_all_four_outside_owner_locks(tmp_path, monkeypatch):
    home = ensure_my_agent_home(tmp_path / "home")
    others = [ensure_owner_home(home.root, OwnerIdentity.provider_user("feishu", f"ou-{index}")) for index in range(3)]
    ids = ["local/main", *(owner.owner_id for owner in others)]
    seeded = {
        "owners.jsonl": _history("owners.jsonl", ids, 2, 3, bad=((3, b"not json\n"),)),
        "active_tasks.jsonl": _history("active_tasks.jsonl", ids, 6, 4),
        "active_runs.jsonl": _history("active_runs.jsonl", ids, 6, 4),
        "active_agents.jsonl": _history("active_agents.jsonl", ids, 3, 3, bad=((5, b'{"agent_id": "orphan"}\n'),)),
    }
    for name, data in seeded.items():
        _seed(home, name, data)
    monkeypatch.setattr(compact, "COMPACT_MIN_BYTES", 1)
    locks = [home.owner_home_dir / "data" / "maintenance.json.lock",
             *(owner.home_dir / "data" / "maintenance.json.lock" for owner in others)]
    pages = []
    real_page = compact.compact_index_page

    def observed_page(target, **kwargs):
        pages.append((Path(target).name, [_held(lock) for lock in locks]))
        return real_page(target, **kwargs)

    monkeypatch.setattr(compact, "compact_index_page", observed_page)
    controller = _controller(home, monkeypatch, _config())
    now = time.time()
    for tick in range(160):
        controller.tick(now=now + tick)
        lane = _lane(home)
        active = lane.get("cursor", {}).get("token")
        for name, tokens in _stage_tokens(home).items():
            # 任何时刻至多一组暂存，且只能是宿主通道游标里的那一组：owner 维护不开分拍暂存。
            assert name == lane.get("file") and tokens == {active}, (tick, name, tokens, lane)
        if not active and all((home.global_index_dir / name).read_bytes() == _compacted(data, name)
                              for name, data in seeded.items()):
            break
    else:
        pytest.fail(f"宿主级压缩未在有界拍数内完成: {_lane(home)}")
    assert {name for name, _ in pages} == set(SHARED)
    assert not any(any(held) for _, held in pages), "共享索引压缩发生在 owner 的 maintenance.json 锁内"
    assert not _stage_tokens(home)


def test_cli_entry_compacts_owner_and_agent_indexes_keeping_bad_lines_verbatim(tmp_path, monkeypatch):
    home = ensure_my_agent_home(tmp_path / "home")
    ids = ["local/main", "providers/feishu/users/ou-a"]
    bad = {"owners.jsonl": (b"not json\n", b"[1, 2]\n", b'{"owner_id": ""}\n'),
           "active_agents.jsonl": (b'{"agent_id": "orphan"}\n', b"{broken\n")}
    seeded = {
        "owners.jsonl": _history("owners.jsonl", ids, 3, 4, bad=tuple(zip((0, 7, 12), bad["owners.jsonl"]))),
        "active_agents.jsonl": _history("active_agents.jsonl", ids, 4, 4,
                                        bad=tuple(zip((5, 20), bad["active_agents.jsonl"]))),
    }
    for name, data in seeded.items():
        _seed(home, name, data)
    monkeypatch.setattr(compact, "COMPACT_MIN_BYTES", 1)
    agent = SimpleNamespace(home_paths=home)
    now = time.time()
    for call in range(64):
        maybe_run_cli_owner_maintenance(agent, now=now + call)
        if not _lane(home).get("cursor") and all(
                (home.global_index_dir / name).read_bytes() == _compacted(data, name) for name, data in seeded.items()):
            break
    else:
        pytest.fail(f"CLI 维护入口没有推完 owners/active_agents 的压缩: {_lane(home)}")
    for name, data in seeded.items():
        result = (home.global_index_dir / name).read_bytes()
        assert len(result) < len(data)
        for raw in bad[name]:
            assert result.count(raw) == 1, (name, raw)
    assert not _stage_tokens(home)


def test_sustained_appends_converge_and_shared_lock_copies_at_most_one_slice(tmp_path, monkeypatch):
    home = replace(ensure_my_agent_home(tmp_path / "home"), owner_id="local/main")
    seed = _history("active_tasks.jsonl", ["local/main", "local/peer"], 16, 6)
    path = _seed(home, "active_tasks.jsonl", seed)
    locked = []
    real_copy_tail = compact._copy_tail

    def observed_copy_tail(target, tmp, prefix_len):
        locked.append(Path(target).stat().st_size - prefix_len)
        return real_copy_tail(target, tmp, prefix_len)

    monkeypatch.setattr(compact, "_copy_tail", observed_copy_tail)
    appended, cursor = [], {}
    for page in range(400):
        receipt = compact.compact_index_page(path, cursor=cursor,
                                             budget=StorageLaneBudget(None, SLICE, time.monotonic() + 5))
        assert not receipt.get("errors"), receipt
        assert receipt["bytes"] <= SLICE, receipt
        cursor = receipt["cursor"]
        if receipt["complete"]:
            break
        # 每页之间由真实写者追加约 1.3 KB（低于一片），整轮累计远超一片。
        appended.append(_append_tasks(home, path, f"tail{page}", 5))
    else:
        pytest.fail("持续追加下分拍压缩未收敛")
    tail = b"".join(appended)
    assert max(len(chunk) for chunk in appended) < SLICE < 2 * SLICE < len(tail)
    assert path.read_bytes() == _compacted(seed, "active_tasks.jsonl") + tail
    assert locked and max(locked) <= SLICE


def test_burst_between_commit_stat_and_lock_is_caught_up_without_error(tmp_path):
    home = replace(ensure_my_agent_home(tmp_path / "home"), owner_id="local/main")
    seed = _history("active_tasks.jsonl", ["local/main"], 10, 3)
    path = _seed(home, "active_tasks.jsonl", seed)
    burst = []

    def append_burst_then_commit(operation):
        # 提交页已追平（stat 时没有尾差）；拿共享锁之前由真实写者突发追加超过一片的合法行。
        if not burst:
            burst.append(_append_tasks(home, path, "burst", 40))
            assert len(burst[0]) > SLICE
        return operation()

    cursor = {}
    for _ in range(64):
        receipt = compact.compact_index_page(path, cursor=cursor, budget=StorageLaneBudget(16, SLICE, None),
                                             commit_transition=append_burst_then_commit)
        assert not receipt.get("errors"), receipt
        cursor = receipt["cursor"]
        if receipt["complete"]:
            break
    else:
        pytest.fail("突发追加后分拍压缩未完成")
    assert burst
    assert path.read_bytes() == _compacted(seed, "active_tasks.jsonl") + burst[0]


def test_bytes_bound_pages_keep_rows_that_do_not_fit_the_page_remainder(tmp_path):
    home = replace(ensure_my_agent_home(tmp_path / "home"), owner_id="local/main")
    seed = _history("active_runs.jsonl", ["local/main", "local/peer"], 20, 2)
    path = _seed(home, "active_runs.jsonl", seed)
    cursor = {}
    for _ in range(200):
        receipt = compact.compact_index_page(path, cursor=cursor, budget=StorageLaneBudget(None, 1024, None))
        assert not receipt.get("errors"), receipt
        assert receipt["bytes"] <= 1024, receipt
        cursor = receipt["cursor"]
        if receipt["complete"]:
            break
    else:
        pytest.fail("字节预算分拍压缩未完成")
    assert path.read_bytes() == _compacted(seed, "active_runs.jsonl")


def test_host_cursor_survives_new_controller_while_base_owner_maintenance_is_disabled(tmp_path, monkeypatch):
    home = ensure_my_agent_home(tmp_path / "home")
    policy = json.loads(home.owner_retention_json.read_text(encoding="utf-8"))
    policy["maintenance_enabled"] = False
    home.owner_retention_json.write_text(json.dumps(policy), encoding="utf-8")
    for name in SHARED:
        _seed(home, name, b"")
    seed = _history("active_runs.jsonl", ["local/main", "local/peer"], 10, 4)
    path = _seed(home, "active_runs.jsonl", seed)
    monkeypatch.setattr(compact, "COMPACT_MIN_BYTES", 1)
    now = time.time()
    _controller(home, monkeypatch, _config()).tick(now=now)
    first = _lane(home)
    assert first.get("file") == "active_runs.jsonl" and first["cursor"]["token"], first
    token = first["cursor"]["token"]
    restarted = _controller(home, monkeypatch, _config())
    for tick in range(1, 80):
        restarted.tick(now=now + tick)
        lane = _lane(home)
        if lane.get("cursor"):
            assert lane["cursor"]["token"] == token, "新控制器实例没有沿用落盘的宿主游标"
        elif path.read_bytes() == _compacted(seed, "active_runs.jsonl"):
            break
    else:
        pytest.fail(f"重建控制器后宿主压缩未完成: {_lane(home)}")
    assert not _stage_tokens(home)


def test_second_compactor_is_a_no_op_while_the_election_lock_is_held(tmp_path, monkeypatch):
    home = ensure_my_agent_home(tmp_path / "home")
    seeded = {name: _history(name, ["local/main", "local/peer"], 4, 3) for name in SHARED}
    for name, data in seeded.items():
        _seed(home, name, data)
    monkeypatch.setattr(compact, "COMPACT_MIN_BYTES", 1)
    lock = home.global_index_dir / "compaction_lane.json.lock"
    fd = os.open(lock, os.O_RDWR | os.O_CREAT, 0o600)
    # 另一个描述符持有选举锁：等同另一个进程（Gateway 或另一个 CLI）正在推进。
    compact.fcntl.flock(fd, compact.fcntl.LOCK_EX)
    now = time.time()
    try:
        agent = SimpleNamespace(home_paths=home)
        for call in range(8):
            maybe_run_cli_owner_maintenance(agent, now=now + call)
            assert not _stage_tokens(home), call
            assert all((home.global_index_dir / name).read_bytes() == data for name, data in seeded.items())
        busy = compact.run_global_index_compaction_slice(home, now=now)
        assert validate_lane_receipt(busy) == busy
        assert busy["complete"] is False and busy["skipped"] == {"compactor_busy": 1}
        assert busy["deferred_reason"] == "global_index_compactor_busy"
        assert not _lane(home)
    finally:
        os.close(fd)
    progressed = compact.run_global_index_compaction_slice(home, now=now)
    assert progressed["cursor"]["file"] == "owners.jsonl", progressed
    assert set(_stage_tokens(home)) == {"owners.jsonl"}


def test_legacy_owner_cursors_complete_and_abandoned_stage_groups_are_reaped(tmp_path):
    home = replace(ensure_my_agent_home(tmp_path / "home"), owner_id="local/main")
    seeded = {name: _history(name, ["local/main", "local/peer"], 4, 3) for name in SHARED}
    for name, data in seeded.items():
        _seed(home, name, data)
    tasks = home.global_index_active_tasks_jsonl
    # 升级前 owner 通道留下的压缩游标：用真实分拍接口建出一组扫描到一半的暂存。
    legacy = compact.compact_index_page(tasks, cursor={}, budget=StorageLaneBudget(4, SLICE, None))
    token = legacy["cursor"]["token"]

    def lane_request(cursor):
        return SimpleNamespace(home=home, kind="global_indexes", include_global_indexes=True, cursor=cursor,
                               budget=StorageLaneBudget(128, SLICE, None), run_write=lambda operation: operation())

    for cursor in ({"compact": legacy["cursor"], "file": 0}, {"compact": {}, "file": 1}):
        receipt = validate_lane_receipt(maintain_home_indexes_lane(lane_request(cursor)))
        assert receipt["complete"] is True and receipt["cursor"] == {}, receipt
    assert tasks.read_bytes() == seeded["active_tasks.jsonl"]
    assert _stage_tokens(home) == {"active_tasks.jsonl": {token}}
    # 旧对账游标原样续扫，对账走完即本轮完成。
    first = reconcile_home_index_page(home, owner_id="local/main", limit=1)
    cursor = {"page": first["next_cursor"]}
    for _ in range(16):
        receipt = validate_lane_receipt(maintain_home_indexes_lane(lane_request(cursor)))
        if receipt["complete"]:
            assert receipt["cursor"] == {}
            break
        assert set(receipt["cursor"]) == {"page"}, receipt
        cursor = receipt["cursor"]
    else:
        pytest.fail("旧对账游标没有续扫到完成")
    assert _stage_tokens(home) == {"active_tasks.jsonl": {token}}
    # 被遗弃的旧暂存组（四份文件各一组，含锁文件与日志）满一个冷却期后由宿主通道清扫。
    for name, orphan in zip(SHARED, ("a", "b", "c", "d")):
        for suffix in compact._STAGE_SUFFIXES:
            (home.global_index_dir / f".{name}.{orphan * 32}{suffix}").write_bytes(b"x")
    old = time.time() - compact.COMPACT_COOLDOWN_SECONDS - 3600
    for entry in home.global_index_dir.iterdir():
        if ".stage." in entry.name:
            os.utime(entry, (old, old))
    maybe_run_cli_owner_maintenance(SimpleNamespace(home_paths=home), now=time.time())
    assert not _stage_tokens(home)


def test_stage_group_discarded_whole_on_generation_change_missing_stage_and_commit_identity_change(tmp_path):
    home = replace(ensure_my_agent_home(tmp_path / "home"), owner_id="local/main")
    seed = _history("active_tasks.jsonl", ["local/main", "local/peer"], 6, 3)
    path = _seed(home, "active_tasks.jsonl", seed)

    def budget():
        return StorageLaneBudget(16, SLICE, None)

    def swap(data):
        replacement = path.with_name("replacement.jsonl")
        replacement.write_bytes(data)
        replacement.replace(path)

    # 源被整体替换：下一页整组（staging、输出、日志、锁文件）都删，游标清空。
    first = compact.compact_index_page(path, cursor={}, budget=budget())
    token = first["cursor"]["token"]
    assert f".{path.name}.{token}.stage.lock" in _group(path, token)
    swap(seed)
    restarted = compact.compact_index_page(path, cursor=first["cursor"], budget=budget())
    assert restarted["cursor"] == {}, restarted
    assert restarted["deferred_reason"] == "compaction_source_generation_changed_restart_scan"
    assert _group(path, token) == []

    # staging 被删：整组连同锁文件一起删，游标清空。
    first = compact.compact_index_page(path, cursor={}, budget=budget())
    token = first["cursor"]["token"]
    path.with_name(f".{path.name}.{token}.stage.sqlite3").unlink()
    missing = compact.compact_index_page(path, cursor=first["cursor"], budget=budget())
    assert missing["cursor"] == {} and missing["deferred_reason"] == "compaction_staging_missing_restart_scan"
    assert _group(path, token) == []

    # 提交时 stat 与拿共享锁之间源被替换：本轮作废、游标清空（不带错误留住旧游标），整组删除，替换后的内容原样保留。
    cursor = {}
    for _ in range(32):
        cursor = compact.compact_index_page(path, cursor=cursor, budget=budget())["cursor"]
        if cursor.get("phase") == "commit":
            break
    else:
        pytest.fail("未进入提交阶段")
    token = cursor["token"]
    replaced = _history("active_tasks.jsonl", ["local/other"], 2, 1)

    def replace_before_lock(operation):
        swap(replaced)
        return operation()

    receipt = compact.compact_index_page(path, cursor=cursor, budget=budget(), commit_transition=replace_before_lock)
    assert validate_lane_receipt(receipt) == receipt
    assert receipt["cursor"] == {} and not receipt.get("errors"), receipt
    assert receipt["deferred_reason"] == "compaction_source_generation_changed_restart_scan"
    assert path.read_bytes() == replaced
    assert _group(path, token) == []


def test_failing_files_back_off_while_the_other_files_complete(tmp_path, monkeypatch):
    home = ensure_my_agent_home(tmp_path / "home")
    seeded = {name: _history(name, ["local/main", "local/peer"], 4, 3) for name in SHARED}
    # owners.jsonl 中间夹一行超过整片字节预算的行：这份文件每一轮都会在同一位置报错。
    oversized = (json.dumps({"owner_id": "local/huge", "pad": "z" * (2 * SLICE)}) + "\n").encode()
    seeded["owners.jsonl"] += oversized + _row("owners.jsonl", "local/tail", 0, 0)
    for name, data in seeded.items():
        _seed(home, name, data)
    real_open = sqlite_pool.open_budgeted_sqlite

    def refuse_runs_staging(path, *args, **kwargs):
        # active_runs.jsonl 的暂存库打不开（页内异常）：同样只让这一份文件退避。
        if ".active_runs.jsonl." in str(path):
            raise OSError("sqlite capacity refused")
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr(sqlite_pool, "open_budgeted_sqlite", refuse_runs_staging)
    monkeypatch.setattr(compact, "COMPACT_MIN_BYTES", 1)
    config = _config()
    now = time.time()
    receipts = []
    healthy = ("active_tasks.jsonl", "active_agents.jsonl")
    for step in range(64):
        receipt = compact.run_global_index_compaction_slice(home, now=now + step, config=config)
        assert validate_lane_receipt(receipt) == receipt
        receipts.append(receipt)
        if not _lane(home).get("cursor") and all(
                (home.global_index_dir / name).read_bytes() == _compacted(seeded[name], name) for name in healthy):
            break
    else:
        pytest.fail(f"一份坏文件挡住了其它共享索引: {_lane(home)}")
    errors = [error for receipt in receipts for error in receipt.get("errors", ())]
    assert {(error["path"], error["code"]) for error in errors} == {
        ("owners.jsonl", "INDEX_COMPACT_ROW_EXCEEDS_SLICE_OR_INCOMPLETE"),
        ("active_runs.jsonl", "INDEX_COMPACTION_PAGE_FAILED"),
    }
    for name in ("owners.jsonl", "active_runs.jsonl"):
        assert (home.global_index_dir / name).read_bytes() == seeded[name]
    assert not _stage_tokens(home)
    failed = _lane(home)["failed"]
    assert set(failed) == {"owners.jsonl", "active_runs.jsonl"}
    retry_after = max(entry["retry_after"] for entry in failed.values())
    assert retry_after <= now + len(receipts) + compact.COMPACT_COOLDOWN_SECONDS
    # 退避期内不再挑它们。
    quiet = compact.run_global_index_compaction_slice(home, now=min(entry["retry_after"] for entry in failed.values()) - 1,
                                                       config=config)
    assert quiet == {"cursor": {}, "complete": True, "items": 0, "bytes": 0}
    # 退避期满后按原次序重试（owners.jsonl 的超片行仍在，再次报错并重新退避）。
    retried = compact.run_global_index_compaction_slice(home, now=retry_after, config=config)
    assert retried.get("errors") or retried["cursor"].get("file") == "owners.jsonl", retried
    later = retry_after
    for step in range(1, 8):
        if retried.get("errors"):
            break
        later = retry_after + step
        retried = compact.run_global_index_compaction_slice(home, now=later, config=config)
    assert retried["errors"][0]["path"] == "owners.jsonl"
    assert _lane(home)["failed"]["owners.jsonl"]["retry_after"] == later + compact.COMPACT_COOLDOWN_SECONDS


def test_idle_cli_calls_skip_the_lane_lock_and_directory_scans(tmp_path, monkeypatch):
    home = ensure_my_agent_home(tmp_path / "home")
    seeded = {name: _history(name, ["local/main", "local/peer"], 4, 3) for name in SHARED}
    for name, data in seeded.items():
        _seed(home, name, data)
    scans, elections = [], []
    real_scandir, real_lock = os.scandir, json_io.locked_json_path

    def observed_scandir(path=".", *args, **kwargs):
        if isinstance(path, (str, os.PathLike)) and Path(path) == home.global_index_dir:
            scans.append(path)
        return real_scandir(path, *args, **kwargs)

    def observed_lock(path, *args, **kwargs):
        if Path(path).name == "compaction_lane.json":
            elections.append(path)
        return real_lock(path, *args, **kwargs)

    monkeypatch.setattr(os, "scandir", observed_scandir)
    monkeypatch.setattr(json_io, "locked_json_path", observed_lock)
    agent = SimpleNamespace(home_paths=home)
    now = time.time()
    # 文件都低于原 64 MiB 下限：首次调用只做一次陈旧暂存清扫（四份前缀共用一次 scandir），之后的空闲调用不取锁、不扫目录。
    for call in range(5):
        maybe_run_cli_owner_maintenance(agent, now=now + call)
    assert len(scans) == 1 and len(elections) == 1
    assert _lane(home)["swept_at"] == now and not _lane(home)["cursor"]
    # 一份文件到期后，下一次调用即在锁内开新一轮。
    monkeypatch.setattr(compact, "COMPACT_MIN_BYTES", 1)
    maybe_run_cli_owner_maintenance(agent, now=now + 5)
    assert len(elections) == 2 and _lane(home)["file"] == "owners.jsonl"


# 函数用途: 按序列化后再读回的游标推进分拍压缩，直到游标进入指定阶段且已确认输出超过 min_bytes；返回该游标。
def _advance_to(path: Path, phase: str, min_bytes: int) -> dict:
    cursor: dict = {}
    for _ in range(200):
        receipt = compact.compact_index_page(path, cursor=json.loads(json.dumps(cursor)),
                                             budget=StorageLaneBudget(None, SLICE, None))
        assert not receipt.get("errors") and not receipt["complete"], receipt
        cursor = receipt["cursor"]
        if cursor.get("phase") == phase and cursor.get("output_bytes", 0) > min_bytes:
            return cursor
    pytest.fail(f"分拍压缩未进入 {phase} 阶段")


# LLM: Astra A4：崩溃恢复盘态里暂存输出比已确认游标短（末页 4 KiB 未落盘、游标已落盘）。写出与提交阶段都不能
#   truncate 补零续用：恢复成功前目标文件字节不变，前缀由可信暂存库重新生成，最终与期望压缩逐字节相同、无零字节。
# 函数用途: 验证短于已确认游标的暂存输出被重新生成而不是补零发布。
@pytest.mark.parametrize("phase", ["write", "commit"])
def test_staging_shorter_than_confirmed_cursor_is_regenerated_not_zero_filled(tmp_path, phase):
    home = replace(ensure_my_agent_home(tmp_path / "home"), owner_id="local/main")
    seed = _history("active_runs.jsonl", ["local/main"], 128, 2)
    path = _seed(home, "active_runs.jsonl", seed)
    cursor = _advance_to(path, phase, 4096)
    output = path.with_name(f".{path.name}.{cursor['token']}.stage.jsonl")
    confirmed = cursor["output_bytes"]
    assert output.stat().st_size == confirmed
    with output.open("r+b") as sink:
        sink.truncate(confirmed - 4096)
    for _ in range(200):
        receipt = compact.compact_index_page(path, cursor=json.loads(json.dumps(cursor)),
                                             budget=StorageLaneBudget(None, SLICE, None))
        assert not receipt.get("errors"), receipt
        cursor = receipt["cursor"]
        if receipt["complete"]:
            break
        assert path.read_bytes() == seed
    else:
        pytest.fail("分拍压缩未完成")
    final = path.read_bytes()
    assert b"\0" not in final
    assert final == _compacted(seed, "active_runs.jsonl")
    assert len([json.loads(line) for line in final.splitlines()]) == 128


# LLM: Astra A4 耐久边界：游标（output_bytes/tail）随回执发布给调用方持久化之前，本页写出或续接的暂存输出必须已
#   fsync，掉电后游标不会超前于暂存的耐久内容。
# 函数用途: 验证每页推进已确认输出前都 fsync 了暂存输出。
def test_confirmed_output_is_fsynced_before_the_cursor_is_published(tmp_path, monkeypatch):
    home = replace(ensure_my_agent_home(tmp_path / "home"), owner_id="local/main")
    seed = _history("active_runs.jsonl", ["local/main"], 64, 2)
    path = _seed(home, "active_runs.jsonl", seed)
    synced: list[tuple[int, int]] = []
    real_fsync = os.fsync

    # 函数用途: 记录被 fsync 的文件身份后透传。
    def spy_fsync(fd):
        info = os.fstat(fd)
        synced.append((info.st_dev, info.st_ino))
        return real_fsync(fd)

    monkeypatch.setattr(os, "fsync", spy_fsync)
    cursor: dict = {}
    advanced = 0
    for _ in range(200):
        before = (cursor.get("output_bytes", 0), cursor.get("tail"))
        synced.clear()
        receipt = compact.compact_index_page(path, cursor=cursor, budget=StorageLaneBudget(None, SLICE, None))
        assert not receipt.get("errors"), receipt
        if receipt["complete"]:
            break
        cursor = receipt["cursor"]
        if (cursor.get("output_bytes", 0), cursor.get("tail")) != before and cursor.get("output_bytes", 0):
            info = path.with_name(f".{path.name}.{cursor['token']}.stage.jsonl").stat()
            assert (info.st_dev, info.st_ino) in synced, cursor
            advanced += 1
    else:
        pytest.fail("分拍压缩未完成")
    assert advanced >= 2
    assert path.read_bytes() == _compacted(seed, "active_runs.jsonl")
