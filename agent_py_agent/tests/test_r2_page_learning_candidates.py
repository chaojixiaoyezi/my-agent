"""真实 V13 调用覆盖候选混排、S1 裁剪锁序与原档版本。"""
from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager

from agent_py_agent.agent.business_spaces import v13_w11_skills_learning as web
from agent_py_agent.agent.capability import skill_proposals as skill
from agent_py_agent.agent.memory_store.candidates import CandidateService
from agent_py_agent.tests import test_consolidated_c9_g1 as c9

v13_native = c9.v13_native


def _page(server, **params):
    return c9.v13_call(server, "learning.candidates.list", params, user=c9.USER)


def test_mixed_native_candidates_project_only_a_bounded_page(v13_native, monkeypatch):
    server, agent = v13_native
    seeded = [c9._seed_lesson(agent, f"隔离的不同来源经验正文 {i}") for i in range(8)]
    expected = sorted(
        [(candidate.created_at, candidate.candidate_id, "memory") for candidate, _ in seeded]
        + [(proposal.created_at, proposal.proposal_id, "skill") for _, proposal in seeded],
        key=lambda row: (row[:2], row[2] == "memory"), reverse=True,
    )
    counts = dict(memory=0, skill=0)
    memory, proposal = web._memory_row, web._proposal_row

    def count_memory(candidate, now):
        counts["memory"] += 1
        return memory(candidate, now)

    def count_proposal(row):
        counts["skill"] += 1
        return proposal(row)

    monkeypatch.setattr(web, "_memory_row", count_memory)
    monkeypatch.setattr(web, "_proposal_row", count_proposal)
    cursor, actual = None, []
    for _ in range(len(expected) + 1):
        counts.update(memory=0, skill=0)
        status, body = _page(server, limit=1, cursor=cursor) if cursor else _page(server, limit=1)
        assert status == 200, body
        assert counts["memory"] <= 2 and counts["skill"] <= 2, counts
        data = body["data"]
        actual.extend((row["created_at"], row["candidate_id"], row["kind"]) for row in data["items"])
        cursor = data["next_cursor"]
        if cursor is None:
            assert data["coverage"] == "complete"
            break
        assert data["coverage"] == "partial"
    else:
        raise AssertionError("candidate cursor did not finish")
    assert actual == expected

    candidate, _ = seeded[0]
    CandidateService(c9._user_paths(agent).owner_memory_candidates_jsonl).transition(
        candidate.candidate_id, "rejected", reviewer="test",
    )
    status, body = _page(server, status="rejected")
    assert status == 200, body
    assert [row["candidate_id"] for row in body["data"]["items"]] == [candidate.candidate_id]
    status, body = _page(server, kind="skill", status="previewed")
    assert status == 200 and body["data"]["items"] == [], body


def test_skill_cursor_keeps_order_and_expires_after_native_write(v13_native):
    server, agent = v13_native
    proposals = [c9._seed_lesson(agent, f"筛选和游标经验 {i}")[1] for i in range(3)]
    ordered = sorted((row.proposal_id for row in proposals), reverse=True)
    status, body = _page(server, kind="skill", status="pending", limit=1)
    assert status == 200, body
    cursor = body["data"]["next_cursor"]
    assert [row["candidate_id"] for row in body["data"]["items"]] == ordered[:1]
    status, body = _page(server, kind="skill", status="pending", limit=2, cursor=cursor)
    assert status == 200, body
    assert [row["candidate_id"] for row in body["data"]["items"]] == ordered[1:]
    status, body = _page(server, kind="skill", status="rejected", cursor=cursor)
    assert status == 410 and body["error"]["code"] == "CURSOR_EXPIRED", body
    proposals_service = skill.SkillProposalService(c9._user_paths(agent))
    assert proposals_service.reject(ordered[1], 1).ok
    status, body = _page(server, kind="skill", status="pending", limit=2, cursor=cursor)
    assert status == 410 and body["error"]["code"] == "CURSOR_EXPIRED", body
    status, body = _page(server, kind="skill", status="rejected")
    assert status == 200, body
    assert [row["candidate_id"] for row in body["data"]["items"]] == [ordered[1]]


