"""监控运行月包的独立存储审查：真实帧、只读目录视图、旧发行源码；不启动执行器或收件人。

读者对照用显式 SQLite 目录来装载真实的月段；不伪造 owner_state 见证，不调用升代、退役或清扫。
临时保留的散件是对照原本，目录切换只是夹具布局，不是对生产打包门已通过的证明。
"""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import subprocess
import sys
from contextlib import ExitStack, closing
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.local_storage.segment_store import SegmentStore, initialize_segments
from agent_py_agent.agent.local_storage.stream_frames import SegmentRecord
from agent_py_agent.agent.user_space import home_index_rebuild, home_runtime_query, run_dir_pack
from agent_py_agent.agent.user_space.home_layout import home_paths
from agent_py_agent.agent.user_space.owner_resolver import (
    OwnerIdentity,
    home_paths_with_owner,
    resolve_owner_home,
)

DAY = "2025-07-20"
STAMP = 1753000000.0
R1208 = "155d6e71a514093a82a6c9c988487b53176a606f"
R1117 = "3db9d1300851c18e5ef0d3d45e9e5d9f801b3d1c"
REPO = Path(__file__).resolve().parents[2]


def _encode(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":")).encode()


@pytest.fixture(params=("local", "feishu"))
def fixture(tmp_path, request):
    base = home_paths(tmp_path.resolve() / "home")
    identity = (OwnerIdentity.local_main() if request.param == "local"
                else OwnerIdentity.provider_user("feishu", "ou_synthetic_review"))
    owner = resolve_owner_home(base.root, identity)
    view = home_paths_with_owner(base, owner)
    archive = owner.home_dir / "archive"
    archive.mkdir(parents=True, mode=0o700)
    catalog = tmp_path / "component-catalog.sqlite"
    with closing(sqlite3.connect(catalog)) as db:
        initialize_segments(db)
        store = SegmentStore(archive, db, scope=owner.owner_id, stream=run_dir_pack.RUN_DIR_STREAM)
        yield SimpleNamespace(base=base, owner=owner, view=view, channel=request.param, archive=archive, db=db,
                              catalog=catalog, store=store, keep=tmp_path / "originals")


def _loose(f, name, *, old=False):
    root = f.owner.home_dir / "runs" / DAY / name
    files = {
        "work/state.json": _encode({"run_id": name, "primary_run_id": name, "task_id": name,
                                    "owner_id": f.owner.owner_id, "status": "DONE"}),
        "work/run_workspace.json": _encode({"schema_version": "run_workspace.v1", "run_id": name, "task_id": name,
                                            "owner_id": f.owner.owner_id, "owner_home": str(f.owner.home_dir),
                                            **({} if old else {"run_pack_origin": "new_run.v1"})}),
        "work/task.yaml": f'task_id: "{name}"\n'.encode(), "work/timeline.jsonl": b'{"event":"done"}\n',
        "work/refs/artifacts/manifest.json": b'{"artifacts":[]}', "work/collab/blackboard.md": b"# Blackboard\n",
        "work/collab/messages.jsonl": b"", "work/collab/findings.jsonl": b"",
    }
    for directory in ("output", "work", "work/runtime", "work/agents", "work/logs", "work/collab",
                      "work/collab/evidence_packets", "work/refs", "work/refs/artifacts", "work/summaries"):
        (root / directory).mkdir(parents=True, exist_ok=True, mode=0o700)
    for relative, payload in files.items():
        path = root / relative
        path.write_bytes(payload)
        path.chmod(0o600)
        os.utime(path, ns=(int(STAMP * 1e9),) * 2)
    return root


