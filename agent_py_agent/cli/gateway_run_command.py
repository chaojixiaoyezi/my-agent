"""先用原生命周期锁登记本代，再加载服务端。启动 PID 不代表就绪或旧代已排空。"""
from __future__ import annotations

import json
import logging
import os
import sqlite3
import sys
import threading
import time
from contextlib import ExitStack
from functools import partial
from pathlib import Path

from ..agent.common.nofollow_fs import write_bytes_atomic_beneath
from ..agent.common.startup_checkpoint import startup_checks
from ..agent.gateway_parts import daemon_control as dc
from ..agent.gateway_parts import daemon_metadata as metadata
from ..agent.gateway_parts import io, restart_service
from ..agent.gateway_parts.gateway_state_bounds import fit_or_refuse
from ..agent.gateway_parts.io import update_json_file_atomic
from ..agent.gateway_parts.loop_threads import start_gateway_loop_thread
from ..agent.gateway_parts.process_control import is_pid_alive
from ..agent.gateway_parts.restart_service import measure_restart_startup, restart_completed_path
from ..agent.gateway_parts.restart_service import restart_startup_timing as restart_startup_timing
from ..agent.gateway_parts.standalone_lifecycle import StandaloneLifecycleUnavailable
from ..agent.gateway_parts.status_rendering import read_startup_snapshot
from .gateway_host_guard import mark_hosting_gateway_process as mark_hosting_gateway_process
from .gateway_start_command import _clear_gateway_stop_request, _startup_stop_request
from .models import GATEWAY_HEARTBEAT_INTERVAL_SECONDS


class _StartupStopped(BaseException):
    """像 KeyboardInterrupt 一样越过可降级的启动错误，只在启动作用域统一收尾。"""


class _StartingHeartbeat:
    """主线程可能还卡在导入或 SQLite 内。只在启动期间按原心跳节奏采样。"""

    def __init__(self, boot):
        self.boot = boot
        self.progress = ("加载网关", "")
        self.poll_start = self.poll_cpu = 0.
        self.done = threading.Event()

    def snapshot(self, *, reporting=False):
        if os.name == "nt":
            cpu, blocks = time.process_time(), None
        else:
            import resource

            usage = resource.getrusage(resource.RUSAGE_SELF)
            cpu, blocks = usage.ru_utime + usage.ru_stime, usage.ru_inblock
            if reporting and hasattr(resource, "RUSAGE_THREAD"):
                blocks -= resource.getrusage(resource.RUSAGE_THREAD).ru_inblock
        # 报信线程和等待工作线程时的主线程轮询都不能给卡住的启动续期。
        if reporting:
            cpu -= time.thread_time() + self.poll_cpu
        step, note = self.progress
        return {"status": "starting", "pid": self.boot.process_identity["pid"],
                "started_at": self.boot.process_started_at, "process_identity": self.boot.process_identity,
                "starting_step": step, "starting_note": note, "cpu_seconds": round(cpu, 2),
                "read_blocks": blocks, "updated_at": time.time()}

    def write(self, *, reporting=False):
        try:
            io.write_json_file_atomic(self.boot.paths.heartbeat, self.snapshot(reporting=reporting))
        except (OSError, ValueError, TypeError) as exc:  # keep: 沿原心跳节奏继续报告，不阻断启动
            logging.getLogger(__name__).warning("GATEWAY_START_HEARTBEAT_WRITE path=%s reason=%s", self.boot.paths.heartbeat, exc)

    def start(self):
        self.write()
        thread = start_gateway_loop_thread("gateway-starting", self.run)
        self.boot.preparation.callback(thread.join)
        self.boot.preparation.callback(self.done.set)

    def run(self):
        while not self.done.wait(GATEWAY_HEARTBEAT_INTERVAL_SECONDS):
            self.write(reporting=True)


