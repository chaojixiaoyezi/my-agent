from __future__ import annotations

import json
import os
import stat

import pytest

from agent_py_agent.agent.audit_group.owner_catalog import feishu_owners, registered_owners
from agent_py_agent.agent.user_space import provider_identity_projection
from agent_py_agent.agent.user_space.home_layout import home_paths
from agent_py_agent.agent.user_space.identity_store import (
    lookup_provider_identity_report,
    remember_provider_display_names,
)
from agent_py_agent.agent.user_space.provider_identity_projection import (
    read_provider_identity_projection,
)


@pytest.mark.parametrize("last_separator", [b"", b"\n", b"\n \t"])
def test_display_refresh_appends_to_large_original_ledger(tmp_path, last_separator):
    home = home_paths(tmp_path)
    original_names = {f"ou_{index:04d}": "原姓名" * 25 for index in range(5000)}
    assert remember_provider_display_names(home, provider="feishu", names=original_names) == 5000
    path = home.provider_identity_dir / "feishu.jsonl"
    first_tenant = {
        "provider": "feishu", "provider_subject_id": "ou_shared", "owner_kind": "user",
        "owner_id": "ou_a", "tenant_or_app_key": "app-a", "display_name": "租户甲",
    }
    second_tenant = {
        **first_tenant, "owner_id": "ou_b", "tenant_or_app_key": "app-b", "display_name": "租户乙",
        "policy_extension": {"tags": ["保留"]},
    }
    with path.open("ab") as handle:
        handle.write(json.dumps(first_tenant).encode() + b"\n")
        handle.write(json.dumps(second_tenant).encode() + last_separator)
    before = path.read_bytes()
    assert len(before) > 2 * 1024 * 1024
    before_stat = path.stat()

    assert remember_provider_display_names(home, provider="feishu", names={"ou_shared": "租户乙"}) == 0
    assert path.stat().st_mtime_ns == before_stat.st_mtime_ns
    assert remember_provider_display_names(home, provider="feishu", names={"ou_shared": "新姓名"}) == 1
    assert path.stat().st_ino == before_stat.st_ino
    if last_separator == b"\n \t":
        expected_prefix = before + os.linesep.encode()
    else:
        expected_prefix = before if before.endswith(b"\n") else before + b"\n"
    assert path.read_bytes().startswith(expected_prefix)
    if os.name != "nt":
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
        assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700

    projection = read_provider_identity_projection(home.root, "feishu")
    assert not projection.errors
    assert projection.tenant_rows("ou_shared")["app-a"]["display_name"] == "租户甲"
    lookup = lookup_provider_identity_report(home, provider="feishu", provider_subject_id="ou_shared")
    assert lookup.record is not None and lookup.record.owner_id == "ou_b"
    assert lookup.record.display_name == "新姓名"
    assert not lookup.load_errors
    assert lookup_provider_identity_report(
        home, provider="feishu", provider_subject_id=" ou_shared "
    ).record is None
    updated = json.loads(path.read_bytes().split(b"\n")[-2])
    assert updated.pop("display_name") == "新姓名"
    assert updated.pop("updated_at")
    assert updated == {key: value for key, value in second_tenant.items() if key != "display_name"}


@pytest.mark.parametrize("bad_tail", [b"[]\n", b'{"provider":', b"\xff", b"x" * (2 * 1024 * 1024 + 1)])
def test_display_refresh_does_not_repair_or_append_to_corrupt_ledger(tmp_path, bad_tail):
    home = home_paths(tmp_path)
    assert remember_provider_display_names(home, provider="feishu", names={"ou_one": "原名"}) == 1
    path = home.provider_identity_dir / "feishu.jsonl"
    with path.open("ab") as handle:
        handle.write(bad_tail)
    before = path.read_bytes()
    with pytest.raises(ValueError, match="PROVIDER_IDENTITY_INDEX_INVALID"):
        remember_provider_display_names(home, provider="feishu", names={"ou_one": "新名"})
    assert path.read_bytes() == before
    assert not list(path.parent.glob("*.torn-*"))
    lookup = lookup_provider_identity_report(home, provider="feishu", provider_subject_id="ou_one")
    assert lookup.record is not None and lookup.record.display_name == "原名"
    assert lookup.load_errors[0]["context"] == "identity_store.provider_identity"
    assert lookup.load_errors[0]["line_number"] == lookup.load_errors[0]["line"] == 2


