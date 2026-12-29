"""W13：真实展示归档写入、维护通道与读回的生命周期及隔离反例。"""
import json
import os
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from agent_py_agent.agent.conversation import display_archive as archive
from agent_py_agent.agent.conversation import display_archive_maintenance as maintenance
from agent_py_agent.agent.conversation.models import ConversationThread
from agent_py_agent.agent.memory_store import retention_scan
from agent_py_agent.agent.memory_store.retention_models import MemoryRetentionPolicy
from agent_py_agent.agent.user_space import owner_maintenance
from agent_py_agent.agent.user_space.home_layout import ensure_my_agent_home, home_paths
from agent_py_agent.agent.user_space.owner_quota import owner_logical_usage_bytes
from agent_py_agent.agent.user_space.owner_resolver import (
    OwnerIdentity,
    ensure_owner_home,
    home_paths_with_owner,
    resolve_owner_home,
)
from agent_py_agent.agent.user_space.storage_lanes import (
    StorageLaneBudget,
    StorageLaneRequest,
    owner_conversation_roots,
    resolve_storage_lane,
    validate_lane_receipt,
)
from agent_py_agent.tests.test_display_archive import _file_calls
from agent_py_agent.tests.test_s8_5_sharded_directories import legacy_archive

NOW = 2_000_000_000.0
DAY = 86400


@pytest.fixture
def owners(tmp_path, monkeypatch):
    monkeypatch.setattr(archive, "time", lambda: NOW)
    result = []
    for name in ("owner-a", "owner-b"):
        home = home_paths(tmp_path / name)
        if name == "owner-b":
            home = home_paths_with_owner(home, resolve_owner_home(home.root, OwnerIdentity.provider_user("feishu", "synthetic")))
        roots = (
            home.owner_home_dir / "conversations",
            home.owner_workspace_dir / "runtime" / "workspaces" / "scope-test" / "conversations",
        )
        for root in roots:
            (root / "threads").mkdir(parents=True)
        home.owner_retention_json.write_text(json.dumps(MemoryRetentionPolicy().to_dict()))
        assert owner_conversation_roots(home) == roots
        result.append((home, roots))
    return result


def store(root):
    return SimpleNamespace(storage=SimpleNamespace(root=root), threads=SimpleNamespace(load=lambda _: True))


def day_path(root, archive_id):
    return archive._day_path(root, int(archive_id[:4], 16))


def write_archive(root, *, age=0, text="展示原文" * 4000):
    with patch.object(archive, "time", lambda: NOW - age * DAY):
        return archive.archive_display_rows(
            SimpleNamespace(conversation_store=store(root)), thread_id="thread-w13", rows=[{"text": text}],
        )


def request(home, cursor=None, *, now=NOW, maximum=128, commit=None, legal_hold=False):
    return StorageLaneRequest(
        kind="display_archives", home=home, now=now, cursor={} if cursor is None else cursor,
        budget=StorageLaneBudget(maximum, None, None), legal_hold=legal_hold,
        include_global_indexes=False, pressure=None, commit=commit,
    )


def drain(home, *, now=NOW, maximum=128, commit=None):
    cursor, receipts = {}, []
    for _ in range(500):
        receipt = maintenance.maintain_display_archives_lane(
            request(home, cursor, now=now, maximum=maximum, commit=commit),
        )
        assert validate_lane_receipt(receipt) == receipt
        receipts.append(receipt)
        if receipt["complete"]:
            assert receipt["cursor"] == {}
            return receipts
        cursor = receipt["cursor"]
    pytest.fail("归档通道未在有界轮次内完成")


def contents(root):
    return {str(path.relative_to(root)): path.read_bytes() for path in root.rglob("*") if path.is_file()}