class GatewayStartup:
    """启动登记只在原生命周期锁内有效。真正启动线程后由宿主负责退出。"""

    def __init__(self, paths, lifecycle, identity, before):
        self.paths = paths
        self.lifecycle = lifecycle
        self.process_identity = identity
        self.process_started_at = time.time()
        self.registration = dc.starting_pid_record(identity, self.process_started_at)
        self.original = before
        self.before = json.loads(before) if before is not None else {}
        self.owns_state = False
        self.next_check = 0.0
        self.agent = None
        self.request = None
        self.serving = False
        self.preparation = ExitStack()
        self.heartbeat = _StartingHeartbeat(self)
        self.restart_marker = None

    def require_owned(self):
        self.lifecycle.require_held()
        if dc.read_pid_record_report(self.paths.pid) != dc.PidRecordReadReport(self.registration):
            raise StandaloneLifecycleUnavailable("已保留新的启动记录，本次启动已停止。可稍后重试或取消。")

    def pending_stop(self):
        return _startup_stop_request(self.paths, self.process_identity)

    def check(self, *, paced=False, step="", note="", waiting=False):
        if self.serving or (paced and time.monotonic() < self.next_check):
            return
        if waiting:
            cpu = time.thread_time()
            self.heartbeat.poll_start = self.heartbeat.poll_start or cpu
            self.heartbeat.poll_cpu = cpu - self.heartbeat.poll_start
        if step or note:
            self.heartbeat.progress = (step or self.heartbeat.progress[0], note)
        self.next_check = time.monotonic() + 0.05
        self.request = self.pending_stop()
        if self.request:
            raise _StartupStopped

    def publish(self, state):
        # 不覆盖已经由其他代次变更的状态；旧停机证明只有原退役入口能消费。
        def update(current):
            self.require_owned()
            same = json.dumps(current, sort_keys=True) == json.dumps(self.before, sort_keys=True)
            if not same or (not current and os.path.lexists(self.paths.state)):
                raise StandaloneLifecycleUnavailable("启动期间服务状态已变化，已保留新状态。可稍后重试或取消。")
            return fit_or_refuse(state)

        self.before = update_json_file_atomic(self.paths.state, update)
        self.owns_state = True

    def stopped(self):
        # 此处还没有监听器或工作循环，不虚构排空、旧代退役或重启交接证明。
        reason = str(self.request.get("reason") or "stop requested")
        self.require_owned()
        receipt = {
            "status": "stopped", "pid": os.getpid(), "process_identity": self.process_identity,
            "started_at": self.process_started_at, "stopped_at": time.time(), "termination_kind": "planned_stop",
            "termination_reason": reason, "summary": "stop requested", "exit_code": 0,
        }
        # 原更新标记与旧 state 精确配对。首写之前已有前任状态时，不取消其后续恢复资格。
        if self.owns_state or not self.before:
            self.publish(receipt)
        _clear_gateway_stop_request(self.paths, self.process_identity, self.request)
        # 自由输入的 reason 不复制到日志。状态未接手时也保留本代独立回执。
        receipt.pop("termination_reason")
        print(f"[gateway-run] status=stopped pid={os.getpid()} phase=startup receipt={json.dumps(receipt)}", flush=True)
        return 0

    def ready(self):
        self.require_owned()
        dc.finish_gateway_start(self.paths.pid, self.registration, ready=True)
        self.registration = self.before = self.agent = None

    def release(self):
        if self.registration is not None:
            try:
                if not self.serving:
                    close = getattr(getattr(self.agent, "tools", None), "close_mcp_clients", None)
                    if close is not None:
                        close()
                    if self.owns_state and self.before["status"] == "starting":
                        with io.locked_file_transition(self.paths.state):
                            self.require_owned()
                            if read_startup_snapshot(self.paths.state, context="gateway.start.release").payload == self.before:
                                if self.original is None:
                                    self.paths.state.unlink()
                                else:
                                    write_bytes_atomic_beneath(self.paths.root, (self.paths.state.name,), self.original)
            finally:
                dc.finish_gateway_start(self.paths.pid, self.registration)