def test_display_refresh_refuses_symlink_ledger_without_touching_target(tmp_path):
    home = home_paths(tmp_path)
    path = home.provider_identity_dir / "feishu.jsonl"
    path.parent.mkdir(parents=True)
    target = tmp_path / "external.jsonl"
    target.write_bytes(b"")
    try:
        path.symlink_to(target)
    except (OSError, NotImplementedError):
        pytest.skip("当前用户没有创建符号链接的权限")
    with pytest.raises((OSError, ValueError)):
        remember_provider_display_names(home, provider="feishu", names={"ou_one": "新名"})
    assert path.is_symlink()
    assert target.read_bytes() == b""
    lookup = lookup_provider_identity_report(home, provider="feishu", provider_subject_id="ou_one")
    assert lookup.record is None
    assert lookup.load_errors[0]["context"] == "identity_store.provider_identity"



def test_audit_owner_catalog_retains_tenant_precedence_above_old_file_cap(tmp_path):
    home = home_paths(tmp_path)
    path = home.provider_identity_dir / "feishu.jsonl"
    path.parent.mkdir(parents=True)
    template = {"provider": "feishu", "owner_kind": "user"}
    first = {**template, "provider_subject_id": "ou_a", "tenant_or_app_key": "app-a", "owner_id": "ou_shared"}
    second = {
        **template, "provider_subject_id": "ou_b", "tenant_or_app_key": "app-b", "owner_id": "ou_shared",
        "display_name": "租户乙", "status": "inactive", "updated_at": "2026-11-30",
    }
    distinct = {**first, "tenant_or_app_key": "app-c", "owner_id": "ou_distinct"}
    filler = {
        **template, "provider_subject_id": "ou_filler", "owner_id": "ou_filler",
        "extension": "x" * (1024 * 1024),
    }
    rows = [first, second, distinct, *([filler] * 5), {**first, "display_name": "租户甲刷新"}]
    with path.open("w", encoding="utf-8") as output:
        for row in rows:
            output.write(json.dumps(row) + "\n")
    assert path.stat().st_size > 4 * 1024 * 1024

    result = feishu_owners(home.root)
    assert [row["owner_id"] for row in result] == [
        "providers/feishu/users/ou_shared", "providers/feishu/users/ou_distinct", "providers/feishu/users/ou_filler",
    ]
    assert result[0] == {
        "owner_id": "providers/feishu/users/ou_shared", "owner_kind": "user", "display_name": "租户乙",
        "status": "disabled", "in_audit_group": False, "updated_at": "2026-11-30",
    }
    assert result[1]["status"] == "enabled"
    with path.open("ab") as output:
        output.write(b"[]\n")
    assert registered_owners(home.root, include_local=False) == (
        [], [{"owner_id": "", "source": "feishu_accounts", "code": "SOURCE_UNAVAILABLE"}],
    )


def test_repeated_names_compact_without_losing_history_or_tenant_order(tmp_path):
    home = home_paths(tmp_path)
    names = {f"ou_stable_{i}": f"姓名不变{i}" for i in range(100)}
    assert remember_provider_display_names(home, provider="feishu", names=names, observed_at_ms=1) == len(names)
    path = home.provider_identity_dir / "feishu.jsonl"
    initial_size = path.stat().st_size
    base = {"provider": "feishu", "provider_subject_id": "ou_shared", "owner_kind": "user"}
    authority_rows = [
        {**base, "owner_id": "ou_a", "tenant_or_app_key": "app-a", "display_name": "甲原名", "extension": {"v": [1]}},
        {**base, "owner_id": "ou_b", "tenant_or_app_key": "app-b", "display_name": "乙姓名"},
        {**base, "owner_id": "ou_a", "tenant_or_app_key": "app-a", "display_name": "甲新名",
         "extension": {"v": [1]}, "display_name_observed_at_ms": 2},
        {**base, "owner_id": "ou_a", "tenant_or_app_key": "app-a", "display_name": "甲新名",
         "extension": {"v": [True]}, "display_name_observed_at_ms": 3},
    ]
    exact_lines = [json.dumps(row, ensure_ascii=False).encode() for row in authority_rows]
    with path.open("ab") as ledger:
        ledger.write(b"\n".join(exact_lines) + "\n\u3000\n".encode())
    sizes = [path.stat().st_size]

    for tick in range(2, 49):
        assert remember_provider_display_names(home, provider="feishu", names=names, observed_at_ms=tick) == len(names)
        sizes.append(path.stat().st_size)
    assert any(before > after for before, after in zip(sizes, sizes[1:]))
    assert max(sizes) < 6 * initial_size
    before = path.read_bytes()
    assert all(line in before.splitlines() for line in exact_lines)
    assert "\n\u3000\n".encode() in before
    assert remember_provider_display_names(home, provider="feishu", names={"ou_stable_0": "迟到的旧名"},
                                          observed_at_ms=47) == 0
    assert path.read_bytes() == before
    view = read_provider_identity_projection(home.root, "feishu")
    assert not view.errors and view.latest("ou_stable_0")["display_name_observed_at_ms"] == 48
    assert view.latest("ou_shared")["owner_id"] == "ou_a"
    assert [row["owner_id"] for row in view.tenant_rows_in_ledger_order()
            if row["provider_subject_id"] == "ou_shared"] == ["ou_a", "ou_b"]
    assert view.tenant_rows("ou_shared")["app-a"]["extension"]["v"] == (True,)
    if os.name != "nt":
        assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_compaction_cannot_replace_a_different_source_generation(tmp_path, monkeypatch):
    home = home_paths(tmp_path)
    names = {f"ou_stable_{i}": "固定姓名" for i in range(200)}
    for tick in range(1, 15):
        remember_provider_display_names(home, provider="feishu", names=names, observed_at_ms=tick)
        if read_provider_identity_projection(home.root, "feishu").should_compact_observations():
            break
    else:
        pytest.fail("测试须抵达实际压实条件")
    path = home.provider_identity_dir / "feishu.jsonl"
    before = path.read_bytes()
    late_row = b'{"provider":"feishu","provider_subject_id":"ou_later","owner_id":"ou_later"}\n'
    write = provider_identity_projection.write_chunks_atomic_beneath

    def interleave(root, parts, chunks, *, before_replace):
        def verify_after_append():
            with path.open("ab") as ledger:
                ledger.write(late_row)
            before_replace()

        return write(root, parts, chunks, before_replace=verify_after_append)

    monkeypatch.setattr(provider_identity_projection, "write_chunks_atomic_beneath", interleave)
    with pytest.raises(BlockingIOError, match="changed before compaction publish"):
        remember_provider_display_names(home, provider="feishu", names={"ou_stable_0": "尚未发布"},
                                        observed_at_ms=1000)
    assert path.read_bytes() == before + late_row
    assert not list(path.parent.glob("*.tmp-*"))
    assert read_provider_identity_projection(home.root, "feishu").latest("ou_later") is not None


