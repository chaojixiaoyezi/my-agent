"""用新解释器计量全权首请，另核对布局印记相同、其他账号来源不同的冷读。"""
import json
import os
import subprocess
import sys
from dataclasses import replace
from itertools import pairwise
from pathlib import Path

import pytest

_OPERATIONS = ("write", "freeze", "snapshot", "full", "scoped")
_SIZES = (1, 100, 2000, 11400)
# e137abcac 实测的全权沙箱五类调用合计。1 户包含固定开销，其余三档每多一户均多 64 次。
_BASELINE_FULL_ONE = {
    "tui": {"start": 750, "create": 796, "source": 1456, "delete": 733},
    "feishu": {"start": 890, "create": 934, "source": 1594, "delete": 871},
}
_TOOL = "PERSONA_WRITE_REQUIRES_TOOL"
_INVALID = "PATH_AGENTS_SOURCE_PROTECTION_INVALID"


def _measure(root, home, operation, sequence):
    # 导入期不能替换 os.stat，模块会用原函数身份检查 dir_fd 支持。
    startup = dict.fromkeys((os.lstat, os.stat, os.open, os.scandir, os.listdir), 0)

    def count_imports(frame, event, fn):
        if event == "c_call" and fn in startup:
            startup[fn] += 1

    sys.setprofile(count_imports)
    try:
        from agent_py_agent.agent import path_access_policy as policy
        from agent_py_agent.agent.attempt.sandbox import build_macos_sandbox_profile
        from agent_py_agent.agent.capability.agents_source_processes import (
            process_source_configurations,
        )
        from agent_py_agent.agent.capability.persona_repository import (
            PersonaMutationRequest,
            PersonaRepository,
        )
        from agent_py_agent.agent.user_space.local_user_lifecycle import LocalUserLifecycle
        from agent_py_agent.agent.user_space.local_user_store import LocalUserStore
        from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity
        from agent_py_agent.tests.test_persona_process_o1 import _select
        from agent_py_agent.tests.test_persona_write_scan_o1 import _count
        from agent_py_agent.tests.test_sandbox_profile_perf import _spec
    finally:
        sys.setprofile(None)

    counts = {"imports": tuple(startup.values())}
    main = root / "owners/local/main"
    uid = f"writer{sequence}"
    other = root / "owners/local" / uid
    source = other / "guide.md"
    target = home / "workspace/existing.txt"

    def record(stage):
        def request():
            if operation == "write":
                gate = policy.PathAccessPolicy.from_values(mode="full", agent_home_root=root)
                return gate.check_write(target)
            if operation == "freeze":
                return process_source_configurations(home, full_access=True)
            if operation == "snapshot":
                return policy.persona_process_protection_snapshot(home, all_owners=True)
            spec = _spec(root, home, scoped=operation == "scoped", compact=True)
            return build_macos_sandbox_profile(replace(
                spec, attempt_view=task, staging_root=task, extra_write_roots=(task,),
            ))

        if operation in ("full", "scoped"):
            # 各次均使用全新的任务写根，排除 Git 发现缓存命中与否的时钟差异。
            task = home / "workspace" / f"task-{sequence}-{stage}"
            task.mkdir()
        result, counts[stage] = _count(request)
        # 逐项对照 e137abcac 的判定。其他账号只在切源后至删除前入选，单账号沙箱始终隔离。
        selected = stage == "source"
        if operation == "write":
            assert result.allowed and not result.code, result
            gate = policy.PathAccessPolicy.from_values(mode="full", agent_home_root=root)
            soul = gate.check_write(home / "SOUL.md")
            guide = gate.check_write(source)
            assert (soul.allowed, soul.code) == (False, _TOOL)
            assert (guide.allowed, guide.code) == (not selected, _TOOL if selected else "")
        elif operation == "freeze":
            expected = {str(main): ("local/main", "owner_default", str(main / "AGENTS.md"), 1, 0)}
            if selected:
                expected[str(other)] = (f"local/{uid}", "local_path", str(source), 1, 1)
            assert dict(result) == expected
        elif operation == "snapshot":
            homes = {home, main, other} if selected else {home, main}
            paths = {owner / name for owner in homes for name in ("SOUL.md", "USER.md", "AGENTS.md", "persona")}
            if selected:
                paths.add(source)
            assert {item.path for item in result} == paths
        else:
            assert str(home / "SOUL.md") in result
            assert (str(source) in result) == (selected and operation == "full")

    record("start")
    users = LocalUserLifecycle(LocalUserStore(root), revalidate=lambda: None)
    created = users.create(uid, idempotency_key=f"persona-first-create-{sequence}")
    record("create")
    repository = PersonaRepository(owner_home=other, soul_path=other / "SOUL.md",
                                   user_path=other / "USER.md", agents_path=other / "AGENTS.md")
    repository.mutate(PersonaMutationRequest("user", "add", content="偏好简短回答", confirmed=True))
    record("persona")
    (other / "AGENTS.md").write_text("synthetic instructions\n")
    _select(root, other, source)
    record("source")
    users.delete(uid, actor_owner=OwnerIdentity.local_main(), expected_revision=created.user.revision,
                 running_work=lambda _: False)
    record("delete")
    return counts