def test_maintenance_checkpoint_does_not_expire_proposal_cursor(v13_native, monkeypatch):
    from agent_py_agent.agent.user_space import directory_paging

    server, agent = v13_native
    for i in range(3):
        c9._seed_lesson(agent, f"维护游标不是候选变动 {i}")
    service = skill.SkillProposalService(c9._user_paths(agent))
    status, body = _page(server, kind="skill", limit=1)
    assert status == 200, body
    user_cursor = body["data"]["next_cursor"]

    actual_page = directory_paging.directory_page

    def tiny_page(root, parts, cursor, limit, **options):
        return actual_page(root, parts, cursor, 1, **options)

    with monkeypatch.context() as patch:
        patch.setattr(directory_paging, "directory_page", tiny_page)
        assert service.prune_orphaned() == 0
        checkpoint = service.directory.with_name(skill._PRUNE_CURSOR_NAME)
        first = skill._read_prune_cursor(checkpoint)
        assert first
        assert service.prune_orphaned() == 0
        assert skill._read_prune_cursor(checkpoint) != first
    status, body = _page(server, kind="skill", limit=1, cursor=user_cursor)
    assert status == 200, body


def test_curator_source_io_allows_list_and_proposal_cas(v13_native, monkeypatch):
    server, agent = v13_native
    _, proposal = c9._seed_lesson(agent)
    service = skill.SkillProposalService(c9._user_paths(agent))
    source_started, allow_source = threading.Event(), threading.Event()

    def gated_source(_service, _source):
        source_started.set()
        assert allow_source.wait(10)
        raise skill.SkillProposalError(skill.CODE_SOURCE_MISSING)

    monkeypatch.setattr(skill, "_verify_source", gated_source)
    with ThreadPoolExecutor(max_workers=2) as pool:
        prune = pool.submit(service.prune_orphaned)
        assert source_started.wait(5)
        try:
            read = pool.submit(_page, server, kind="skill", limit=1)
            status, body = read.result(timeout=5)
            assert status == 200, body
            assert body["data"]["items"][0]["candidate_id"] == proposal.proposal_id
            assert service.reject(proposal.proposal_id, 1).ok
        finally:
            allow_source.set()
        assert prune.result(timeout=10) == 0
    assert service.show(proposal.proposal_id).status == skill.PROPOSAL_REJECTED


def test_prune_retains_proposal_if_source_reappears_before_unlink(v13_native, monkeypatch):
    _, agent = v13_native
    candidate, proposal = c9._seed_lesson(agent)
    service = skill.SkillProposalService(c9._user_paths(agent))
    baseline = service.candidates_path.read_bytes()
    service.candidates_path.write_bytes(b"")
    waiting, proceed = threading.Event(), threading.Event()
    original = service._locked

    @contextmanager
    def gated_lock():
        waiting.set()
        assert proceed.wait(10)
        with original():
            yield

    monkeypatch.setattr(service, "_locked", gated_lock)
    with ThreadPoolExecutor(max_workers=1) as pool:
        prune = pool.submit(service.prune_orphaned)
        try:
            assert waiting.wait(5)
            service.candidates_path.write_bytes(baseline)
            assert CandidateService(service.candidates_path).get(candidate.candidate_id) == candidate
        finally:
            proceed.set()
        assert prune.result(timeout=10) == 0
    assert service.show(proposal.proposal_id).status == skill.PROPOSAL_PENDING


