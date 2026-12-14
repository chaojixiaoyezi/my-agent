from __future__ import annotations

# LLM: plain 读不到结果时不得让用户运行命令；改为进程内记下原请求编号，下一条消息前经网关同一规范读口补显一次。
#   全部为合成文件，不连真实网关、网络或模型。
# 模块用途: 锁定提示无命令/无编号、下一轮只补显一次、不重投、单槽位覆盖与 3 回合上限。
import json
import threading
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.gateway_parts.paths import gateway_chunk_path, gateway_paths_from_root
from agent_py_agent.cli.chat_parts import plain_handlers, plain_worker
from agent_py_agent.cli.chat_parts.plain_handlers import PlainJobContext, _plain_gateway_handle

ANSWER = "合成补显终答-91c2"
RID1 = "gwreq-msg-" + "a" * 32
RID2 = "gwreq-msg-" + "b" * 32


def _publish(paths, request_id: str, text: str = ANSWER) -> None:
    paths.terminal.mkdir(parents=True, exist_ok=True)
    (paths.terminal / f"{request_id}.json").write_text(json.dumps({
        "schema_version": "gateway_terminal_request.v1",
        "id": request_id,
        "terminal_response": {"id": request_id, "ok": True, "status": "done", "response": text},
    }, ensure_ascii=False), encoding="utf-8")


def _cfg(tmp_path):
    return SimpleNamespace(
        agent=SimpleNamespace(config=SimpleNamespace(agent_name="合成助手", gateway_request_timeout=5)),
        args=SimpleNamespace(no_save=True, gateway_timeout=1.0),
        paths=gateway_paths_from_root(tmp_path / "gateway"),
        use_gateway=True, assistant_outputs=[], build_history_context=lambda: "",
        current_session_id="sess", local_run_ref=[None], state_lock=threading.Lock(),
        running_request_id_ref=[""], unread_ref=[None],
    )


def _job(text: str):
    return SimpleNamespace(user=text, request_id="chat-" + text, client_message_id="m-" + text,
                           inject=[], prompt_files=[], show_prompt=False, original_prompt=text)


@pytest.fixture
def handled(monkeypatch):
    calls: list[str] = []
    monkeypatch.setattr(plain_worker, "_plain_gateway_handle", lambda ctx: calls.append(ctx.job.user) or ("", False))
    return calls


def _miss(cfg, request_id: str, monkeypatch) -> None:
    ctx = PlainJobContext(job=_job("x"), agent=cfg.agent, args=cfg.args, paths=cfg.paths, assistant_outputs=[],
                          build_history_context=lambda: "", unread_ref=cfg.unread_ref)
    monkeypatch.setattr(plain_handlers, "check_gateway_alive", lambda _p: True)
    monkeypatch.delenv("MY_AGENT_TUI_NETWORK", raising=False)
    monkeypatch.delenv("MY_AGENT_GATEWAY_URL", raising=False)
    monkeypatch.setattr(plain_handlers, "submit_chat_request",
                        lambda paths, **_k: (request_id, gateway_chunk_path(paths, request_id), None))
    with pytest.raises(TimeoutError):
        _plain_gateway_handle(ctx, observer=lambda _r: {})


def test_notice_has_no_command_or_id_and_is_remembered(tmp_path, monkeypatch, capsys):
    cfg = _cfg(tmp_path)
    _miss(cfg, RID1, monkeypatch)
    out = capsys.readouterr().out
    assert "my-agent" not in out and "gateway result" not in out and RID1 not in out
    assert "不用重发" in out and "自动补上" in out
    assert cfg.unread_ref[0][0] == RID1


def test_next_turn_shows_earlier_answer_once_without_resubmit(tmp_path, monkeypatch, capsys, handled):
    cfg = _cfg(tmp_path)
    _miss(cfg, RID1, monkeypatch)
    _publish(cfg.paths, RID1)
    capsys.readouterr()
    plain_worker._plain_process_job(cfg, _job("第二条"))
    out = capsys.readouterr().out
    assert out.count(ANSWER) == 1, out
    assert out.index("补上之前") < out.index(ANSWER) < out.index("正在处理: 第二条")
    assert handled == ["第二条"], "只处理新消息，不重投旧消息"
    assert cfg.unread_ref[0] is None
    plain_worker._plain_process_job(cfg, _job("第三条"))
    assert ANSWER not in capsys.readouterr().out


def test_newest_unread_replaces_older(tmp_path, monkeypatch, capsys, handled):
    cfg = _cfg(tmp_path)
    _miss(cfg, RID1, monkeypatch)
    _miss(cfg, RID2, monkeypatch)
    _publish(cfg.paths, RID1, "旧答案-不应出现")
    _publish(cfg.paths, RID2)
    capsys.readouterr()
    plain_worker._plain_process_job(cfg, _job("下一条"))
    out = capsys.readouterr().out
    assert out.count(ANSWER) == 1 and "旧答案" not in out