def test_lane_roundtrip_lifecycle_in_two_owner_writer_roots(owners):
    cases = []
    for home, roots in owners:
        rows = []
        for root in roots:
            old = write_archive(root, age=15)
            middle = write_archive(root, age=14)
            fresh = write_archive(root)
            before = [archive.read_display_archive_page(store(root), middle, page)["rows"]
                      for page in range(middle["page_count"])]
            assert middle["page_count"] > 1
            fresh_dir = day_path(root, fresh["archive_id"])
            rows.append((root, old, middle, fresh, before, fresh_dir.read_bytes()))
        cases.append((home, rows))
    other_before = contents(owners[1][0].owner_home_dir)
    assert resolve_storage_lane("display_archives") is maintenance.maintain_display_archives_lane
    for index, (home, rows) in enumerate(cases):
        receipts = drain(home)
        assert not any(row.get("errors") for row in receipts)
        assert sum(row.get("deleted_items", 0) for row in receipts) == 2
        if index == 0:
            assert contents(owners[1][0].owner_home_dir) == other_before
        for root, old, middle, fresh, before, fresh_before in rows:
            old_dir = day_path(root, old["archive_id"])
            assert not old_dir.exists()
            with pytest.raises(archive.DisplayArchiveError) as caught:
                archive.read_display_archive_page(store(root), old, 0)
            assert caught.value.code == "DISPLAY_ARCHIVE_EXPIRED"
            assert [archive.read_display_archive_page(store(root), middle, page)["rows"]
                    for page in range(middle["page_count"])] == before
            assert day_path(root, fresh["archive_id"]).read_bytes() == fresh_before
        drain(home, now=NOW + 31 * DAY)
        assert all(not day_path(root, fresh["archive_id"]).exists()
                   for root, _, _, fresh, *_ in rows)


@pytest.fixture(params=["tui", "feishu"])
def busy_owner(tmp_path, request):
    home = ensure_my_agent_home(tmp_path / "home")
    root = home.owner_home_dir / "conversations"
    if request.param == "feishu":
        home = home_paths_with_owner(home, ensure_owner_home(home.root, OwnerIdentity.provider_user("feishu", "synthetic")))
        root = home.owner_workspace_dir / "runtime/workspaces/scope-test/conversations"
    (root / "threads").mkdir(parents=True)
    # 让真实引用扫描跨过多拍，不改通道预算，也不往线程写展示引用。
    for index in range(1280):
        thread = ConversationThread(thread_id=f"thread-{index}", canonical_user_id=request.param)
        (root / "threads" / f"{thread.thread_id}.json").write_text(json.dumps(thread.to_dict()))
    return home, root


def _beat(home, now):
    result = owner_maintenance.run_owner_retention_if_due(home, now=now)
    assert result.ran
    marker = json.loads((home.owner_data_dir / "maintenance.json").read_text())
    state = marker["storage_maintenance"]
    assert state["deferred_reason"] == "retention_not_safe" and not state["errors"]
    if result.status == "success":
        assert marker["retention_scan_partial"] and retention_scan._PIN_CURSOR_KEY in result.retention.scan_cursor
    return result.status, state["preservation_lanes"]["ran"]


@pytest.mark.parametrize("status", ["success", "legal_hold", "policy_unavailable"])
def test_display_age_with_unfinished_reference_scan(busy_owner, status):
    home, root = busy_owner
    if status == "legal_hold":
        home.owner_retention_json.write_text(json.dumps(MemoryRetentionPolicy(legal_hold=True).to_dict()))
    elif status == "policy_unavailable":
        home.owner_retention_json.write_text("{")
    days, folders = [], []
    for age in (14, 15):
        days.append(day_path(root, write_archive(root, age=age)["archive_id"]))
        folder = legacy_archive(root / "display_archives")[1]
        os.utime(folder, (NOW - age * DAY,) * 2)
        folders.append(folder)
    actual, ran = _beat(home, NOW)
    assert actual == status
    assert ("display_archives" in ran) == (status == "success")
    for pair in (days, folders):
        assert pair[0].exists() and pair[1].exists() == (status != "success")


