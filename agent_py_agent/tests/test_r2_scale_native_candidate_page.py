"""事故入口沿真实业务 HTTP 校验默认合并分页，并限制候选正文读取。"""

from pathlib import Path

from agent_py_agent.agent.memory_store import candidate_ledger
from agent_py_agent.agent.memory_store.candidates import CandidateObservation, CandidateService
from agent_py_agent.agent.user_space.owner_resolver import (
    OwnerIdentity,
    home_paths_with_owner,
    resolve_owner_home,
)
from agent_py_agent.tests.test_v13_w0_harness import v13_call, v13_native  # noqa: F401


def test_r2_scale_business_default_merge_pages_without_full_candidate_reads(v13_native, monkeypatch):  # noqa: F811
    server, agent = v13_native
    user = "r2-scale-reader"
    root = agent.home_paths.root
    owner = resolve_owner_home(root, OwnerIdentity.provider_user("feishu", user))
    paths = home_paths_with_owner(agent.home_paths, owner)
    candidate_path = Path(paths.owner_memory_candidates_jsonl)
    service = CandidateService(candidate_path)
    seeded = service.observe_many([
        CandidateObservation(
            candidate_type="long_term_fact",
            content=f"供隔离业务读取验证的记录 {index}",
            subject_key=f"scale:entry:{index}",
            scope={"scope_type": "personal", "scope_key": "personal"},
            origin="user_explicit",
            observation_id=f"scale-message-{index}",
        )
        for index in range(180)
    ])
    expected = {row.candidate_id for row in seeded}

    whole_calls = []
    bodies = []
    read_all = CandidateService.list
    read_body = candidate_ledger._read_candidate_row

    def inspect_all(self, *args, **kwargs):
        if self.path == candidate_path:
            whole_calls.append((args, kwargs))
        return read_all(self, *args, **kwargs)

    def inspect_body(index, reference, **kwargs):
        if index.root == candidate_path.parent:
            bodies.append(reference["ref"])
        return read_body(index, reference, **kwargs)

    monkeypatch.setattr(CandidateService, "list", inspect_all)
    monkeypatch.setattr(candidate_ledger, "_read_candidate_row", inspect_body)

    status, first = v13_call(server, "learning.candidates.list", {"limit": 11}, user=user)
    assert status == 200 and first["state"] == "completed", first
    first = first["data"]
    assert first["next_cursor"]
    assert len(first["items"]) == 11

    status, second = v13_call(
        server, "learning.candidates.list", {"limit": 11, "cursor": first["next_cursor"]}, user=user,
    )
    assert status == 200 and second["state"] == "completed", second
    second = second["data"]
    assert len(second["items"]) == 11 and second["next_cursor"]
    ids = [row["candidate_id"] for row in (*first["items"], *second["items"])]
    assert len(set(ids)) == 22 and set(ids) <= expected
    assert whole_calls == []
    assert len(bodies) <= 2 * (11 + 1)