def _member_records(f, root):
    key = root.relative_to(f.owner.home_dir).as_posix()
    revisions, directories, records, latest = {}, {}, [], 0
    for path in (root, *sorted(root.rglob("*"))):
        rel = path.relative_to(root).as_posix() if path != root else ""
        info = path.stat()
        if path.is_dir():
            directories[rel] = f"{info.st_mode & 0o7777:04o}"
        else:
            raw = path.read_bytes()
            rev = run_dir_pack._revision(info, raw)
            revisions[rel] = rev
            latest = max(latest, info.st_mtime_ns)
            records.append(SegmentRecord(f"{key}/{rel}", rev, STAMP, raw))
    manifest = _encode({"schema": "run_dir_unit.v1", "root": key, "files": revisions, "dirs": directories,
                        "locks": []})
    marker = SegmentRecord("units/" + key, f"v1-{latest}-0700-{hashlib.sha256(manifest).hexdigest()}", STAMP, manifest)
    return records, marker


def _put(f, record):
    f.store.append(record, source_stamp=record.revision)
    assert f.store.read(record.key, record.revision).payload == record.payload


def _published(f, root):
    records, marker = _member_records(f, root)
    for record in [*records, marker]:
        _put(f, record)
    return records, marker


def _keep_original(f, root):
    f.keep.mkdir(exist_ok=True)
    root.rename(f.keep / root.name)


def _read_fixture_catalog(f, monkeypatch):
    # 仅替换只读连接的获取，不改包查询、清单选择、摘要校验、业务读者或任何写方。
    class FixtureSnapshot(run_dir_pack._Snapshot):
        def __init__(self, owner, stack, *, blocking=False):
            assert owner == f.owner.home_dir
            self.owner_root = owner
            self.db = stack.enter_context(closing(sqlite3.connect(f.catalog.as_uri() + "?mode=ro", uri=True)))
            self.db.execute("BEGIN")
            self.scope = f.owner.owner_id
            self.store = SegmentStore(f.archive, self.db, scope=self.scope, stream=run_dir_pack.RUN_DIR_STREAM)
            self.units = {}

    monkeypatch.setattr(run_dir_pack, "_Snapshot", FixtureSnapshot)


def test_published_unit_replays_members_and_putback_without_overwriting_newer_loose_bytes(fixture, monkeypatch):
    f = fixture
    _read_fixture_catalog(f, monkeypatch)
    root = _loose(f, "review-reopen")
    records, marker = _member_records(f, root)
    path = root / "work/state.json"
    expected = {p.relative_to(root): (p.read_bytes(), p.stat().st_mode & 0o777, p.stat().st_mtime_ns)
                for p in root.rglob("*") if p.is_file()}
    for record in records:
        _put(f, record)
        assert run_dir_pack.read_packed_run_file(path) is None  # 清单未发表，一个读者也不应猜正文已完整。
    _put(f, marker)
    _keep_original(f, root)
    assert run_dir_pack.RunFileSource(path).read_bytes() == expected[Path("work/state.json")][0]
    for record in [*records, marker]:
        _put(f, record)
    assert f.db.execute("SELECT COUNT(*) FROM segment_lookup").fetchone() == (len(records) + 1,)
    # 搭完暂存树、尚未发布时中断：旧版可见的原位置须整棵缺席，不出现半套正文；一次重试即可放回。
    write_tree = run_dir_pack._write_tree

    def interrupt_at_publication(*args):
        write_tree(*args)
        raise OSError("synthetic put-back interrupted before publish")

    with monkeypatch.context() as point:
        point.setattr(run_dir_pack, "_write_tree", interrupt_at_publication)
        with pytest.raises(OSError, match="interrupted before publish"):
            run_dir_pack.restore_packed_run(root)
    assert not root.exists()
    assert run_dir_pack.read_packed_run_file(path) == expected[Path("work/state.json")][0]
    assert run_dir_pack.restore_packed_run(root)
    assert {rel: ((root / rel).read_bytes(), (root / rel).stat().st_mode & 0o777, (root / rel).stat().st_mtime_ns)
            for rel in expected} == expected
    # 已有散件比包新：真实放回只补缺失字段，不能用陈旧归档字节覆盖它。
    path.write_bytes(b'{"status":"NEWER"}')
    timeline = root / "work/timeline.jsonl"
    timeline.rename(f.keep / "saved-timeline")
    assert run_dir_pack.restore_packed_run(root)
    assert path.read_bytes() == b'{"status":"NEWER"}'
    assert timeline.read_bytes() == expected[Path("work/timeline.jsonl")][0]
    assert not run_dir_pack.restore_packed_run(root)


