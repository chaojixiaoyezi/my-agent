#!/usr/bin/env python3
# LLM: S6-3 可选 opt-in mimalloc A/B 对比基准脚本（仅开发/压测使用，生产模块绝不导入，绝不改生产默认环境）。
#   子进程统一使用显式白名单环境变量与独立临时 HOME，彻底剥离宿主 MIMALLOC_* 与 ~/.my-agent，
#   明确拒绝 MIMALLOC_PURGE_DELAY=-1 作为候选参数；多线程波次通过 Context().run() 启动以兼容 3.14t。
# 模块用途: 在隔离子进程中对比多组 MIMALLOC_* 候选配置的多波次内存回落、CPU 与缺页指标并输出 JSON/Markdown 报告。
from __future__ import annotations

import argparse
import gc
import json
import os
import shutil
import subprocess
import sys
import sysconfig
import tempfile
import threading
import time
from collections.abc import Mapping, Sequence
from contextvars import Context
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from agent_py_agent.agent.observability.memory_longevity import (  # noqa: E402
    collect_platform_memory_snapshot,
    evaluate_memory_longevity,
)

# 候选配置表（绝不修改生产默认值；严禁内置 MIMALLOC_PURGE_DELAY=-1）。
DEFAULT_PROFILES: dict[str, dict[str, str]] = {
    "baseline": {},
    "purge_delay_0": {"MIMALLOC_PURGE_DELAY": "0"},
    "purge_delay_10": {"MIMALLOC_PURGE_DELAY": "10"},
    "purge_delay_100": {"MIMALLOC_PURGE_DELAY": "100"},
    "abandoned_purge": {"MIMALLOC_ABANDONED_PAGE_PURGE": "1"},
}

# 允许透传给隔离子进程的最小宿主环境变量白名单（绝不透传 HOME / MY_AGENT_HOME / MIMALLOC_*）。
_SAFE_INHERITED_ENV_KEYS = (
    "PATH",
    "LANG",
    "LC_ALL",
    "LC_CTYPE",
    "LD_LIBRARY_PATH",
    "DYLD_LIBRARY_PATH",
    "PYTHON_GIL",
    "PYTHONUTF8",
    "SYSTEMROOT",
)

# 默认运行参数常数。
DEFAULT_WAVES_COUNT = 6
DEFAULT_OBJECTS_PER_WAVE_COUNT = 2000
DEFAULT_OBJECT_BYTES = 4096
DEFAULT_THREADS_COUNT = 4
# 排空后的默认静置秒数：必须长于候选里最大的 MIMALLOC_PURGE_DELAY（purge_delay_100 为 0.1 秒），否则测不到归还（T6-08b）。
DEFAULT_DRAIN_SLEEP_SECONDS = 0.5
DEFAULT_CHILD_TIMEOUT_SECONDS = 120.0
# 设置了 purge delay 的候选，排空静置至少取该延迟的这么多倍，留出 mimalloc 真正归还页的时间。
PURGE_DELAY_DRAIN_MULTIPLIER_COUNT = 3


# LLM: 按主计划 C15/S6-3 强制拒绝 MIMALLOC_PURGE_DELAY=-1（关闭页归还会导致多波次常驻单调滞留）。
# 函数用途: 校验单个候选配置的环境变量覆盖，拦截非法的负值 purge delay。
def validate_candidate_env(env_overrides: Mapping[str, str]) -> dict[str, str]:
    validated: dict[str, str] = {}
    for raw_key, raw_value in env_overrides.items():
        key = str(raw_key).strip()
        value = str(raw_value).strip()
        if not key:
            raise ValueError("候选环境变量名不能为空")
        # mimalloc 在 POSIX 上按不区分大小写读取 MIMALLOC_* 选项，校验也按大写归一（T6-08c）。
        if key.upper().startswith("MIMALLOC_"):
            key = key.upper()
        if key == "MIMALLOC_PURGE_DELAY":
            try:
                parsed = int(value)
            except ValueError as exc:
                raise ValueError(f"MIMALLOC_PURGE_DELAY 必须为非负整数，实际为 {value!r}") from exc
            if parsed < 0:
                raise ValueError(
                    "拒绝将 MIMALLOC_PURGE_DELAY=-1（或负值）作为候选配置：关闭页归还会导致多波次内存无法释放。"
                )
        validated[key] = value
    return validated