class _Clock:
    def __init__(self):
        self.now = 1000.0

    def monotonic(self):
        return self.now

    def time(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


def test_dropped_after_time_bound_and_never_shown_late(tmp_path, monkeypatch, capsys, handled):
    cfg = _cfg(tmp_path)
    clock = _Clock()
    monkeypatch.setattr(plain_handlers, "time", clock)
    _miss(cfg, RID1, monkeypatch)
    plain_worker._plain_process_job(cfg, _job("t0"))
    assert cfg.unread_ref[0] is not None
    clock.now += plain_handlers._UNREAD_RECHECK_SECONDS + 1
    plain_worker._plain_process_job(cfg, _job("t1"))
    assert cfg.unread_ref[0] is None
    _publish(cfg.paths, RID1)
    capsys.readouterr()
    plain_worker._plain_process_job(cfg, _job("t2"))
    assert ANSWER not in capsys.readouterr().out


def test_idle_worker_shows_answer_without_next_message(tmp_path, monkeypatch, capsys):
    cfg = _cfg(tmp_path)
    _miss(cfg, RID1, monkeypatch)
    capsys.readouterr()
    sentinel = object()

    class Jobs:
        calls: list = []

        def get(self, timeout=None):
            import queue

            self.calls.append(timeout)
            if len(self.calls) == 1:
                raise queue.Empty  # 5 秒内没有新消息：空闲重读，此时终态尚未发表
            if len(self.calls) == 2:
                _publish(cfg.paths, RID1)
                raise queue.Empty
            assert timeout is None, "槽位清空后恢复无限阻塞"
            return sentinel

    cfg.jobs = Jobs()
    assert plain_worker._next_plain_job(cfg) is sentinel
    out = capsys.readouterr().out
    assert out.count(ANSWER) == 1 and "补上之前" in out
    assert cfg.jobs.calls == [5, 5, None]
    assert cfg.unread_ref[0] is None


def test_timeout_path_prints_no_second_line_asking_user_to_query(tmp_path, monkeypatch, capsys):
    cfg = _cfg(tmp_path)
    cfg.jobs = SimpleNamespace(task_done=lambda: None)
    cfg.conversation_history, cfg.history_lock = [], threading.Lock()
    cfg.is_running_ref, cfg.running_prompt_ref, cfg.running_started_at_ref = [True], [""], [0.0]

    def handle(ctx):
        _miss_ctx_hint(ctx)
        err = TimeoutError("x")
        err.user_notified = True
        raise err

    def _miss_ctx_hint(ctx):
        plain_handlers._print_unread_result_hint(RID1, ctx.unread_ref)

    monkeypatch.setattr(plain_worker, "_plain_gateway_handle", handle)
    job = _job("q")
    job.completion_clock = SimpleNamespace(finish=lambda status: status)
    try:
        agent_text, started = plain_worker._plain_process_job(cfg, job)
    except TimeoutError as exc:
        assert getattr(exc, "user_notified", False)
    out = capsys.readouterr().out
    assert "查询" not in out and "my-agent" not in out and RID1 not in out
    assert "不用重发" in out


def test_unnotified_timeout_says_plain_words_without_command(tmp_path, monkeypatch, capsys):
    import queue as _q

    cfg = _cfg(tmp_path)
    jobs = _q.Queue()
    job = _job("q")
    job.completion_clock = SimpleNamespace(finish=lambda status: status)
    jobs.put(job)
    cfg.jobs = jobs
    cfg.conversation_history, cfg.history_lock = [], threading.Lock()
    cfg.is_running_ref, cfg.running_prompt_ref, cfg.running_started_at_ref = [True], [""], [0.0]
    cfg.pending_jobs_ref = [1]
    monkeypatch.setattr(plain_worker, "_plain_gateway_handle", lambda ctx: (_ for _ in ()).throw(TimeoutError("x")))
    monkeypatch.setattr(plain_worker, "_next_plain_job", lambda c: c.jobs.get_nowait())
    done = threading.Event()
    cfg.jobs.task_done = done.set
    t = threading.Thread(target=plain_worker._plain_worker, args=(cfg,), daemon=True)
    t.start()
    assert done.wait(5)
    out = capsys.readouterr().out
    assert "可以再发一次" in out and "查询" not in out and "my-agent" not in out


def test_network_mode_does_not_promise_auto_fill(tmp_path, monkeypatch, capsys):
    cfg = _cfg(tmp_path)
    monkeypatch.setenv("MY_AGENT_TUI_NETWORK", "1")
    ctx = PlainJobContext(job=_job("x"), agent=cfg.agent, args=cfg.args, paths=cfg.paths, assistant_outputs=[],
                          build_history_context=lambda: "", unread_ref=cfg.unread_ref)
    monkeypatch.setattr(plain_handlers, "network_gateway_observer", lambda _a: SimpleNamespace())
    monkeypatch.setattr(plain_handlers, "submit_chat_request",
                        lambda paths, **_k: (RID1, gateway_chunk_path(paths, RID1), None))
    with pytest.raises(TimeoutError) as info:
        _plain_gateway_handle(ctx, observer=lambda _r: {})
    out = capsys.readouterr().out
    assert "我会自动补上" not in out and "不用重发" not in out and "my-agent" not in out and RID1 not in out
    assert "没法自动补上" in out
    assert cfg.unread_ref[0] is None
    assert info.value.user_notified is True
