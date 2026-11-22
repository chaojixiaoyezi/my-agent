"""规范 owner 策略读取与真实写准入拒绝。"""
from __future__ import annotations

import json

import pytest

from agent_py_agent.agent.user_space.home_layout import ensure_my_agent_home
from agent_py_agent.agent.user_space.owner_policy import resolve_effective_owner_policy
from agent_py_agent.agent.user_space.owner_quota import (
    OwnerQuotaChange,
    OwnerQuotaExceeded,
    OwnerQuotaUnavailable,
    owner_quota_enforcer_from_policy,
)


@pytest.mark.parametrize("disk_mb", [True, False, "", "one", "-1", "1.0", 1.0, 1.5, None, {}, [], -1])
def test_present_invalid_disk_limit_is_unavailable_before_mutation(tmp_path, disk_mb):
    home = ensure_my_agent_home(tmp_path)
    policy = home.owner_quota_json
    current = json.loads(policy.read_text())
    policy.write_text(json.dumps({**current, "max_disk_mb": disk_mb}))
    gate = owner_quota_enforcer_from_policy(home.owner_home_dir)
    target = home.owner_home_dir / "candidate-bytes"
    assert not gate.policy_available
    with pytest.raises(OwnerQuotaUnavailable, match="max_disk_mb") as refused:
        with gate.reserve([OwnerQuotaChange(target, 1)]):
            target.write_bytes(b"x")
    assert refused.value.reason_code == "invalid_max_disk_mb"
    assert not target.exists()


@pytest.mark.parametrize(
    ("form", "bytes_limit"),
    [("missing_field", 0), ("missing_file", 0), (0, 0), (1, 2**20),
     ("0", 0), ("1", 2**20), (2**100, 2**120), (str(2**100), 2**120)],
)
def test_legacy_absence_zero_and_valid_finite_limits_remain_available(tmp_path, form, bytes_limit):
    home = ensure_my_agent_home(tmp_path)
    policy = home.owner_quota_json
    current = json.loads(policy.read_text())
    if form == "missing_file":
        policy.unlink()
    elif form == "missing_field":
        current.pop("max_disk_mb")
        policy.write_text(json.dumps(current))
    else:
        policy.write_text(json.dumps({**current, "max_disk_mb": form}))
    gate = owner_quota_enforcer_from_policy(home.owner_home_dir)
    assert gate.policy_available
    assert gate.max_bytes == bytes_limit
    target = home.owner_home_dir / "candidate-bytes"
    if bytes_limit:
        with pytest.raises(OwnerQuotaExceeded):
            with gate.reserve([OwnerQuotaChange(target, bytes_limit + 1)]):
                target.write_bytes(b"must not write")
        assert not target.exists()
    with gate.reserve([OwnerQuotaChange(target, 1)]) as projection:
        assert bool(projection) == (bytes_limit > 0)
        target.write_bytes(b"x")
    assert target.read_bytes() == b"x"


@pytest.mark.parametrize(
    ("parent_mb", "child_mb", "effective_mb", "has_quota_error"),
    [(8, 0, 8, False), ("8", "32", 8, False), (8, "1", 1, False),
     (8, True, 8, True), (True, 1, 1, True)],
)
def test_effective_owner_keeps_caps_and_reports_inherited_quota_failure(
    tmp_path, parent_mb, child_mb, effective_mb, has_quota_error,
):
    parent = ensure_my_agent_home(tmp_path / "parent")
    child = ensure_my_agent_home(tmp_path / "child")
    for home, disk_mb in ((parent, parent_mb), (child, child_mb)):
        current = json.loads(home.owner_quota_json.read_text())
        home.owner_quota_json.write_text(json.dumps({**current, "max_disk_mb": disk_mb}))

    effective = resolve_effective_owner_policy(
        child, parent_policy=resolve_effective_owner_policy(parent),
    )
    quota_errors = [
        error for error in effective.load_errors if error["context"] == "owner_policy.quota"
    ]
    assert effective.max_disk_mb == effective_mb
    assert bool(quota_errors) == has_quota_error
    if quota_errors:
        assert quota_errors[0]["reason_code"] == "invalid_max_disk_mb"