# LLM: 仅从显式白名单继承必要路径/编码变量，剥离全部宿主 MIMALLOC_* 并强制指向独立临时 HOME。
# 函数用途: 为单个候选配置构造干净、隔离的子进程环境变量字典。
def build_isolated_child_env(
    temp_home: Path,
    env_overrides: Mapping[str, str],
    *,
    base_env: Mapping[str, str] | None = None,
) -> dict[str, str]:
    validated = validate_candidate_env(env_overrides)
    source = os.environ if base_env is None else base_env
    child_env: dict[str, str] = {}
    for key in _SAFE_INHERITED_ENV_KEYS:
        value = source.get(key)
        if value is not None:
            child_env[key] = value
    for key, value in validated.items():
        child_env[key] = value
    # 隔离键最后写，候选覆盖不能把子进程指回宿主 HOME（T6-08c）。
    child_env["HOME"] = str(temp_home)
    child_env["MY_AGENT_HOME"] = str(temp_home / ".my-agent")
    child_env["PYTHONPATH"] = str(REPO_ROOT)
    child_env["PYTHONDONTWRITEBYTECODE"] = "1"
    return child_env


# 函数用途: 解析 --extra-profile 形式（name:KEY=VAL,KEY2=VAL2）并验证其环境变量合法性。
def parse_extra_profile(spec: str) -> tuple[str, dict[str, str]]:
    if ":" not in spec:
        raise ValueError(f"--extra-profile 格式必须为 name:KEY=VAL[,KEY2=VAL2]，实际为 {spec!r}")
    name, raw_pairs = spec.split(":", 1)
    profile_name = name.strip()
    if not profile_name:
        raise ValueError("--extra-profile 缺少配置名称")
    overrides: dict[str, str] = {}
    for pair in raw_pairs.split(","):
        item = pair.strip()
        if not item:
            continue
        if "=" not in item:
            raise ValueError(f"--extra-profile 环境变量项缺少 '='：{item!r}")
        key, value = item.split("=", 1)
        if not key.strip().upper().startswith("MIMALLOC_"):
            raise ValueError(f"--extra-profile 只接受 MIMALLOC_* 候选变量，拒绝 {key.strip()!r}")
        overrides[key.strip()] = value.strip()
    return profile_name, validate_candidate_env(overrides)


# 函数用途: 根据命令行参数解析最终待测配置映射并执行合法性校验。
def resolve_profiles(args: argparse.Namespace) -> dict[str, dict[str, str]]:
    selected_names = [
        item.strip() for item in str(args.profiles or "").split(",") if item.strip()
    ]
    profiles: dict[str, dict[str, str]] = {}
    if selected_names:
        for name in selected_names:
            if name not in DEFAULT_PROFILES:
                raise ValueError(f"未知候选配置 {name!r}，可选：{', '.join(DEFAULT_PROFILES)}")
            profiles[name] = validate_candidate_env(DEFAULT_PROFILES[name])
    else:
        for name, env_map in DEFAULT_PROFILES.items():
            profiles[name] = validate_candidate_env(env_map)

    for delay in args.purge_delay or []:
        validated = validate_candidate_env({"MIMALLOC_PURGE_DELAY": str(delay)})
        profiles[f"purge_delay_{delay}"] = validated

    for spec in args.extra_profile or []:
        name, overrides = parse_extra_profile(spec)
        profiles[name] = overrides

    return profiles


# 函数用途: 采集当前进程的 CPU 耗时、缺页次数与历史峰值 RSS（Windows 不可用时返回 None）。
def _read_rusage_stats() -> dict[str, Any]:
    try:
        import resource
    except ImportError:
        return {
            "user_time_seconds": None,
            "sys_time_seconds": None,
            "minor_page_faults": None,
            "major_page_faults": None,
            "max_rss_bytes": None,
        }
    usage = resource.getrusage(resource.RUSAGE_SELF)
    scale = 1 if sys.platform == "darwin" else 1024
    return {
        "user_time_seconds": round(float(usage.ru_utime), 6),
        "sys_time_seconds": round(float(usage.ru_stime), 6),
        "minor_page_faults": int(getattr(usage, "ru_minflt", 0)),
        "major_page_faults": int(getattr(usage, "ru_majflt", 0)),
        "max_rss_bytes": int(usage.ru_maxrss * scale),
    }


