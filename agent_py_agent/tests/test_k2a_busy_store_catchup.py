"""在已切换的临时户上跑完整的短正文域；时钟固定，盘点和封口只见夹具。"""
from __future__ import annotations

import json
import stat
import time
from collections import OrderedDict
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.local_storage import LocalStore, records, short_body_inventory
from agent_py_agent.agent.local_storage.schema import _read_local_state
from agent_py_agent.agent.memory_store import reference_pins, retention_scan_budget
from agent_py_agent.agent.user_space import local_store_short_body as bodies
from agent_py_agent.agent.user_space import storage_activation as activation
from agent_py_agent.agent.user_space import storage_control as control
from agent_py_agent.tests import test_local_short_body_domain as local
from agent_py_agent.tests.test_storage_projection_bounds import _notes, _reach

_PENDING = "LOCAL_STORE_PROJECTION_PENDING"
_SHORT = bodies.state.LOCAL_STORE_SHORT_BODY


def _dirty(store):
    with store._connection() as db:
        return [r[0] for r in db.execute("SELECT record_id FROM maintenance_derived_dirty ORDER BY rowid")]


def _cursor(store, key=records.SHORT_BODY_CURSOR):
    with store._connection() as db:
        return json.loads(_read_local_state(db, key) or "null")


def _setup(tmp_path, monkeypatch, *, feishu=False, old=1, bound=True, refs=()):
    env = local._fixture(tmp_path, monkeypatch, feishu=feishu)
    store = env.store
    # 只装配这一项原注册域。控制器、两道资格检查、真实引用、同户授权和回导全走产品路径。
    monkeypatch.setattr(control, "ENABLED", tuple(e for e in control.ENABLED if e.domains == (_SHORT,)))
    env.old = [local._write(store, f"old-{i}", f"正文{i}", run_id=f"group-{i}") for i in range(old)]
    if bound:
        env.receipt = local._activate(env)
        assert env.receipt["state"] == "active"
    if old < 257:
        _notes(store, 0, 257 - old)
    _reach(store, "complete", refs)
    assert not _dirty(store)
    env.plans = OrderedDict()
    # 与 test_storage_pacing_delta 相同：引用源按已沉降的夹具计时。仍逐源读取、验代、提交扫。
    # 新建的微型户也需要越过真实两秒热窗，否则 _prime 仅发布了当次有效的引用。
    age_ns = int((reference_pins.CACHE_TRUST_AGE_SECONDS + 1) * 1_000_000_000)
    monkeypatch.setattr(reference_pins, "time", SimpleNamespace(time_ns=lambda: time.time_ns() + age_ns))
    # 固定维护片内时钟；真实写入时间和文件年龄均由原检查判定。
    clock = time.monotonic() + 3600
    monkeypatch.setattr(bodies, "datetime", SimpleNamespace(now=lambda tz: env.now))
    monkeypatch.setattr(bodies, "monotonic", lambda: clock)
    monkeypatch.setattr(retention_scan_budget, "time", SimpleNamespace(monotonic=lambda: clock))
    monkeypatch.setattr(records, "_prune_derived_step", lambda *a, **kw: pytest.fail("借用了留存片"))
    return env


def _prime(env):
    # 夹具从“每拍可拿一片”的状态开始，只预热真实引用，不调用资格、维护或留存。
    errors = []
    for _ in range(32):
        pins, complete = bodies.current_retention_pins(
            bodies.owner_retention_view(env.root), (), errors, now=env.now,
            scan_budget=bodies.RetentionScanBudget.default(), batch=bodies._pin_batch(env.root))
        if complete:
            break
    assert complete and pins.complete and not errors


def _tick(env, **kw):
    if not env.plans:
        _prime(env)
    details = {}
    code = activation._activate(env.root, {}, float("inf"), env.layout, details, env.plans, **kw)
    assert details.get(_SHORT.name, code) == code
    assert code != "references_pending"
    return code


@pytest.mark.parametrize("feishu", [False, True])
def test_busy_old_bodies_finish_and_export(tmp_path, monkeypatch, feishu):
    env = _setup(tmp_path, monkeypatch, feishu=feishu, old=512)
    store = env.store
    paths = {local._path(store, item): item.content.encode() for item in env.old}
    job = _cursor(store, "derived_scan_cursor")
    _notes(store, 0, 365)
    for tick in range(34):
        _notes(store, 365 + tick * 4, 4)
        before, cursor = _dirty(store), _cursor(store)
        result = _tick(env)
        after, updated = _dirty(store), _cursor(store)
        assert _cursor(store, "derived_scan_cursor") == job
        if result == _PENDING:
            # 老版本的阻塞也计入 34 拍；不能只看第一拍就声称它一直没完成。
            assert before == after and cursor == updated
            continue
        assert result in {"more", "ready"}
        if len(before) > 128:
            assert after == before[128:] and after
            assert updated == cursor
        else:
            assert before == after
            assert updated["entries"] - cursor["entries"] >= min(32, 512 - cursor["entries"])
        if updated["complete"]:
            break
    assert updated["complete"] and updated["entries"] == 512
    assert not any(p.exists() or p.with_suffix(".txt.lock").exists() for p in paths)
    assert local._export(local._spec(env, env.receipt)) == 1
    for path, raw in paths.items():
        assert path.read_bytes() == raw
        lock = path.with_suffix(".txt.lock").lstat()
        assert stat.S_ISREG(lock.st_mode) and stat.S_IMODE(lock.st_mode) == 0o600
        assert lock.st_nlink == 1 and lock.st_size == 0