def test_confirmation_revalidates_source_when_writer_waits(v13_native, monkeypatch):
    _, agent = v13_native
    candidate, proposal = c9._seed_lesson(agent)
    service = skill.SkillProposalService(c9._user_paths(agent))
    waiting, proceed = threading.Event(), threading.Event()
    original = service._locked

    @contextmanager
    def gated_lock():
        waiting.set()
        assert proceed.wait(10)
        with original():
            yield

    monkeypatch.setattr(service, "_locked", gated_lock)
    with ThreadPoolExecutor(max_workers=1) as pool:
        confirm = pool.submit(service.confirm, proposal.proposal_id, 1)
        try:
            assert waiting.wait(5)
            CandidateService(service.candidates_path).redact_content(content_hashes={candidate.content_hash})
        finally:
            proceed.set()
        outcome = confirm.result(timeout=10)
    assert not outcome.ok and outcome.code == skill.CODE_SOURCE_REDACTED
    assert service.show(proposal.proposal_id).status == skill.PROPOSAL_PENDING
    assert not (service.skills_root / proposal.target.skill_name).exists()


def test_same_owner_cold_projection_is_single_flight(v13_native, monkeypatch):
    server, agent = v13_native
    c9._seed_lesson(agent)
    building, proceed = threading.Event(), threading.Event()
    original = skill._read_proposal

    def gated_read(path):
        if not building.is_set():
            building.set()
            assert proceed.wait(10)
        return original(path)

    monkeypatch.setattr(skill, "_read_proposal", gated_read)
    with ThreadPoolExecutor(max_workers=2) as pool:
        initial = pool.submit(_page, server, kind="skill", limit=1)
        try:
            assert building.wait(5)
            peer = pool.submit(_page, server, kind="skill", limit=1)
            status, body = peer.result(timeout=5)
            assert status == 503 and body["error"]["code"] == "HOST_NOT_READY", body
        finally:
            proceed.set()
        status, body = initial.result(timeout=10)
        assert status == 200, body
    status, body = _page(server, kind="skill", limit=1)
    assert status == 200, body


def test_cold_skill_index_advances_with_bounded_native_reads(v13_native, monkeypatch):
    server, agent = v13_native
    for i in range(5):
        c9._seed_lesson(agent, f"有界恢复经验 {i}")
    monkeypatch.setattr(skill, "_S1_PRUNE_MAX_INSPECT_COUNT", 3)
    original = skill._read_proposal
    reads = 0

    def track(path):
        nonlocal reads
        reads += 1
        return original(path)

    monkeypatch.setattr(skill, "_read_proposal", track)
    first_status, first = _page(server, kind="skill", limit=1)
    assert first_status == 503 and first["error"]["code"] == "HOST_NOT_READY", first
    assert reads <= 3
    for _ in range(10):
        reads = 0
        status, body = _page(server, kind="skill", limit=1)
        assert reads <= 5
        if status == 200:
            break
        assert status == 503, body
    else:
        raise AssertionError("legacy proposal projection never became ready")
    assert len(body["data"]["items"]) == 1
    reads = 0
    status, body = _page(server, kind="skill", limit=1, cursor=body["data"]["next_cursor"])
    assert status == 200 and reads == 2, body


def _observe_follower_wait(monkeypatch, count=1):
    from agent_py_agent.agent.business_spaces import learning_candidate_flights as flights

    waiting = threading.Event()
    original = flights._Flight
    observed = set()
    lock = threading.Lock()

    class ObservedEvent(threading.Event):
        def wait(self, timeout=None):
            with lock:
                observed.add(threading.get_ident())
                if len(observed) >= count:
                    waiting.set()
            return super().wait(timeout)

    monkeypatch.setattr(flights, "_Flight", lambda: original(finished=ObservedEvent()))
    return waiting