# LLM: 每个工作线程通过独立 Context().run() 启动，遵循 G5 3.14t 自由线程安全规则，不复制调用方上下文。
#   对象数按 divmod 精确分给各线程（对象少于线程时多出的线程不起，T6-24）。全部线程分配完、对象仍存活时在
#   屏障处停住，主线程此刻取活峰值样本，再放行释放（T6-08a：释放后再采只能看到残留，排空回落比不出来）。
# 函数用途: 在当前进程内运行一轮多线程合成内存分配与释放负载，返回对象存活时的采样结果。
def _run_synthetic_wave(
    objects_per_wave: int,
    object_bytes: int,
    thread_count: int,
    sample_live: Any = None,
) -> Any:
    workers = max(1, int(thread_count))
    base, extra = divmod(max(0, int(objects_per_wave)), workers)
    counts = [count for count in (base + (1 if index < extra else 0) for index in range(workers)) if count > 0]
    errors: list[BaseException] = []
    errors_lock = threading.Lock()
    allocated = threading.Barrier(len(counts) + 1)
    release = threading.Event()

    def allocate_batch(count: int, seed: int) -> None:
        payloads: list[dict[str, Any]] = []
        try:
            payloads = [
                {
                    "idx": idx,
                    "seed": seed,
                    "buf": bytearray(object_bytes),
                }
                for idx in range(count)
            ]
            # 触碰每个块的首尾字节以触发真实物理页分配。
            for item in payloads:
                buf = item["buf"]
                if buf:
                    buf[0] = seed & 0xFF
                    buf[-1] = (seed + item["idx"]) & 0xFF
            allocated.wait()
            release.wait()
        except threading.BrokenBarrierError:
            pass
        except BaseException as exc:  # noqa: BLE001 - 捕获所有线程异常供主线程上报
            with errors_lock:
                errors.append(exc)
            allocated.abort()
        finally:
            payloads.clear()

    threads: list[threading.Thread] = []
    for index, count in enumerate(counts):
        thread = threading.Thread(
            target=Context().run,
            args=(allocate_batch, count, index),
            name=f"mimalloc-ab-w-{index}",
        )
        thread.start()
        threads.append(thread)
    live = None
    try:
        allocated.wait()
        if sample_live is not None:
            live = sample_live()
    except threading.BrokenBarrierError:
        pass
    finally:
        release.set()
        for thread in threads:
            thread.join()
    if errors:
        raise errors[0]
    return live


# LLM: 自由线程构建（Py_GIL_DISABLED）始终用 mimalloc；GIL 构建只有 PYTHONMALLOC=mimalloc 才用，否则 MIMALLOC_*
#   变量全部无效，A/B 结果没有意义（T6-08e）。
# 函数用途: 判断当前解释器的对象分配器是否为 mimalloc。
def _mimalloc_active() -> bool:
    if sysconfig.get_config_var("Py_GIL_DISABLED"):
        return True
    return os.environ.get("PYTHONMALLOC", "").startswith("mimalloc")


# 函数用途: 按候选的 purge delay 拉长排空静置，保证静置长于 mimalloc 的归还延迟（T6-08b）。
def _effective_drain_sleep(drain_sleep: float, env_overrides: Mapping[str, str]) -> float:
    try:
        delay_ms = int(env_overrides.get("MIMALLOC_PURGE_DELAY", "0"))
    except ValueError:
        delay_ms = 0
    return max(float(drain_sleep), delay_ms / 1000.0 * PURGE_DELAY_DRAIN_MULTIPLIER_COUNT)


