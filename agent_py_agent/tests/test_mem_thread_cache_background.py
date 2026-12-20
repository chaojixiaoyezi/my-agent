"""后台批量扫描不污染 _THREAD_RECORD_CACHE，以及 make_record_sink 不强引用 SimpleAgent 形成环。"""
from __future__ import annotations

import gc
import json
import sqlite3
import weakref
from contextlib import closing
from pathlib import Path

from agent_py_agent.agent.contracts.model_call_ledger import (
    ModelCallFinishParams,
    ModelCallStartedParams,
)
from agent_py_agent.agent.conversation import ledger_gc, store_threads
from agent_py_agent.agent.conversation.models import ConversationThread
from agent_py_agent.agent.conversation.retired_business import SESSION_SPACE_KEY
from agent_py_agent.agent.conversation.session_tasks import SessionTask
from agent_py_agent.agent.conversation.store import ConversationStore
from agent_py_agent.agent.conversation.thread_read_index import ThreadReadIndex
from agent_py_agent.agent.core import SimpleAgent
from agent_py_agent.agent.runtime_db.schema import runtime_db_path
from agent_py_agent.agent.settings.config import AgentConfig
from agent_py_agent.agent.user_space import owner_maintenance

_SYNTHETIC_THREAD_COUNT = 2000
_NOW = 1_900_000_000.0


def _seed_synthetic_store(tmp_path: Path) -> tuple[Path, str, ConversationStore, str]:
    owner_root = tmp_path / "owner_home"
    owner_id = "local/main"
    store = ConversationStore(owner_root / "conversations")
    store.storage.session_tasks_dir.mkdir(parents=True, exist_ok=True)
    settled_at = _NOW - ledger_gc.THREAD_SETTLE_GRACE_SECONDS - 120.0

    fg = ConversationThread(
        thread_id="thread-foreground",
        canonical_user_id="synthetic-user",
        owner_id=owner_id,
        owner_home=str(owner_root),
        created_at=_NOW,
        updated_at=_NOW,
    )
    store.threads.write(fg)

    for index in range(_SYNTHETIC_THREAD_COUNT):
        tid = f"thread-{index:04d}"
        metadata = (
            {SESSION_SPACE_KEY: {"owner_id": owner_id, "actors": {}}}
            if index == 0
            else {}
        )
        thread = ConversationThread(
            thread_id=tid,
            canonical_user_id="synthetic-user",
            owner_id=owner_id,
            owner_home=str(owner_root),
            metadata=metadata,
            created_at=settled_at,
            updated_at=settled_at,
        )
        store.storage.thread_path(tid).write_text(
            json.dumps(thread.to_dict()), encoding="utf-8"
        )
        if index < 32:
            claim = {
                "schema_version": "background_run_claim.v1",
                "claim_id": f"claim-{index:04d}",
                "thread_id": tid,
                "claim_scope_id": tid,
                "reason": "chat_turn",
                "status": "finished",
                "started_at": settled_at - 10.0,
                "finished_at": settled_at,
            }
            store.storage.background_claim_path(tid).write_text(
                json.dumps(claim), encoding="utf-8"
            )

    legacy_task = SessionTask(
        "stask-legacy-0",
        "thread-0000",
        "thread-0001",
        "",
        status="done",
        dedupe_key="synthetic-key",
        task_run_id="synthetic-run",
        metadata={"business_context": {"space_id": "old", "task_id": "stask-legacy-0"}},
    )
    (store.storage.session_tasks_dir / "stask-legacy-0.json").write_text(
        json.dumps(legacy_task.to_dict()), encoding="utf-8"
    )
    return owner_root, owner_id, store, fg.thread_id


def test_archive_page_does_not_populate_thread_record_cache(tmp_path: Path) -> None:
    owner_root, owner_id, store, fg_id = _seed_synthetic_store(tmp_path)
    store_threads._clear_cached_threads()
    loaded, err = store.threads.load_report(fg_id)
    assert err is None and loaded is not None
    before_count = len(store_threads._THREAD_RECORD_CACHE)
    assert before_count == 1

    failures: dict = {}
    page_names = [f"thread-{index:04d}.json" for index in range(128)]
    owner_maintenance._archive_page(
        owner_root, owner_id, ("conversations",), "threads", page_names, failures
    )
    owner_maintenance._archive_page(
        owner_root,
        owner_id,
        ("conversations",),
        "session_tasks",
        ["stask-legacy-0.json"],
        failures,
    )
    assert failures == {}
    assert len(store_threads._THREAD_RECORD_CACHE) == before_count
    assert str(store.storage.thread_path(fg_id)) in store_threads._THREAD_RECORD_CACHE


def test_settled_claim_and_background_scans_do_not_populate_thread_record_cache(
    tmp_path: Path,
) -> None:
    owner_root, _owner_id, store, fg_id = _seed_synthetic_store(tmp_path)
    store_threads._clear_cached_threads()
    loaded, err = store.threads.load_report(fg_id)
    assert err is None and loaded is not None
    before_count = len(store_threads._THREAD_RECORD_CACHE)
    assert before_count == 1

    for index in range(32):
        claim_path = store.storage.background_claim_path(f"thread-{index:04d}")
        settled = ledger_gc.settled_claim(store, claim_path, _NOW)
        assert settled is not None and settled[1].thread_id == f"thread-{index:04d}"
    assert len(store_threads._THREAD_RECORD_CACHE) == before_count

    gc_claims = store.gc_stale_ledger_records(
        now=_NOW, cursor={"phase": "claims"}, max_items=16, owner_root=owner_root
    )
    assert gc_claims["errors"] == []
    assert len(store_threads._THREAD_RECORD_CACHE) == before_count

    gc_threads = store.gc_stale_ledger_records(
        now=_NOW, cursor={"phase": "threads"}, max_items=64, owner_root=owner_root
    )
    assert gc_threads["errors"] == []
    assert len(store_threads._THREAD_RECORD_CACHE) == before_count

    ThreadReadIndex(store.threads).maintain()
    assert len(store_threads._THREAD_RECORD_CACHE) == before_count
    assert str(store.storage.thread_path(fg_id)) in store_threads._THREAD_RECORD_CACHE


def test_simple_agent_released_without_gc_collect(tmp_path: Path) -> None:
    enabled = gc.isenabled()
    gc.disable()
    try:
        config = AgentConfig(
            my_agent_home=str(tmp_path / "home"),
            model_backend="echo",
            llm_call_records_enabled=True,
        )
        agent = SimpleAgent(config, tmp_path / "workspace")
        agent_ref = weakref.ref(agent)
        owner_home = Path(agent.home_paths.owner_home_dir)
        ledger = agent._model_call_ledger
        ledger.started(ModelCallStartedParams("call-live", "echo", "echo-model", 10))
        ledger.finished(ModelCallFinishParams("call-live", output_tokens=5))
        _, retention = ledger.started_retained(
            ModelCallStartedParams("call-after-dispose", "echo", "echo-model", 10)
        )
        agent.tools.close_mcp_clients()
        agent.dispose_ephemeral_runtime_references()
        del agent
        assert agent_ref() is None
        ledger.finished(ModelCallFinishParams("call-after-dispose", output_tokens=3))
        retention.release()
    finally:
        if enabled:
            gc.enable()

    db_uri = runtime_db_path(owner_home).as_uri() + "?mode=ro"
    with closing(sqlite3.connect(db_uri, uri=True)) as conn:
        rows = conn.execute("SELECT call_id FROM llm_call_records").fetchall()
    assert rows == [("call-live",)]