# LLM: select.select 已清零（S0-2）之后才能抬高 NOFILE；setrlimit 失败只记原因并逐级回退，绝不阻断启动。
# 函数用途: 启动时测一次宿主容量（CPU/内存/NOFILE）并提升 NOFILE 软限，结果写日志，/status 读同一份画像。
def _initialize_capacity_profile() -> None:
    from ..agent.common.capacity_profile import initialize_capacity_profile

    profile = initialize_capacity_profile()
    nofile = profile["inputs"]["nofile"]
    facts = (profile["inputs"]["cpu"]["value"], profile["inputs"]["memory"]["bytes"],
             nofile.get("before"), nofile.get("effective"), nofile.get("usable"), nofile.get("reason"))
    logging.getLogger(__name__).info(
        "gateway capacity profile cpus=%s memory_bytes=%s nofile=%s->%s usable=%s reason=%s", *facts,
        extra={"capacity_profile": profile},
    )
    # 默认日志级别会滤掉 INFO；与 [gateway-run] 一样直接写一行状态，保证启动日志里总能看到。
    print("[gateway-capacity-profile] cpus=%s memory_bytes=%s nofile=%s->%s usable=%s reason=%s" % facts, flush=True)


# LLM: 当前已导入安装根为唯一包根；仅移除包含同名包的外来路径，保留一般依赖，不清sys.modules或加载新代码。
# 函数用途: 清理Gateway延迟导入前可能被cwd或PYTHONPATH混入的另一份源码。
def _isolate_gateway_package_path() -> None:
    installed = Path(__file__).resolve().parents[2]
    retained = []
    for entry in sys.path:
        try:
            root = Path(entry or os.curdir).resolve()
            if root != installed and (root / "agent_py_agent").is_dir():
                continue
        except (OSError, ValueError, TypeError):
            pass
        retained.append(entry)
    sys.path[:] = retained


def _cancel_wait_if_seed_stopped(paths, *, identity):
    """尚未取生命周期锁，只能撤销已核验的本代父进程占位，不能代前任写 state。"""
    request = _startup_stop_request(paths, identity)
    if not request:
        return
    seed = dc.read_pid_record_report(paths.pid).payload
    if not seed or not _same_seed(seed, identity):
        return
    dc.finish_gateway_start(paths.pid, seed)
    _clear_gateway_stop_request(paths, identity, request)
    raise _StartupStopped


def wait_for_predecessor_exit(pid, *, checkpoint=None):
    if pid <= 0:
        return True
    from .gateway_restart_handover import wait_for_predecessor_exit as wait

    return wait(pid, checkpoint=checkpoint)


def run_gateway(args, cli, *, load_host=None) -> int:
    from ..agent.common.runtime_manifest import refuse_free_threaded_tracemalloc

    refuse_free_threaded_tracemalloc()
    with cli.restart_startup_timing():
        return _cmd_gateway_run_timed(args, cli, load_host=load_host)