def test_shared_native_page_performs_one_physical_lookup(v13_native, monkeypatch):
    from agent_py_agent.agent.memory_store import candidate_ledger

    server, agent = v13_native
    for i in range(5):
        c9._seed_lesson(agent, f"真实候选来源 {i}")
    read = CandidateService.readonly_page
    read_body = candidate_ledger._read_candidate_row

    for clients in (2, 4, 8):
        with monkeypatch.context() as patch:
            waiting = _observe_follower_wait(patch, count=clients - 1)
            started, proceed = threading.Event(), threading.Event()
            physical = []

            def hold(self, **kwargs):
                started.set()
                assert proceed.wait(10)
                return read(self, **kwargs)

            def body(*args, **kwargs):
                physical.append(True)
                return read_body(*args, **kwargs)

            patch.setattr(CandidateService, "readonly_page", hold)
            patch.setattr(candidate_ledger, "_read_candidate_row", body)
            with ThreadPoolExecutor(max_workers=clients) as pool:
                first = pool.submit(_page, server, kind="memory", limit=4)
                assert started.wait(5)
                followers = [pool.submit(_page, server, kind="memory", limit=4) for _ in range(clients - 1)]
                try:
                    assert waiting.wait(5)
                finally:
                    proceed.set()
                outcomes = [call.result(timeout=10) for call in (first, *followers)]
            assert [status for status, _ in outcomes] == [200] * clients
            expected = outcomes[0][1]["data"]
            assert all(result["data"] == expected for _, result in outcomes)
            assert len(physical) == 5, (clients, len(physical))

            status, result = _page(server, kind="memory", limit=4)
            assert status == 200 and result["data"] == expected
            assert len(physical) == 10, (clients, len(physical))


def test_candidate_flight_leader_abort_does_not_cancel_follower(tmp_path, monkeypatch):
    from agent_py_agent.agent.business_spaces.learning_candidate_flights import read_candidate_cards
    from agent_py_agent.agent.common.cancellation import (
        CancellationToken,
        ToolCancelled,
        bind_cancellation_token,
    )

    path = tmp_path / "authority"
    path.write_text("first")
    waiting = _observe_follower_wait(monkeypatch)
    started, proceed = threading.Event(), threading.Event()
    token = CancellationToken()

    def aborting_load():
        started.set()
        assert proceed.wait(10)
        token.raise_if_cancelled()

    def lead():
        with bind_cancellation_token(token):
            try:
                read_candidate_cards(path, ("owner", "actor"), aborting_load)
            except ToolCancelled:
                return "cancelled"
        raise AssertionError("leader cancellation was swallowed")

    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(lead)
        assert started.wait(5)
        follower = pool.submit(read_candidate_cards, path, ("owner", "actor"), lambda: ("valid", ()))
        try:
            assert waiting.wait(5)
            token.cancel()
        finally:
            proceed.set()
        assert first.result(timeout=10) == "cancelled"
        assert follower.result(timeout=10) == ("valid", ())


def test_candidate_flight_follower_can_exit_while_read_is_running(tmp_path, monkeypatch):
    from agent_py_agent.agent.business_spaces.learning_candidate_flights import read_candidate_cards
    from agent_py_agent.agent.common.cancellation import (
        CancellationToken,
        ToolCancelled,
        bind_cancellation_token,
    )

    path = tmp_path / "authority"
    path.write_text("first")
    waiting = _observe_follower_wait(monkeypatch)
    started, proceed = threading.Event(), threading.Event()
    token = CancellationToken()

    def slow_load():
        started.set()
        assert proceed.wait(10)
        return "completed", ()

    def follow():
        with bind_cancellation_token(token):
            try:
                read_candidate_cards(path, ("owner", "actor"), lambda: None)
            except ToolCancelled:
                return "cancelled"
        raise AssertionError("follower cancellation was swallowed")

    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(read_candidate_cards, path, ("owner", "actor"), slow_load)
        assert started.wait(5)
        follower = pool.submit(follow)
        try:
            assert waiting.wait(5)
            token.cancel()
            assert follower.result(timeout=2) == "cancelled"
            assert not first.done()
        finally:
            proceed.set()
        assert first.result(timeout=10) == ("completed", ())