def _fresh(root, *args):
    output = subprocess.check_output(
        [sys.executable, "-B", "-X", "gil=0", __file__, str(root), *map(str, args)],
        env={**os.environ, "MY_AGENT_HOME": str(root)}, text=True,
    )
    return json.loads(output)


@pytest.fixture(scope="module")
def first_requests(tmp_path_factory):
    from agent_py_agent.tests.test_persona_write_scan_o1 import _home_fixture

    work = tmp_path_factory.mktemp("persona-first").resolve()
    samples = {}
    for size in _SIZES:
        root = work / f"size{size}" / "store"
        main, peer = _home_fixture(root, size)
        calls = {}
        for channel, home in (("tui", main), ("feishu", peer)):
            for op in _OPERATIONS:
                calls[channel, op] = _fresh(root, home, op, len(calls))
        with (work / "counts.jsonl").open("a", encoding="utf-8") as stream:
            print(json.dumps({"size": size, "calls": {"/".join(k): v for k, v in calls.items()}}), file=stream)
        samples[size] = calls
    return samples


def test_no_pending_inventory_refusal_and_decisions_match(first_requests):
    # 每个子进程都在没有接管、预热或重试的情况下完成五个阶段的真实调用和逐项断言。
    assert all(len(batch) == 2 * len(_OPERATIONS) for batch in first_requests.values())


@pytest.mark.parametrize("channel", ["tui", "feishu"])
@pytest.mark.parametrize("operation,per_owner", [("write", 5), ("freeze", 5), ("snapshot", 5), ("full", 6)])
def test_linear_first_request_cost_reduction_and_baseline_decisions(first_requests, channel, operation, per_owner):
    # 成本仍随户数增长，本测试锁定的是降幅和判定一致。每户增量由基线的 5、6、5、64 降至或保持在 5、5、5、6。
    samples = {size: first_requests[size][channel, operation] for size in _SIZES}
    for size, counts in samples.items():
        assert counts["imports"] == samples[1]["imports"], size
        if operation == "freeze":
            # 人格写入后冻结可能命中或重读 main，均不得枚举账号，调用量应在单户冷读以内。
            assert counts["persona"][3] == 0, size
            assert sum(counts["persona"]) <= sum(samples[1]["start"]), size
        else:
            assert counts["persona"] == samples[1]["persona"], size

    for stage in ("start", "create", "source", "delete"):
        totals = {size: sum(counts[stage]) for size, counts in samples.items()}
        for small, large in pairwise(_SIZES):
            assert totals[large] - totals[small] <= per_owner * (large - small), (stage, totals)
        if operation == "full":
            for size, total in totals.items():
                baseline = _BASELINE_FULL_ONE[channel][stage] + 64 * (size - 1)
                # 小档含固定开销，总量不许超过基线。两个大档连同固定开销也要降至基线的 1/8 以内。
                assert total * (8 if size >= 2000 else 1) <= baseline, (stage, size, total, baseline)


