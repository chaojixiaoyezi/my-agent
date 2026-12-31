"""用正式读写接口准备会话回归所需的摘要和分段路径。"""
import time
from dataclasses import replace


def single_active_run_reader(run):
    def read(run_id, *, include_clock):
        assert run_id == run["run_id"] and include_clock is False
        return run
    return read


def set_thread_summary(threads, thread_id, summary, *, now=None):
    current = time.time() if now is None else now
    return threads.update_atomic(thread_id, lambda latest: replace(
        latest, summary=summary, updated_at=max(latest.updated_at, current),
    ))


def summary_with_conversation_landmarks(summary, previous_summary, rows, *, options, redact=None):
    from agent_py_agent.agent.conversation.compact_landmarks import (
        landmark_source,
        render_landmarked_summary,
        semantic_summary_text,
    )

    source = landmark_source(previous_summary, rows, redact=redact)
    return render_landmarked_summary(semantic_summary_text(summary), source, options)


def segment_paths(directory):
    from agent_py_agent.agent.conversation.thread_ledger_segments import read_manifest

    return [directory / entry["file"] for entry in read_manifest(directory)["segments"]]