def _cmd_gateway_run_timed(args, cli, *, load_host=None) -> int:
    with measure_restart_startup("import"):
        cli._isolate_gateway_package_path()
        from ..agent.observability.log_volume_rotation import install_daemon_log_rotation
        from .common import cold_gateway_paths, frozen_gateway_arguments
        from .gateway_log_stamp import install_gateway_log_timestamps

    cli._initialize_capacity_profile()
    args = frozen_gateway_arguments(args)
    cli.mark_hosting_gateway_process()
    install_daemon_log_rotation(os.environ.get("MY_AGENT_DAEMON_LOG_PATH"))
    install_gateway_log_timestamps(os.environ.get("MY_AGENT_DAEMON_LOG_PATH"))
    after = int(getattr(args, "after_pid", 0) or 0)
    paths = cold_gateway_paths(args)
    wait_options = {}
    if after > 0:
        wait_options["checkpoint"] = partial(_cancel_wait_if_seed_stopped, paths, identity=dc.build_process_identity())
    with measure_restart_startup("epoch_transfer"):
        try:
            exited = cli.wait_for_predecessor_exit(after, **wait_options)
        except _StartupStopped:
            print(f"[gateway-run] status=stopped pid={os.getpid()} phase=predecessor", flush=True)
            return 0
        if not exited:
            print(json.dumps({"ok": False, "error_code": "GATEWAY_PREDECESSOR_TIMEOUT"}), file=sys.stderr)
            return 2
    from ..agent.gateway_parts.standalone_lifecycle import standalone_lifecycle_guard
    from ..agent.gateway_parts.standalone_sources import require_standalone_sources

    try:
        with ExitStack() as stack:
            with measure_restart_startup("epoch_transfer"), dc.gateway_start_slot(paths.pid) as inspect_slot:
                lifecycle = stack.enter_context(standalone_lifecycle_guard(paths.root))
                before = require_standalone_sources(paths, lifecycle)
                prior, publish = inspect_slot(lifecycle)
                identity = dc.build_process_identity()
                if os.name != "nt" and metadata.complete_process_identity(identity) is None:
                    raise StandaloneLifecycleUnavailable("无法确认本次服务的进程身份，未启动，原记录不变。可稍后重试或取消。")
                if prior and not _same_seed(prior, identity):
                    raise StandaloneLifecycleUnavailable("原服务仍在运行，未重复启动。可继续使用原服务或稍后重试。")
                boot = GatewayStartup(paths, lifecycle, identity, before)
                lifecycle.require_held()
                publish(boot.registration)
            args._gateway_startup = boot
            stack.callback(boot.release)
            try:
                with boot.preparation:
                    boot.preparation.enter_context(startup_checks(boot.check))
                    boot.check()
                    boot.heartbeat.start()
                    frozen = args._gateway_frozen_config
                    stack.enter_context(io.gateway_startup_retirement_scope(
                        paths, lifecycle, recheck_inventory=lambda home: host.recheck_stop_inventory(paths, frozen, home),
                    ))
                    clean_stop = boot.before.get("status") == "stopped"
                    # 更新交接须用旧 state 与完成标记配对，消费前只用本代 PID 和心跳报告。
                    if os.path.lexists(restart_completed_path(paths)):
                        boot.restart_marker = restart_service.consume_restart_marker(
                            paths, old_pid_alive=is_pid_alive, now=boot.process_started_at, consume=False)
                    else:
                        boot.publish(boot.heartbeat.snapshot())
                    with measure_restart_startup("import"):
                        host = load_host() if load_host is not None else cli
                    boot.check()
                    host._apply_sqlite_capacity_limits(frozen)
                    host._apply_capacity_auto(frozen)
                    host._install_health_meters()
                    from ..agent.common.capacity_profile import gateway_hosted_scope
                    from ..agent.io.sqlite_pool import defer_wal_checkpoints
                    from ..agent.user_space.gateway_db_rescue import open_gateway_records
                    stack.enter_context(gateway_hosted_scope())
                    boot.preparation.enter_context(defer_wal_checkpoints())
                    boot.check(step="打开网关数据库")
                    open_gateway_records(paths.root, clean_stop=clean_stop)
                    boot.check(step="核对运行库恢复标记")
                    with measure_restart_startup("db_open"):
                        host._heal_runtime_db_before_agent(args)
                    boot.check(step="初始化助手")
                    with host.gateway_memory_tracing(frozen) as memory_tracing:
                        args._gateway_memory_trace = memory_tracing
                        from ..agent.concurrency.work_item_pool import gateway_work_item_retirement
                        from ..agent.llm_scale.gateway_transport_admission import (
                            gateway_transport_binding,
                        )

                        with (
                            gateway_transport_binding(paths.root, getattr(frozen, "gateway_llm_inflight_limit", 0)),
                            gateway_work_item_retirement(frozen),
                        ):
                            return host._run_standalone_gateway(args, lifecycle)
            except _StartupStopped:
                return boot.stopped()
            except sqlite3.DatabaseError as exc:
                from ..agent.user_space.gateway_db_rescue import check_at_next_start

                check_at_next_start(paths.root, exc)
                raise
    except (StandaloneLifecycleUnavailable, dc.GatewayStartUnverified) as exc:
        print(json.dumps({"ok": False, "error_code": exc.error_code, "reason": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 2


def _same_seed(prior, identity):
    if prior.get("kind") != "my-agent-gateway" or "spawned_at" not in prior or "started_at" in prior:
        return False
    if metadata.complete_process_identity(prior) == identity:
        return True
    # Windows 没有出生字段，只允许本机本 PID 自己补完父进程占位，不由此签发停止权。
    return (os.name == "nt" and prior.get("pid") == os.getpid() and prior.get("host_id") == identity["host_id"]
            and prior.get("start_time") is None and identity["start_time"] is None)