# 函数用途: 在隔离子进程内执行完整多波次负载、采集跨平台内存与 rusage 并返回结构化结果。
def _run_worker(
    *,
    profile: str,
    waves: int,
    objects_per_wave: int,
    object_bytes: int,
    threads: int,
    drain_sleep_seconds: float,
) -> dict[str, Any]:
    gc.collect()
    baseline_snapshot = collect_platform_memory_snapshot(wave=0)
    rusage_before = _read_rusage_stats()
    started = time.monotonic()

    wave_samples: list[dict[str, Any]] = []
    residual_samples: list[dict[str, Any]] = []
    for wave_idx in range(1, waves + 1):
        live = _run_synthetic_wave(
            objects_per_wave,
            object_bytes,
            threads,
            sample_live=lambda index=wave_idx: collect_platform_memory_snapshot(wave=index),
        )
        gc.collect()
        wave_samples.append(live)
        residual_samples.append(collect_platform_memory_snapshot(wave=wave_idx))

    if drain_sleep_seconds > 0:
        time.sleep(drain_sleep_seconds)
    gc.collect()
    post_drain_snapshot = collect_platform_memory_snapshot(wave=waves + 1)

    elapsed_seconds = round(time.monotonic() - started, 6)
    rusage_after = _read_rusage_stats()
    rusage_delta: dict[str, Any] = {}
    for key in ("user_time_seconds", "sys_time_seconds", "minor_page_faults", "major_page_faults"):
        before_val = rusage_before.get(key)
        after_val = rusage_after.get(key)
        if before_val is not None and after_val is not None:
            diff = after_val - before_val
            rusage_delta[key] = round(diff, 6) if isinstance(diff, float) else int(diff)
        else:
            rusage_delta[key] = None
    rusage_delta["max_rss_bytes"] = rusage_after.get("max_rss_bytes")

    # T6-13：基线按带类型的样本传入，由判定按本次口径（PSS/RSS）取同口径的值。
    evaluation = evaluate_memory_longevity(
        wave_samples,
        post_drain_sample=post_drain_snapshot,
        baseline_sample=baseline_snapshot,
    )
    return {
        "profile": profile,
        "python_version": sys.version.split()[0],
        "gil_enabled": getattr(sys, "_is_gil_enabled", lambda: True)(),
        "mimalloc_active": _mimalloc_active(),
        "elapsed_seconds": elapsed_seconds,
        "baseline": baseline_snapshot,
        "waves": wave_samples,
        "residual_waves": residual_samples,
        "post_drain": post_drain_snapshot,
        "rusage": rusage_delta,
        "evaluation": evaluation,
    }