def test_prefetched_reader_survives_loose_to_packed_change(fixture, monkeypatch):
    f = fixture
    _read_fixture_catalog(f, monkeypatch)
    root = _loose(f, "review-prefetch")
    path = root / "work/state.json"
    _published(f, root)
    # 与 runs 列表和索引重建相同的两个真实读步骤；中间的目录改名只保留对照原件，不运行退役器。
    cached = home_runtime_query._packed_run_sources([path])
    before = home_runtime_query._task_workspace_payload(path, cached)
    assert before["exists"] and before["state"]["status"] == "DONE"
    _keep_original(f, root)
    assert run_dir_pack.read_packed_run_file(path) == (f.keep / root.name / "work/state.json").read_bytes()
    after = home_runtime_query._task_workspace_payload(path, cached)
    assert (after["exists"], after["state"], after["state_load_error"]) == (True, before["state"], {})


def test_unreadable_packed_catalog_cannot_certify_a_complete_index(fixture):
    f = fixture
    old = _loose(f, "existing-loose", old=True)
    new = _loose(f, "review-index")
    _published(f, new)
    _keep_original(f, new)
    # 刻意未配置 K0：已有可逐字节读回的段，但运行时读不到该户的目录票。这是不可读，不等于空。
    assert f.store.latest_revision("units/runs/" + DAY + "/" + new.name) is not None
    with pytest.raises(OSError):
        run_dir_pack.packed_run_roots(f.owner.home_dir)
    plan = home_index_rebuild.rebuild_home_indexes(f.base, apply=False)
    assert {ref.task_id for ref in plan.task_refs} == {old.name}
    assert plan.load_errors, "partial packed enumeration must not authorize replacing the complete projection"


def test_top_one_does_not_load_the_payload_of_every_archived_run(fixture, monkeypatch):
    f = fixture
    _read_fixture_catalog(f, monkeypatch)
    keys = {f"review-count-{i:03d}" for i in range(24)}
    for key in sorted(keys):
        root = _loose(f, key)
        _published(f, root)
        _keep_original(f, root)
    reads = set()
    actual = SegmentStore.read

    def count(self, key, revision):
        if key.endswith("/work/state.json"):
            reads.add(key.split("/")[-3])
        return actual(self, key, revision)

    monkeypatch.setattr(SegmentStore, "read", count)
    top = home_runtime_query.list_task_workspaces(f.view, home_runtime_query.TaskWorkspaceQuery(limit=1))
    assert [item["state"]["task_id"] for item in top] == [max(keys)]
    assert len(reads) < len(keys), f"limit=1 decoded state for all {len(reads)} distinct runs"


def test_candidate_inventory_stops_before_materializing_an_oversize_output_directory(tmp_path, monkeypatch):
    root = tmp_path / "run"
    out = root / "output"
    out.mkdir(parents=True)
    budget = 64  # 评审头和最终头的对外扫描额度相同；不绑定私有常量名字。
    count = budget * 3
    for i in range(count):
        (out / f"report-{i:04d}.txt").touch()
    wanted = (out.stat().st_dev, out.stat().st_ino)
    listdir, scandir = os.listdir, os.scandir
    enumerated = []

    def observed(path):
        info = os.fstat(path) if isinstance(path, int) else os.stat(path)
        return (info.st_dev, info.st_ino) == wanted

    def count_list(path):
        rows = listdir(path)
        if observed(path):
            enumerated.append(len(rows))
        return rows

    class CountEntries:
        def __init__(self, it):
            self.it = it

        def __iter__(self):
            return self

        def __next__(self):
            item = next(self.it)
            enumerated.append(1)
            return item

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            self.it.close()

        def close(self):
            self.it.close()

    def count_scan(path):
        rows = scandir(path)
        return CountEntries(rows) if observed(path) else rows

    monkeypatch.setattr(os, "listdir", count_list)
    monkeypatch.setattr(os, "scandir", count_scan)
    with ExitStack() as stack:
        fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
        stack.callback(os.close, fd)
        assert run_dir_pack._walk(fd, stack) is None
    assert sum(enumerated) <= budget + 1, (
        f"read {sum(enumerated)} names before refusing a non-scaffold candidate"
    )


