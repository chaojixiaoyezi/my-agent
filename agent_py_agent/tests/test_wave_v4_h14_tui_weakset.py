from __future__ import annotations

import gc
import weakref

from agent_py_agent.cli.chat_parts import tui_view
from agent_py_agent.cli.chat_parts.tui_block_renderer import TuiRenderContext
from agent_py_agent.cli.chat_parts.tui_events import TuiEventSequencer
from agent_py_agent.cli.chat_parts.tui_view import TuiFrameProvider
from agent_py_agent.cli.chat_parts.tui_view_model import TuiStateStore


def _provider(store: TuiStateStore) -> TuiFrameProvider:
    return TuiFrameProvider(store, lambda width: TuiRenderContext(width=width))


def test_repeated_store_selection_subscribes_once() -> None:
    root = TuiStateStore()
    child = TuiStateStore()
    provider = _provider(root)

    provider.set_state_store(root)
    provider.set_state_store(root)
    assert len(root._subscribers) == 1

    provider.set_state_store(child)
    provider.set_state_store(child)
    assert len(child._subscribers) == 1


def test_subscribed_store_weak_reference_is_removed_after_collection() -> None:
    root = TuiStateStore()
    child = TuiStateStore()
    current = TuiStateStore()
    provider = _provider(root)

    provider.set_state_store(child)
    child_ref = weakref.ref(child)
    assert child in provider._subscribed_stores

    provider.set_state_store(current)
    del child
    gc.collect()

    assert child_ref() is None
    assert len(provider._subscribed_stores) == 2


def test_new_store_subscribes_and_redraws_when_numeric_id_is_reused(monkeypatch) -> None:
    monkeypatch.setattr(tui_view, "id", lambda _store: 42, raising=False)
    root = TuiStateStore()
    provider = _provider(root)
    redraws = []
    provider.set_invalidate_callback(lambda: redraws.append(True))
    child = TuiStateStore()

    provider.set_state_store(child)
    after_switch = len(redraws)
    child.publish(
        TuiEventSequencer("weakset-child", clock=lambda: 1.0).emit(
            "system_message", "completed", "child-update", {"text": "updated"},
        )
    )

    assert len(redraws) == after_switch + 1
    assert len(child._subscribers) == 1