# 函数用途: 为指定候选配置拉起隔离子进程并收集解析后的 JSON 结果。
def _execute_profile_subprocess(
    profile: str,
    env_overrides: Mapping[str, str],
    args: argparse.Namespace,
) -> dict[str, Any]:
    temp_home = Path(tempfile.mkdtemp(prefix=f"mimalloc-ab-{profile}-"))
    try:
        child_env = build_isolated_child_env(temp_home, env_overrides)
        # 父进程以 -X gil=... 运行时子进程同样设置，A/B 两边的 GIL 状态一致（T6-08e）。
        gil_option = getattr(sys, "_xoptions", {}).get("gil")
        cmd = [
            sys.executable,
            *(["-X", f"gil={gil_option}"] if gil_option not in (None, True) else []),
            str(Path(__file__).resolve()),
            "--worker",
            "--worker-profile",
            profile,
            "--waves",
            str(args.waves),
            "--objects",
            str(args.objects),
            "--object-bytes",
            str(args.object_bytes),
            "--threads",
            str(args.threads),
            "--drain-sleep",
            str(_effective_drain_sleep(args.drain_sleep, env_overrides)),
        ]
        try:
            completed = subprocess.run(
                cmd,
                cwd=str(REPO_ROOT),
                env=child_env,
                capture_output=True,
                text=True,
                timeout=args.timeout,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            # T6-08d：单个候选超时只记一行失败，已完成的候选照常写进报告。POSIX 上超时异常带的是未解码字节。
            partial = exc.stderr or b""
            return {
                "profile": profile,
                "env_overrides": dict(env_overrides),
                "ok": False,
                "error": "worker_timeout",
                "stderr_tail": (partial.decode("utf-8", "replace") if isinstance(partial, bytes) else partial)[-500:],
            }
        if completed.returncode != 0:
            return {
                "profile": profile,
                "env_overrides": dict(env_overrides),
                "ok": False,
                "error": f"worker_exit_{completed.returncode}",
                "stderr_tail": (completed.stderr or "")[-500:],
            }
        try:
            payload = json.loads(completed.stdout)
        except ValueError:
            return {
                "profile": profile,
                "env_overrides": dict(env_overrides),
                "ok": False,
                "error": "worker_output_invalid",
                "stderr_tail": (completed.stderr or "")[-500:],
            }
        payload["env_overrides"] = dict(env_overrides)
        payload["ok"] = True
        return payload
    finally:
        shutil.rmtree(temp_home, ignore_errors=True)


# 函数用途: 将字节数值格式化为人类可读的 MiB 字符串。
def _fmt_mib(value: Any) -> str:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return "n/a"
    return f"{value / (1024 * 1024):.2f} MiB"


# LLM: 同时兼容 --dry-run 计划报告与实测执行报告，输出稳定的 Markdown 对比表格。
# 函数用途: 将 mimalloc A/B 对比 JSON 报告渲染为 Markdown 摘要。
def render_markdown_report(report: Mapping[str, Any]) -> str:
    lines = [
        "# mimalloc Opt-In A/B Benchmark Report",
        "",
        f"- Mode: `{'dry-run' if report.get('dry_run') else 'executed'}`",
        f"- Platform: `{report.get('platform', sys.platform)}`",
        f"- Python: `{report.get('python_version', sys.version.split()[0])}` (GIL={report.get('gil_enabled')})",
        f"- Workload: waves={report.get('config', {}).get('waves')}, "
        f"objects={report.get('config', {}).get('objects')}, "
        f"object_bytes={report.get('config', {}).get('object_bytes')}, "
        f"threads={report.get('config', {}).get('threads')}",
        "- Production defaults modified: `False` (opt-in benchmark only; `MIMALLOC_PURGE_DELAY=-1` forbidden)",
        "",
    ]
    if report.get("dry_run"):
        lines.extend(
            [
                "| Profile | Env Overrides | Isolated Child Env Ready |",
                "| --- | --- | --- |",
            ]
        )
        for item in report.get("results", []):
            env_desc = ", ".join(f"{k}={v}" for k, v in sorted(item.get("env_overrides", {}).items())) or "(none)"
            lines.append(f"| `{item['profile']}` | `{env_desc}` | `yes` |")
        lines.append("")
        return "\n".join(lines)

    inactive = [str(item["profile"]) for item in report.get("results", [])
                if item.get("ok") and item.get("mimalloc_active") is False]
    if inactive:
        lines.extend([
            f"- WARNING: mimalloc is not the active allocator for {', '.join(inactive)}; "
            "MIMALLOC_* overrides have no effect there (use a free-threaded build or PYTHONMALLOC=mimalloc).",
            "",
        ])
    lines.extend(
        [
            "| Profile | Env Overrides | Verdict | Criteria Mode | Authoritative | Peak Mem | Post-Drain | User CPU (s) | Sys CPU (s) | Min/Maj Faults | Reasons |",
            "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |",
        ]
    )
    for item in report.get("results", []):
        env_desc = ", ".join(f"{k}={v}" for k, v in sorted(item.get("env_overrides", {}).items())) or "(none)"
        if not item.get("ok"):
            lines.append(
                f"| `{item['profile']}` | `{env_desc}` | `ERROR` | `n/a` | `False` | n/a | n/a | n/a | n/a | n/a | `{item.get('error', 'failed')}` |"
            )
            continue
        evaluation = item.get("evaluation") or {}
        checks = evaluation.get("checks") or {}
        rusage = item.get("rusage") or {}
        peak_val = checks.get("peak_bytes") or checks.get("max_tail_bytes")
        post_drain_doc = item.get("post_drain") or {}
        metric_key = str(checks.get("metric") or "footprint_bytes")
        post_val = post_drain_doc.get(metric_key)
        faults = f"{rusage.get('minor_page_faults', 'n/a')}/{rusage.get('major_page_faults', 'n/a')}"
        reasons = ", ".join(evaluation.get("reasons") or []) or "ok"
        lines.append(
            f"| `{item['profile']}` | `{env_desc}` | `{'PASS' if evaluation.get('passed') else 'FAIL'}` | "
            f"`{evaluation.get('criteria_mode', 'unknown')}` | `{evaluation.get('leak_verdict_authoritative')}` | "
            f"{_fmt_mib(peak_val)} | {_fmt_mib(post_val)} | {rusage.get('user_time_seconds', 'n/a')} | "
            f"{rusage.get('sys_time_seconds', 'n/a')} | {faults} | `{reasons}` |"
        )
    lines.append("")
    return "\n".join(lines)


# 函数用途: 构建 mimalloc A/B 基准脚本的命令行参数解析器。
def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Opt-in isolated mimalloc A/B memory longevity benchmark harness (never changes production defaults)."
    )
    parser.add_argument("--waves", type=int, default=DEFAULT_WAVES_COUNT, help="Number of allocation/drain waves.")
    parser.add_argument("--objects", type=int, default=DEFAULT_OBJECTS_PER_WAVE_COUNT, help="Synthetic objects per wave.")
    parser.add_argument("--object-bytes", type=int, default=DEFAULT_OBJECT_BYTES, help="Payload bytes per object.")
    parser.add_argument("--threads", type=int, default=DEFAULT_THREADS_COUNT, help="Worker threads per wave.")
    parser.add_argument("--drain-sleep", type=float, default=DEFAULT_DRAIN_SLEEP_SECONDS, help="Post-drain settle sleep seconds.")
    parser.add_argument("--timeout", type=float, default=DEFAULT_CHILD_TIMEOUT_SECONDS, help="Per-profile subprocess timeout seconds.")
    parser.add_argument(
        "--profiles",
        default="",
        help=f"Comma-separated default profile subset (choices: {', '.join(DEFAULT_PROFILES)}).",
    )
    parser.add_argument(
        "--purge-delay",
        action="append",
        type=int,
        default=[],
        help="Additional non-negative MIMALLOC_PURGE_DELAY candidate value (-1 is explicitly refused).",
    )
    parser.add_argument(
        "--extra-profile",
        action="append",
        default=[],
        help="Additional custom profile as name:KEY=VAL[,KEY2=VAL2] (MIMALLOC_PURGE_DELAY=-1 is refused).",
    )
    parser.add_argument("--output", type=Path, default=None, help="Optional path to write JSON comparison report.")
    parser.add_argument("--markdown-output", type=Path, default=None, help="Optional path to write Markdown report.")
    parser.add_argument("--dry-run", action="store_true", help="Validate arguments/profiles and print execution plan without spawning children.")
    parser.add_argument("--worker", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--worker-profile", default="baseline", help=argparse.SUPPRESS)
    return parser


# 函数用途: 校验命令行参数并驱动 dry-run、子进程 worker 或完整 A/B 对比执行。
def main(argv: Sequence[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    if args.waves <= 0 or args.objects <= 0 or args.object_bytes <= 0 or args.threads <= 0:
        parser.error("--waves, --objects, --object-bytes, and --threads must be positive integers.")
    if args.drain_sleep < 0 or args.timeout <= 0:
        parser.error("--drain-sleep must be >= 0 and --timeout must be > 0.")

    if args.worker:
        result = _run_worker(
            profile=args.worker_profile,
            waves=args.waves,
            objects_per_wave=args.objects,
            object_bytes=args.object_bytes,
            threads=args.threads,
            drain_sleep_seconds=args.drain_sleep,
        )
        print(json.dumps(result, ensure_ascii=False))
        return 0

    try:
        profiles = resolve_profiles(args)
    except ValueError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2

    config_summary = {
        "waves": args.waves,
        "objects": args.objects,
        "object_bytes": args.object_bytes,
        "threads": args.threads,
        "drain_sleep_seconds": args.drain_sleep,
    }
    if args.dry_run:
        plan_rows: list[dict[str, Any]] = []
        for name, overrides in profiles.items():
            sample_home = Path(tempfile.gettempdir()) / f"mimalloc-ab-dryrun-{name}"
            planned_env = build_isolated_child_env(sample_home, overrides)
            plan_rows.append(
                {
                    "profile": name,
                    "env_overrides": dict(overrides),
                    "isolated_home": planned_env["HOME"],
                    "isolated_my_agent_home": planned_env["MY_AGENT_HOME"],
                    "mimalloc_env_keys": sorted(k for k in planned_env if k.startswith("MIMALLOC_")),
                }
            )
        report: dict[str, Any] = {
            "schema_version": "mimalloc_ab_harness.v1",
            "dry_run": True,
            "platform": sys.platform,
            "python_version": sys.version.split()[0],
            "gil_enabled": getattr(sys, "_is_gil_enabled", lambda: True)(),
            "config": config_summary,
            "results": plan_rows,
        }
    else:
        results = [
            _execute_profile_subprocess(name, overrides, args)
            for name, overrides in profiles.items()
        ]
        report = {
            "schema_version": "mimalloc_ab_harness.v1",
            "dry_run": False,
            "platform": sys.platform,
            "python_version": sys.version.split()[0],
            "gil_enabled": getattr(sys, "_is_gil_enabled", lambda: True)(),
            "config": config_summary,
            "results": results,
        }

    markdown = render_markdown_report(report)
    report["markdown_summary"] = markdown
    if args.output is not None:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    if args.markdown_output is not None:
        args.markdown_output.parent.mkdir(parents=True, exist_ok=True)
        args.markdown_output.write_text(markdown, encoding="utf-8")
    if args.output is None and args.markdown_output is None:
        print(markdown)
    # T6-08d：有候选失败（非零退出、超时、输出无效）时整体以非零退出，不能报成功。
    if not report["dry_run"] and not all(row.get("ok") for row in report["results"]):
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