_OLD_READ = """
import hashlib, json, sys
from pathlib import Path
from types import SimpleNamespace
import agent_py_agent
from agent_py_agent.agent.adapter.delivery import GatewayReplyDeliveryStore
from agent_py_agent.agent.conversation import task_history
from agent_py_agent.agent.scheduler.monitor_state import due_rule_views
from agent_py_agent.agent.user_space.home_layout import home_paths
from agent_py_agent.agent.user_space.home_runtime_query import TaskWorkspaceQuery, list_task_workspaces
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity, home_paths_with_owner, resolve_owner_home
args = json.load(sys.stdin)
source = Path.cwd().resolve()
assert Path(agent_py_agent.__file__).resolve().is_relative_to(source)
identity = OwnerIdentity.local_main() if args["channel"] == "local" else OwnerIdentity.provider_user("feishu", "ou_synthetic_review")
base = home_paths(Path(args["home"]))
owner = resolve_owner_home(base.root, identity)
paths = home_paths_with_owner(base, owner)
assert str(paths.owner_home_dir) == args["owner"]
items = list_task_workspaces(paths, TaskWorkspaceQuery(limit=0))
rules = json.loads((owner.home_dir / "data" / "scheduler" / "review-rules.json").read_bytes())
due = [item["rule_id"] for item in due_rule_views(rules, 200)]
thread = owner.home_dir / "conversations/threads/review.json"
ids, cursor = task_history.page(thread, SimpleNamespace(task_ids=(), task_history_version=1))
store = GatewayReplyDeliveryStore(owner.home_dir / "data/channel-delivery")
receipt_keys = ("review-sent", "review-unsent", "review-absent")
flags = [store.was_sent(k) for k in receipt_keys]
receipts = [(store.terminal_receipt(k) or {}).get("disposition") for k in receipt_keys]
if args["release"] == "1208":
    from agent_py_agent.agent.memory_store.retention_scan import _derived_owner_pin_ids
else:
    from agent_py_agent.agent.local_storage.records import _derived_owner_pin_ids
roots = [owner.home_dir / "runs/2025-07-20" / k for k in ("review-old", "review-new")]
pins = sorted(_derived_owner_pin_ids(paths, SimpleNamespace(ids=set(), paths=roots)))
loaded = {}
for module in list(sys.modules.values()):
    name = getattr(module, "__file__", None)
    if not isinstance(name, str):
        continue
    path = Path(name).resolve()
    if not path.is_relative_to(source) or path.suffix != ".py" or path in loaded:
        continue
    data = path.read_bytes()
    loaded[path] = hashlib.sha1(b"blob " + str(len(data)).encode() + b"\\x00" + data).hexdigest()
print(json.dumps({"visible": sorted((i["state"]["task_id"], i["state"]["status"]) for i in items), "due":due,
                  "members": ids, "cursor": cursor, "flags": flags, "receipts": receipts, "pins": pins,
                  "blob_oids": {p.relative_to(source).as_posix(): v for p,v in loaded.items()}}))
"""


@pytest.fixture(scope="module")
def releases():
    from agent_py_agent.agent.user_space.fr_export_old import FrozenReaders

    if not (REPO / ".git").exists():
        pytest.skip("rollback source verification needs the local git object database")
    with FrozenReaders() as readers:
        r1208, env = readers._tree(R1208)
        legacy = os.environ.get("MY_AGENT_B2_LEGACY_EXPORT")
        r1117 = Path(legacy).resolve(strict=True) if legacy else readers._tree(R1117)[0]
        yield {"1208": (R1208, r1208, env), "1117": (R1117, r1117, env)}