@pytest.mark.parametrize("size", [128, 1280])
def test_display_slice_each_maintenance_beat(busy_owner, size):
    home, root = busy_owner
    folders = [legacy_archive(root / "display_archives")[1] for _ in range(size)]
    for folder in folders:
        os.utime(folder, (NOW - 15 * DAY,) * 2)
    for beat in range(1, size // 128 + 1):
        status, ran = _beat(home, NOW + beat)
        left = sum(folder.exists() for folder in folders)
        print(home.owner_id or "local/main", size, "beat", beat, "remaining", left)
        assert status == "success" and "display_archives" in ran
        assert left == size - beat * 128


def test_only_display_pending_releases_reference_projection(owners):
    home, _ = owners[0]
    marker = {"maintenance_partial": True, "storage_maintenance": {"pending_kinds": ["display_archives"]}}
    with patch.object(retention_scan, "release_owner_pin_builds", wraps=retention_scan.release_owner_pin_builds) as release:
        owner_maintenance._maybe_release_owner_pins(home.owner_home_dir, marker)
        release.assert_called_once_with(home.owner_home_dir)


def test_legal_hold_keeps_cursor_and_every_byte_without_discovery_or_commit(owners, monkeypatch):
    from agent_py_agent.agent.user_space import storage_lanes

    home, roots = owners[0]
    write_archive(roots[0], age=60)
    before = contents(home.owner_home_dir)
    cursor = {"root": str(roots[0]), "phase": "expire"}

    def forbidden(*args):
        pytest.fail("法律保留不应发现或改写目录")

    monkeypatch.setattr(storage_lanes, "owner_conversation_roots", forbidden)
    row = maintenance.maintain_display_archives_lane(request(home, cursor, legal_hold=True, commit=forbidden))
    assert row == {"cursor": cursor, "complete": True, "items": 0, "bytes": 0, "deferred_reason": "legal_hold"}
    assert contents(home.owner_home_dir) == before


def test_expiry_reduces_exact_logical_usage(owners):
    from agent_py_agent.agent.user_space import kept_files

    with kept_files.writable_process_scope(False):
        home, roots = owners[0]
        reference = write_archive(roots[0], age=15, text="配额中的真实正文" * 6000)
        before = owner_logical_usage_bytes(home.owner_home_dir, exact=True)
        row = maintenance.maintain_display_archives_lane(
            request(home, {"root": str(roots[0]), "phase": "expire"}),
        )
        after = owner_logical_usage_bytes(home.owner_home_dir, exact=True)
        assert row["deleted_items"] == 1 and row["bytes"] == 0
        assert "freed_bytes" not in row and 0 < after < before
        assert not day_path(roots[0], reference["archive_id"]).exists()
        assert after == sum(path.stat().st_size for path in home.owner_home_dir.rglob("*") if path.is_file())


def test_symlinked_workspace_levels_never_reach_other_owner(owners):
    home, roots = owners[0]
    other_home, other_roots = owners[1]
    write_archive(other_roots[0], age=60)
    before = contents(other_home.owner_home_dir)
    runtime = roots[1].parent.parent
    (runtime / "linked-scope").symlink_to(other_roots[0].parent, target_is_directory=True)
    unsafe = runtime / "linked-conversations"
    unsafe.mkdir()
    (unsafe / "conversations").symlink_to(other_roots[0], target_is_directory=True)
    assert owner_conversation_roots(home) == roots
    drain(home)
    assert contents(other_home.owner_home_dir) == before


def test_windows_branch_preserves_without_discovery(owners, monkeypatch):
    home, _ = owners[0]
    monkeypatch.setattr(maintenance, "os", SimpleNamespace(name="nt"))
    row = maintenance.maintain_display_archives_lane(request(home))
    assert row == {"cursor": {}, "complete": True, "items": 0, "bytes": 0, "deferred_reason": "posix_only"}


def test_missing_roots_and_stale_cursors_complete_without_writes(owners):
    home, roots = owners[0]
    rootless = replace(home, owner_home_dir=home.owner_home_dir / "absent")
    assert maintenance.maintain_display_archives_lane(request(rootless))["complete"]
    stale = {"root": str(home.owner_home_dir / "zz-no-longer-present"), "phase": "expire"}
    assert maintenance.maintain_display_archives_lane(request(home, stale))["cursor"] == {}
    assert not any((root / "display_archives").exists() for root in roots)


@pytest.mark.parametrize("settings, reason", [
    (None, "retention_not_safe"), ({"legal_hold": True}, "legal_hold"),
    ({"legal_hold_task_ids": ("held",)}, "legal_hold"), ({"maintenance_enabled": False}, "maintenance_disabled"),
])
def test_lane_rechecks_policy_before_expiry(owners, settings, reason):
    home, roots = owners[0]
    reference = write_archive(roots[0], age=60)
    if settings is None:
        home.owner_retention_json.unlink()
    else:
        home.owner_retention_json.write_text(json.dumps(MemoryRetentionPolicy(**settings).to_dict()))
    row = maintenance.maintain_display_archives_lane(
        request(home, {"root": str(roots[0]), "phase": "expire"}),
    )
    assert row["deferred_reason"] == reason
    if settings is None:
        assert not row["complete"]
        assert row["errors"] == [{"code": "MEMORY_RETENTION_POLICY_MISSING", "path": "retention.json"}]
    assert archive.read_display_archive_page(store(roots[0]), reference, 0)["rows"]


@pytest.mark.parametrize("flat", [False, True])
def test_legacy_pages_bundle_and_tombstone(owners, flat):
    home, (root, _) = owners[0]
    legacy = root / "display_archives"
    for form in ("page", "bundle", "stub"):
        ref, directory = legacy_archive(legacy, form=form, flat=flat)
        if form == "stub":
            with pytest.raises(archive.DisplayArchiveError) as caught:
                archive.read_display_archive_page(store(root), ref, 0)
            assert caught.value.code == "DISPLAY_ARCHIVE_EXPIRED"
        else:
            assert archive.read_display_archive_page(store(root), ref, 0)["rows"][0]["text"] == "旧原文"
        os.utime(directory, (NOW - 13 * DAY,) * 2)
    assert sum(r["deleted_items"] for r in drain(home)) == 0 and directory.exists()
    assert sum(r["deleted_items"] for r in drain(home, now=NOW + 2 * DAY)) == 3 and not directory.exists()


def test_preserve_bad_leaves_and_unknown_names(owners):
    home, (root, other) = owners[0]
    write_archive(root, age=15)
    write_archive(other, age=15)
    days = root / "display_days"
    (days / "2024-02-31.pages").touch()
    (days / "2024-02-01.notes").touch()
    (days / "2024-01-01.pages").symlink_to(home.owner_retention_json)
    legacy = root / "display_archives"
    broken = [legacy_archive(legacy)[1] for _ in range(3)]
    (broken[0] / "extra").touch()
    (broken[1] / "1.json").symlink_to(home.owner_retention_json)
    os.link(days / "2024-02-01.notes", broken[2] / "1.json")
    for folder in broken:
        os.utime(folder, (NOW - 15 * DAY,) * 2)
    before = contents(legacy)
    rows = drain(home)
    assert rows[0]["errors"] and sum(r["deleted_items"] for r in rows) == 2
    assert len(list(days.iterdir())) == 3 and contents(legacy) == before


def test_old_folder_cost_and_cursor_after_interruption(owners):
    counts = []
    for size, (home, (root, _)) in zip((128, 1280), owners, strict=True):
        bucket = root / "display_archives/aa"
        bucket.mkdir(parents=True)
        write_archive(root)
        obsolete = root / ".display_archives.cursor.json"
        obsolete.touch()
        for index in range(size):
            folder = bucket / f"aa00000000004{index:019x}"
            folder.mkdir()
            (folder / "0.json").write_text('{"rows":[]}')
            os.utime(folder, (NOW,) * 2)

        def measured(action):
            value, calls = _file_calls(action)
            print(size, len(calls), calls.count("scandir"), calls.count("lstat"))
            assert calls.count("scandir") == 2 and calls.count("lstat") == 129 and "read" not in calls
            counts.append(len(calls))
            return value

        with patch.object(retention_scan, "current_retention_pins", wraps=retention_scan.current_retention_pins) as lookup:
            first = maintenance.maintain_display_archives_lane(request(home, commit=measured))
            print(size, "reference lookups", lookup.call_count)
            lookup.assert_not_called()
        cursor = json.loads(json.dumps(first["cursor"]))
        assert cursor == {"root": str(root), "bucket": "aa", "after": f"aa00000000004{127:019x}"}
        assert first["items"] == 128 and not obsolete.exists()
    assert counts[0] == counts[1]
    empty = bucket / ("aa" + "f" * 30)
    empty.mkdir()
    (folder / (".pages_bundle.json." + "a" * 32 + ".tmp")).touch()
    for path in (empty, folder):
        os.utime(path, (NOW - 15 * DAY,) * 2)
    with patch.object(maintenance, "_remove_old", side_effect=SystemExit), pytest.raises(SystemExit):
        maintenance.maintain_display_archives_lane(request(home, cursor))
    with patch.object(maintenance, "_expire_days", side_effect=AssertionError):
        while cursor:
            row = maintenance.maintain_display_archives_lane(request(home, cursor, maximum=999))
            assert row["items"] <= 128 and not row["errors"]
            cursor = row["cursor"]
    assert not empty.exists() and not folder.exists() and not obsolete.exists()


@pytest.mark.parametrize("owner", [0, 1], ids=["tui", "feishu"])
def test_interrupted_export_temporaries_expire_with_archive(owners, owner):
    home, roots = owners[owner]
    root = roots[owner]
    _, folder = legacy_archive(root / "display_archives")
    # 模拟停服导回在原子替换前被杀，临时页和清单沿用私有写入器的命名。
    for name in ("0", "manifest"):
        (folder / f".{name}.json.tmp-{'a' * 32}").touch()
    os.utime(folder, (NOW - 15 * DAY,) * 2)
    row = maintenance.maintain_display_archives_lane(request(home, {"root": str(root)}))
    assert row["deleted_items"] == 1 and not row["errors"] and not folder.exists()


@pytest.mark.parametrize("owner", [0, 1], ids=["tui", "feishu"])
def test_day_expiring_during_open_reports_expired(owners, owner, monkeypatch):
    home, roots = owners[owner]
    root = roots[owner]
    ref = write_archive(root, age=15)
    open_regular = archive.open_private_regular

    def expire_after_open(path):
        fd = open_regular(path)
        try:
            row = maintenance.maintain_display_archives_lane(request(home, {"root": str(root)}))
            assert row["deleted_items"] == 1 and os.fstat(fd).st_nlink == 0
        except BaseException:
            os.close(fd)
            raise
        return fd

    with monkeypatch.context() as patch:
        patch.setattr(archive, "open_private_regular", expire_after_open)
        with pytest.raises(archive.DisplayArchiveError) as during:
            archive.read_display_archive_page(store(root), ref, 0)
    with pytest.raises(archive.DisplayArchiveError) as after:
        archive.read_display_archive_page(store(root), ref, 0)
    assert during.value.code == after.value.code == "DISPLAY_ARCHIVE_EXPIRED"


@pytest.mark.parametrize("owner", [0, 1], ids=["tui", "feishu"])
@pytest.mark.parametrize("flat", [False, True], ids=["bucket", "flat"])
def test_raw_entry_budget_and_restart_across_unrelated_files(owners, owner, flat, monkeypatch):
    from contextlib import contextmanager

    from agent_py_agent.agent.common import bounded_walk, sharded_dir_routing

    home, roots = owners[owner]
    root = roots[owner]
    base = root / "display_archives"
    _, folder = legacy_archive(base, flat=flat)
    os.utime(folder, (NOW,) * 2)
    parent = folder.parent
    walked, seen = [], set()
    scandir = os.scandir
    advance = bounded_walk._DirectoryStream.__next__

    def observe(item):
        name = item.name
        if name.startswith("unrelated-"):
            seen.add(name)
        if name.startswith("unrelated-") or name in (folder.name, parent.name):
            walked.append(name)
        return item

    @contextmanager
    def directory(path):
        with scandir(path) as entries:
            yield map(observe, entries) if isinstance(path, int) else entries

    def stream_next(stream):
        return observe(advance(stream))

    def step(cursor):
        walked.clear()
        row = maintenance.maintain_display_archives_lane(request(home, cursor, maximum=1))
        assert not row["errors"] and row["items"] <= 1
        return json.loads(json.dumps(row["cursor"]))

    monkeypatch.setattr(os, "scandir", directory)
    monkeypatch.setattr(bounded_walk._DirectoryStream, "__next__", stream_next)
    counts, previous = [], 1
    for size in (1024, 10240):
        for index in range(previous, size):
            (parent / f"unrelated-{index}").touch()
        previous = size
        step({"root": str(root)})
        counts.append(len(walked))
    print(owner, flat, "原始目录项", counts)
    assert 0 < counts[0] == counts[1] <= 64

    if flat:
        # 退役标记发表后由老版本放回的平铺目录也要能找到。
        moved = folder.rename(root / "saved")
        assert sharded_dir_routing.confirm_and_mark_legacy_flat_empty(
            base, strategy="hash_prefix_2", is_legacy_entry=lambda entry: entry.name == folder.name,
        )
        moved.rename(folder)
        assert not sharded_dir_routing.legacy_fallback_enabled(base)
    os.utime(folder, (NOW - 15 * DAY,) * 2)
    seen.clear()
    cursor = {"root": str(root)}
    for _ in range(2 * size // 64 + 10):
        cursor = step(cursor)
        assert len(walked) <= 64
        if cursor.get("root") != str(root):
            break
    else:
        pytest.fail("从持久游标续扫后未能走完旧目录")
    assert len(seen) == size - 1 and not folder.exists()
    assert (parent / f"unrelated-{size - 1}").is_file()