@pytest.mark.parametrize("bridge", [False, True])
@pytest.mark.parametrize("tail", [0, 128])
def test_item_129_blocks_before_and_after_reconciliation(tmp_path, monkeypatch, bridge, tail):
    env = _setup(tmp_path, monkeypatch, old=2)
    store = env.store
    _notes(store, 300, 129 + tail)
    with store._connection() as db:
        if bridge:
            db.execute("UPDATE records SET source_type='gateway_request',metadata_json=? WHERE id='note-428'",
                       (json.dumps(dict(status="running", run_id="busy", root_id="group-0")),))
        else:
            db.execute("UPDATE records SET content_path=? WHERE id='note-428'", (env.old[0].content_path,))
        db.commit()
    assert _dirty(store)[128] == "note-428"
    for _ in range(1 + tail // 128):
        assert _tick(env) == "more"
        assert _cursor(store)["after"] is None
    assert len(_dirty(store)) == 1
    assert _tick(env) == "ready"
    assert local._path(store, env.old[0]).read_bytes() == env.old[0].content.encode()
    local._missing(local._path(store, env.old[1]))


def test_unbound_workspace_cannot_borrow_a_siblings_ticket(tmp_path, monkeypatch):
    env = _setup(tmp_path, monkeypatch, bound=False)
    sibling = LocalStore(env.store.db_path.parent.parent.parent / "other/local_store/local.db")
    assert local._activate(env, sibling)["state"] == "active"
    _notes(env.store, 300, 129)
    # 快片不切换也不补账：它没有自己的票，不能借旁边那个库的。
    work = bodies.WorkspacePass(catchup_idle=lambda: True)
    assert work.check(env.root) == _PENDING and work.catchup is None
    assert len(_dirty(env.store)) == 129 and _cursor(env.store) is None
    # 普通拍先给它自己切换，这一拍不补账。
    assert _tick(env) == "RETIRE_BUDGET_EXHAUSTED"
    assert len(_dirty(env.store)) == 129 and _cursor(env.store)["epoch"]


def test_complete_cursor_does_not_authorize_an_upgrade_or_stop_catchup(tmp_path, monkeypatch):
    env = _setup(tmp_path, monkeypatch, old=0)
    _notes(env.store, 300, 129)
    before = _cursor(env.store)
    assert before["complete"]
    with monkeypatch.context() as m:
        m.setattr(activation, "_raised", lambda root: False)
        m.setattr(activation, "raise_storage_generation", lambda *a: pytest.fail("补账不得升代"))
        assert _tick(env) == "LOCAL_STORE_OWNER_GENERATION_REQUIRED"
    assert _tick(env, main_raised=False) == "LOCAL_STORE_MAIN_GENERATION_REQUIRED"
    assert len(_dirty(env.store)) == 129
    monkeypatch.setattr(bodies, "_bind", lambda *a, **kw: pytest.fail("补账不得登记工作区"))
    assert _tick(env) == "more"
    assert len(_dirty(env.store)) == 1 and _cursor(env.store) == before


@pytest.mark.parametrize("fault", ["trigger", "export", "oversized", "invalid_path", "interrupted",
                                   "bool_marker", "rebuilt", "later_path", "later_oversized"])
def test_no_progress_keeps_witness_and_old_files(tmp_path, monkeypatch, fault):
    env = _setup(tmp_path, monkeypatch)
    store = env.store
    _notes(store, 300, 129)
    with store._connection() as db:
        if fault == "trigger":
            db.execute("DROP TRIGGER maintenance_derived_delete")
        elif fault == "export":
            db.execute("INSERT INTO metadata VALUES(?, 'pending')", (short_body_inventory.EXPORT_KEY,))
        elif fault in {"oversized", "later_oversized"}:
            db.execute("UPDATE records SET metadata_json=printf('%*s',8388608,'{}') WHERE id=?",
                       ("note-300" if fault == "oversized" else "note-301",))
        elif fault == "bool_marker":
            cursor = json.loads(_read_local_state(db, records.SHORT_BODY_CURSOR))
            db.execute("UPDATE metadata SET value=? WHERE key=?",
                       (json.dumps(dict(cursor, inventory=True)), records.SHORT_BODY_CURSOR))
        elif fault == "rebuilt":
            db.execute("UPDATE metadata SET value=? WHERE key='events_db_identity'", ("a" * 32,))
        elif fault in {"invalid_path", "later_path"}:
            db.execute("UPDATE records SET content_path='' WHERE id=?",
                       ("note-300" if fault == "invalid_path" else "note-301",))
        db.commit()
    reached = []
    if fault in {"interrupted", "later_path", "later_oversized"}:
        index = records._derived_step_index_row

        def observe(store, conn, row, *args, **kwargs):
            index(store, conn, row, *args, **kwargs)
            reached.append(row["id"])
            if fault == "interrupted" and row["id"] == "note-301":
                raise OSError("interrupted")

        monkeypatch.setattr(records, "_derived_step_index_row", observe)
    before, cursor = _dirty(store), _cursor(store)
    reasons = {"interrupted": "LOCAL_STORE_ACTIVATION_HELD", "rebuilt": "LOCAL_STORE_GENERATION_CHANGED"}
    assert _tick(env) == reasons.get(fault, _PENDING)
    if fault == "interrupted":
        assert reached == ["note-300", "note-301"]
    if fault in {"later_path", "later_oversized"}:
        assert reached == ["note-300"]
    assert before == _dirty(store) and _cursor(store) == cursor
    with store._connection() as db:
        assert not db.execute("SELECT 1 FROM maintenance_derived_paths WHERE record_id='note-300'").fetchone()
    assert local._path(store, env.old[0]).is_file()


def test_fifo_uses_current_values_and_yields_to_ready_sibling(tmp_path, monkeypatch):
    env = _setup(tmp_path, monkeypatch)
    store = env.store
    sibling = LocalStore(store.db_path.parent.parent.parent / "other/local_store/local.db")
    old = local._write(sibling, "other")
    assert local._activate(env, sibling)["state"] == "active"
    # 第一个库持续有积压。过期投影路径随改名撤回，同一个 ID 反复改只排一次。
    with store._connection() as db:
        db.execute("UPDATE records SET id='renamed',content_path='files/renamed.txt' WHERE id='note-0'")
        db.execute("UPDATE records SET content_path='files/current.txt' WHERE id='renamed'")
        db.commit()
    _notes(store, 300, 365)
    assert _dirty(store)[:3] == ["note-0", "renamed", "note-300"]
    _prime(env)
    env.plans[env.root] = bodies._WorkspacePlan(after=sibling.db_path)
    assert _tick(env) == "more" and local._path(sibling, old).is_file()
    with store._connection() as db:
        assert not db.execute("SELECT 1 FROM maintenance_derived_paths WHERE record_id='note-0'").fetchone()
        current = db.execute("SELECT path FROM maintenance_derived_paths WHERE record_id='renamed'").fetchone()
        assert current[0] == str(store.files_dir / "current.txt")
    _notes(store, 700, 128)
    assert _tick(env) == "more"
    local._missing(local._path(sibling, old))


def test_changed_signature_cannot_weaken_the_original_group(tmp_path, monkeypatch):
    env = _setup(tmp_path, monkeypatch, refs=("old-pin",))
    store = env.store
    _notes(store, 300, 129)
    with store._connection() as db:
        db.execute("UPDATE records SET source_type='gateway_request',source_id='old-pin',metadata_json=? "
                   "WHERE id='note-300'", (json.dumps(dict(status="done", run_id="group-0")),))
        db.commit()
    job = _cursor(store, "derived_scan_cursor")
    assert _tick(env) == "more"
    assert _cursor(store, "derived_scan_cursor") == job
    with store._connection() as db:
        assert records._derived_step_root(db, "group-0", create=False)[1]
    assert _tick(env) == "ready"
    assert local._path(store, env.old[0]).is_file()


def _owner_files(root):
    # 只取临时合成户的文件身份；热读标所在 SHM 不作字节或时间戳不变的承诺。
    result = {}
    for suffix in ("", "-wal", "-shm", "-journal", ".generation.lock"):
        try:
            info = (root / (bodies.state._FILE + suffix)).lstat()
        except FileNotFoundError:
            continue
        result[suffix] = (info.st_dev, info.st_ino, info.st_size)
        if suffix != "-shm":
            result[suffix] += (info.st_mtime_ns,)
    return result


def test_existing_owner_is_not_registered_again(tmp_path, monkeypatch):
    env = _setup(tmp_path, monkeypatch)
    _notes(env.store, 300, 365)
    _prime(env)
    before = _owner_files(env.root)
    assert "" in before
    assert _tick(env) == "more"
    assert _owner_files(env.root) == before
    # 另持一条产品读事务，确认热 WAL 配对时也不改主文件、不增删侧件或写入 WAL。
    with bodies.state._owner(env.root) as owner:
        grant = bodies.state._read_ticket(owner)
        with bodies.state._state(owner, grant) as (db, _):
            assert db.execute("SELECT epoch FROM owner_header").fetchone()[0] == grant.epoch
            warm = _owner_files(env.root)
            assert "-shm" in warm and "-wal" in warm
            assert _tick(env) == "more"
            assert _owner_files(env.root) == warm
