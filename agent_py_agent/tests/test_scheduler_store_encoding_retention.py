from __future__ import annotations

from copy import deepcopy

from agent_py_agent.agent.scheduler import repository as sched


def _make_fixture(path):
    repo=sched.SchedulerRepository(path,owner_provider="local",owner_kind="main",owner_id="local/main")
    time=1_800_000_000.0
    job, _=repo.create_job(sched.SchedulerJobCreateRequest(
        name="合成单", prompt='Recorded line: "oak",\nretain all sizes.',
        thread_id="thread-bench", schedule={"kind":"every","every_seconds":300,
                                           "anchor_at":time,"timezone":"UTC"}, now=time,
    ))
    queued=repo.reserve_manual_run(job["job_id"],now=time+1)
    return repo,job,queued


def test_committed_encoding_retains_fragments_not_a_joined_copy_of_each_table(tmp_path):
    repo,job,_=_make_fixture(tmp_path)
    with repo.store_consumer_scope():
        paused=repo.pause_job(job["job_id"],expected_version=job["version"])
        assert paused["status"]=="paused"
        resumed=repo.resume_job(job["job_id"],expected_version=paused["version"])
        queued=repo.reserve_manual_run(resumed["job_id"],now=1_800_000_100.0)
        committed=repo._committed_generation
        for encoded in (committed.encoding_state.jobs,committed.encoding_state.runs):
            assert encoded.keys and encoded.entries
            assert not any(isinstance(value,str) and value.startswith("{") for value in vars(encoded).values()), (
                "a complete table JSON body is retained besides each row's encoding and canonical bytes"
            )
    fresh=sched.SchedulerRepository(repo.root,owner_provider="local",owner_kind="main",owner_id="local/main")
    assert fresh.get_job(job["job_id"])["status"]=="active"
    assert fresh.get_active_run(queued["run_id"])["status"]=="queued"


def test_full_and_incremental_text_match_existing_disk_contract(tmp_path):
    repo,job,run=_make_fixture(tmp_path)
    initial=repo._store_snapshot(include_clock=False)
    initial["future_metadata"]={"order":[{"x":True},{"x":1},{"x":1.0},{"x":-0.0}]}
    text,state=sched._LedgerEncodingState.encode_full(initial)
    assert sched._store_text_bytes(text)==sched._store_text_bytes(sched._store_text(initial))
    changed=deepcopy(initial)
    idj,idr=job["job_id"],run["run_id"]
    changed["jobs"][idj]["name"]="大小，甲 / observation"
    changed["runs"][idr]["wake_signal_id"]="wake-mark"
    added='run_\\"and\ntext'
    changed["runs"][added]={**changed["runs"][idr],"run_id":added}
    text,state=state.encode_incremental(changed,changed_jobs={idj},changed_runs={idr,added})
    assert sched._store_text_bytes(text)==sched._store_text_bytes(sched._store_text(changed))
    changed["runs"]={}
    changed["future_metadata"]["order"].append({"x":False})
    text,_=state.encode_incremental(changed,changed_jobs=set(),changed_runs={idr,added})
    assert sched._store_text_bytes(text)==sched._store_text_bytes(sched._store_text(changed))