@pytest.mark.parametrize("release", ("1208", "1117"))
def test_actual_rollback_readers_keep_old_visible_without_touching_either_layout(fixture, releases, release, tmp_path):
    f = fixture
    old = _loose(f, "review-old", old=True)
    packed = _loose(f, "review-new")
    records, marker = _published(f, packed)
    _keep_original(f, packed)
    old_snapshot = {p: (p.read_bytes(), p.stat().st_mtime_ns, p.stat().st_mode) for p in old.rglob("*") if p.is_file()}
    first = home_runtime_query._task_workspace_payload(old / "work/state.json")
    assert first["state"]["task_id"] == old.name and first["state"]["status"] == "DONE"
    from agent_py_agent.agent.conversation import task_history

    thread = f.owner.home_dir / "conversations/threads/review.json"
    task_history.initialize(thread, SimpleNamespace(task_ids=(old.name, packed.name), active_task_ids=(),
                                                    task_history_version=0))
    receipts = f.owner.home_dir / "data/channel-delivery"
    for area, key, data in (("sent", "review-sent", {"stable_id": "review-sent", "disposition": "sent"}),
                            ("pending", "review-unsent", {"stable_id": "review-unsent"})):
        directory = receipts / area
        directory.mkdir(parents=True)
        (directory / (hashlib.sha256(key.encode()).hexdigest() + ".json")).write_bytes(_encode(data))
    ledger = f.owner.home_dir / "data/scheduler/review-rules.json"
    ledger.parent.mkdir(parents=True)
    ledger.write_bytes(_encode({"name": "fixture", "delivery": {"mode": "none"},
                                "rules": [{"id": key, "enabled": enabled, "next_run_at": due, "execution": {}}
                                          for key, enabled, due in (("finished", False, 0), ("due-control", True, 100),
                                                                   ("future", True, 300))]}))
    before = {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in f.owner.home_dir.rglob("*") if p.is_file()}
    commit, tree, base_env = releases[release]
    env = {**base_env, "PYTHONPATH": str(tree), "PYTHONDONTWRITEBYTECODE": "1",
           "PYTHONPYCACHEPREFIX": str(tmp_path / "unused-pyc")}
    result = subprocess.run([sys.executable, "-B", "-X", "gil=0", "-c", _OLD_READ],
                            cwd=tree, env=env, input=json.dumps({"home": str(f.base.root), "owner": str(f.owner.home_dir),
                                                                 "channel": f.channel, "release": release}), text=True, capture_output=True,
                            timeout=90)
    assert result.returncode == 0, result.stderr[-1800:]
    out = json.loads(result.stdout.strip().splitlines()[-1])
    expected = subprocess.check_output(["git", "ls-tree", "-rz", commit, "--", *sorted(out["blob_oids"])], cwd=REPO)
    expected = {item.split(b"\t", 1)[1].decode(): item.split(b"\t", 1)[0].split()[2].decode()
                for item in expected.split(b"\0") if item}
    assert expected == out["blob_oids"] and "agent_py_agent/agent/user_space/home_runtime_query.py" in expected
    assert out["visible"] == [[old.name, "DONE"]]
    assert out["members"] == [old.name, packed.name] and out["cursor"] is None
    assert out["flags"] == [True, False, False] and out["receipts"] == ["sent", None, None]
    assert out["pins"] == [old.name]
    assert out["due"] == ["due-control"]  # 仅证明读取和资格分类，非调度、抢占或投递。
    assert {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in f.owner.home_dir.rglob("*") if p.is_file()} == before
    assert {p: (p.read_bytes(), p.stat().st_mtime_ns, p.stat().st_mode) for p in old.rglob("*") if p.is_file()} == old_snapshot
    assert all(f.store.read(r.key, r.revision).payload == r.payload for r in [*records, marker])