def test_candidate_flight_rechecks_live_generation_and_never_hides_corruption(v13_native, monkeypatch):
    from pathlib import Path

    from agent_py_agent.agent.memory_store import candidate_ledger

    server, agent = v13_native
    candidate, _ = c9._seed_lesson(agent)
    path = Path(c9._user_paths(agent).owner_memory_candidates_jsonl)
    service = CandidateService(path)
    read = CandidateService.readonly_page
    started, proceed = threading.Event(), threading.Event()
    waiting = _observe_follower_wait(monkeypatch)

    def hold(self, **kwargs):
        page = read(self, **kwargs)
        started.set()
        assert proceed.wait(10)
        return page

    with monkeypatch.context() as patch:
        patch.setattr(CandidateService, "readonly_page", hold)
        with ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(_page, server, kind="memory")
            assert started.wait(5)
            second = pool.submit(_page, server, kind="memory")
            try:
                assert waiting.wait(5)
                service.transition(candidate.candidate_id, "rejected", reviewer="test")
            finally:
                proceed.set()
            outcomes = [call.result(timeout=10) for call in (first, second)]
    assert [status for status, _ in outcomes] == [503, 503]

    status, body = _page(server, kind="memory")
    assert status == 200 and body["data"]["items"][0]["status"] == "rejected"

    header = candidate_ledger.read_manifest(path)
    index = candidate_ledger.CandidateRows(path, header).index
    entry = index.get(header["root"], "row/" + candidate.candidate_id)
    row_file = candidate_ledger.candidate_records_directory(path) / entry["record"]["ref"]
    row_file.write_bytes(b"corrupt")
    status, body = _page(server, kind="memory")
    assert status == 503 and body["error"]["code"] == "HOST_NOT_READY", body


def test_candidate_flight_never_shares_between_owners_or_actors(tmp_path):
    from agent_py_agent.agent.business_spaces.learning_candidate_flights import read_candidate_cards

    path = tmp_path / "authority"
    path.write_text("first")
    started, proceed = threading.Event(), threading.Event()

    def load_first():
        started.set()
        assert proceed.wait(10)
        return "first", ()

    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(read_candidate_cards, path, ("owner", "actor"), load_first)
        try:
            assert started.wait(5)
            for other in (("owner", "other"), ("other", "actor")):
                call = pool.submit(read_candidate_cards, path, other, lambda: ("independent", ()))
                assert call.result(timeout=5) == ("independent", ())
        finally:
            proceed.set()
        assert first.result(timeout=10) == ("first", ())


def test_candidate_flight_fork_hook_discards_parent_lock_and_pending_rows(monkeypatch):
    from agent_py_agent.agent.business_spaces import learning_candidate_flights as flights

    parent = flights._Flights()
    parent.active["parent"] = flights._Flight()
    monkeypatch.setattr(flights, "_flights", parent)
    with parent.lock:
        flights._after_fork()
        child = flights._flights
        assert child is not parent and child.active == {}
        assert child.lock.acquire(blocking=False)
        child.lock.release()


def test_candidate_flight_reports_same_generation_store_failure_once(tmp_path, monkeypatch):
    from agent_py_agent.agent.memory_store.candidate_page_index import (
        CandidateIndexUnavailableError,
    )

    from agent_py_agent.agent.business_spaces.learning_candidate_flights import (
        CandidatePageReadFailure,
        read_candidate_cards,
    )

    path = tmp_path / "authority"
    path.write_text("first")
    waiting = _observe_follower_wait(monkeypatch)
    started, proceed = threading.Event(), threading.Event()
    reads = []

    def load():
        reads.append(True)
        started.set()
        assert proceed.wait(10)
        raise CandidateIndexUnavailableError.warming()

    def call(expected):
        try:
            read_candidate_cards(path, ("owner", "actor"), load)
        except expected as exc:
            assert exc.__cause__ is None
            return exc.error_code
        raise AssertionError("missing same-generation store failure")

    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(call, CandidateIndexUnavailableError)
        assert started.wait(5)
        follower = pool.submit(call, CandidatePageReadFailure)
        try:
            assert waiting.wait(5)
        finally:
            proceed.set()
        assert first.result(timeout=10) == follower.result(timeout=10) == "CANDIDATE_INDEX_WARMING"
    assert len(reads) == 1
    assert read_candidate_cards(path, ("owner", "actor"), lambda: ("later", ())) == ("later", ())