def test_display_observation_watermark_advances_with_same_name_and_rejects_older_events(tmp_path):
    home = home_paths(tmp_path)
    path = home.provider_identity_dir / "feishu.jsonl"

    def remember(name, observed_at_ms=None):
        return remember_provider_display_names(
            home, provider="feishu", names={"ou_shared": name}, observed_at_ms=observed_at_ms,
        )

    assert remember("原名", 0) == 1
    assert remember("无时间冲突", 0) == 0
    assert remember("原名", 2000) == 1
    before = path.read_bytes()
    assert remember("旧名", 1999) == 0
    assert remember("时间冲突", 2000) == 0
    assert remember("无时间冲突", 0) == 0
    assert remember("原名") == 0
    assert path.read_bytes() == before

    assert remember("旧入口更新") == 1
    assert remember("迟到旧事件", 1999) == 0
    assert remember("新事件", 2001) == 1
    rows = [json.loads(line) for line in path.read_bytes().splitlines()]
    assert [row["display_name_observed_at_ms"] for row in rows] == [0, 2000, 2000, 2001]
    assert [row["display_name"] for row in rows] == ["原名", "原名", "旧入口更新", "新事件"]
    assert rows[0]["owner_id"] == rows[-1]["owner_id"] == "ou_shared"


@pytest.mark.parametrize("timestamp", [-1, True, 12.5, "123"])
def test_invalid_observation_timestamp_does_not_create_ledger(tmp_path, timestamp):
    home = home_paths(tmp_path)
    with pytest.raises(ValueError, match="PROVIDER_DISPLAY_OBSERVATION_INVALID"):
        remember_provider_display_names(
            home, provider="feishu", names={"ou_new": "新名"}, observed_at_ms=timestamp,
        )
    assert not home.provider_identity_dir.exists()


def test_feishu_display_helper_can_report_original_nonblocking_contention(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    from agent_py_agent.agent.common.json_io import locked_json_path
    from agent_py_agent.agent.user_space.identity_store import remember_feishu_display_name

    home = home_paths(tmp_path)
    path = home.provider_identity_dir / "feishu.jsonl"
    acquired, release = Event(), Event()

    def hold_lock():
        with locked_json_path(path):
            acquired.set()
            assert release.wait(5)

    kwargs = {"open_id": "ou_busy", "display_name": "姓名", "observed_at_ms": 1000}
    with ThreadPoolExecutor(max_workers=1) as pool:
        lock = pool.submit(hold_lock)
        try:
            assert acquired.wait(5)
            assert not remember_feishu_display_name(home, **kwargs)
            with pytest.raises(BlockingIOError):
                remember_feishu_display_name(home, **kwargs, raise_on_busy=True)
            assert not path.exists()
        finally:
            release.set()
        lock.result()

    assert remember_feishu_display_name(home, **kwargs, raise_on_busy=True)
    assert not remember_feishu_display_name(home, **kwargs, raise_on_busy=True)
    assert json.loads(path.read_bytes())["display_name_observed_at_ms"] == 1000