@pytest.mark.parametrize("channel", ["tui", "feishu"])
def test_scoped_first_request_file_calls_stay_constant(first_requests, channel):
    for size in _SIZES[1:]:
        assert first_requests[size][channel, "scoped"] == first_requests[1][channel, "scoped"], size


def _cold_decisions(root, peer, state):
    from agent_py_agent.agent import path_access_policy as policy
    from agent_py_agent.agent.attempt.sandbox import (
        SandboxUnavailableError,
        build_macos_sandbox_profile,
    )
    from agent_py_agent.agent.capability.agents_source_contract import AgentsContractError
    from agent_py_agent.agent.capability.agents_source_processes import (
        process_source_configurations,
    )
    from agent_py_agent.tests.test_sandbox_profile_perf import _spec

    main = root / "owners/local/main"
    gate = policy.PathAccessPolicy.from_values(mode="full", agent_home_root=root)
    source = root.parent / "guide.md"
    ordinary = main / "workspace/existing.txt"
    if state == "broken":
        assert gate.check_write(ordinary).code == _INVALID
        with pytest.raises(AgentsContractError, match="AGENTS_SOURCE_CONFIG_INVALID"):
            process_source_configurations(main, full_access=True)
        with pytest.raises(policy.AgentsSourceProtectionError, match=_INVALID):
            policy.persona_process_protection_snapshot(main, all_owners=True)
        with pytest.raises(SandboxUnavailableError, match=_INVALID):
            build_macos_sandbox_profile(_spec(root, main, compact=True))
    else:
        selected = state == "selected"
        assert gate.check_write(ordinary).allowed
        assert gate.check_write(source).code == (_TOOL if selected else "")
        frozen = dict(process_source_configurations(main, full_access=True))
        assert (str(peer) in frozen) == selected
        if selected:
            assert frozen[str(peer)][2:] == (str(source), 1, 1)
        items = policy.persona_process_protection_snapshot(main, all_owners=True)
        assert (source in {item.path for item in items}) == selected
        profile = build_macos_sandbox_profile(_spec(root, main, compact=True))
        assert (str(source) in profile) == selected
    assert build_macos_sandbox_profile(_spec(root, main, scoped=True, compact=True))
    return state


def test_equal_layout_stamps_require_different_cold_decisions(tmp_path):
    from agent_py_agent.agent import path_access_policy as policy
    from agent_py_agent.tests.test_persona_process_o1 import _select
    from agent_py_agent.tests.test_persona_write_scan_o1 import _home_fixture

    root = tmp_path.resolve() / "store"
    main, peer = _home_fixture(root, 2000)
    other = peer.with_name("person01234")
    _select(root, other, root.parent / "guide.md")
    config = other / "persona/agents_source.json"
    original = config.read_bytes()
    config.unlink()
    owners = root / "owners"
    containers = (owners, owners / "local", owners / "local/users", owners / "providers",
                  peer.parent, peer.parent.parent / "groups")

    def stamps():
        return tuple(policy._persona_dir_stamp(path) for path in containers)

    before = stamps()
    assert _fresh(root, other, "default") == "default"
    config.write_bytes(original)
    assert stamps() == before
    assert _fresh(root, other, "selected") == "selected"
    config.write_bytes(b"{")
    assert stamps() == before
    assert _fresh(root, other, "broken") == "broken"

    # 已跑过的解释器也要在另一户发布后看见原先未入选的坏记录。
    config.unlink()
    gate = policy.PathAccessPolicy.from_values(mode="full", agent_home_root=root)
    target = main / "workspace/existing.txt"
    assert gate.check_write(target).allowed
    config.write_bytes(b"{")
    _select(root, main, main / "new.md")
    assert gate.check_write(target).code == _INVALID


if __name__ == "__main__":
    store, owner = map(Path, sys.argv[1:3])
    if len(sys.argv) == 4:
        print(json.dumps(_cold_decisions(store, owner, sys.argv[3])))
    else:
        print(json.dumps(_measure(store, owner, *sys.argv[3:])))
