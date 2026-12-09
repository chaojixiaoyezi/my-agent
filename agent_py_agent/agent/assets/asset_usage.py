# LLM: 只读查询：以 mode=ro 打开本 owner 的 data/asset_run_summary.sqlite3，不建库、不建表、不取路径锁、不写任何状态；
#   窗口 1–90 天且全部走索引，库或表缺失时返回空形状而不是报错。返回值只含哈希、规范化路径/参数与短标签，不含正文。
# 模块用途: 监控轮次统计、资产使用统计、监控观察到的引用、指纹轮次与单轮调用序列的查询合同（Wave 2 的输入）。
from __future__ import annotations

import sqlite3
from contextlib import closing, contextmanager
from datetime import datetime
from pathlib import Path

from .usage_store import usage_db_path

_TOOL_CALL_COVERAGE = ("complete", "target")


# LLM: 窗口只接受 1–90 的整数天（bool 不算整数）；非法值按接口约定的 INVALID_SCHEMA 拒绝。
# 函数用途: 校验并返回窗口起点时间戳与当前时间。
def _window(window_days, now) -> tuple[float, float]:
    if type(window_days) is not int or not 1 <= window_days <= 90:
        raise ValueError("INVALID_SCHEMA: window_days 必须是 1–90 的整数")
    current = datetime.now().timestamp() if now is None else float(now)
    return current - window_days * 86400.0, current


# LLM: 时间统一转成带本机时区的 ISO 8601；0 或缺失返回 None。
# 函数用途: 把时间戳格式化成接口使用的时间串。
def _iso(value) -> str | None:
    return datetime.fromtimestamp(float(value)).astimezone().isoformat() if value else None


# LLM: 只读打开（mode=ro），库不存在、不是常规文件或使用账表不存在时给出 None；连接退出即关闭。
# 函数用途: 取得本 owner 使用账的只读连接。
@contextmanager
def _reader(owner_home):
    from ..io.sqlite_pool import open_budgeted_sqlite

    path = usage_db_path(owner_home)
    try:
        info = path.lstat()
    except FileNotFoundError:
        yield None
        return
    if not path.is_file() or path.is_symlink() or info.st_size == 0:
        yield None
        return
    with closing(open_budgeted_sqlite(path, path.as_uri() + "?mode=ro", uri=True, timeout=1)) as conn:
        try:
            ready = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='usage_skill_outcomes'").fetchone()
        except sqlite3.Error:
            ready = None
        yield conn if ready else None


# LLM: 平均值保留 1 位小数，分母为 0 时给 0；占比保留 4 位小数。
# 函数用途: 安全求均值。
def _avg(total, count, digits=1) -> float:
    return round(total / count, digits) if count else 0.0


# LLM: 轮次数与平均秒数计全部已登记轮次；平均工具调用数与命令构成只计已抽到调用的轮次（complete/target），
#   pending 与没找到调用的轮次单列在 coverage，不把"读不到"算成 0 次调用。by_outcome 先按终态分组，
#   再按该轮第一条固定路径脚本调用的退出码另出 exit_<code> 组（两种分组互不排斥）。
# 函数用途: 统计一个监控在窗口内的轮次、耗时、调用数、结果分布、命令构成和同轮重试。
def monitor_usage(owner_home, job_id, *, window_days=7, now=None) -> dict:
    since, current = _window(window_days, now)
    empty = {"job_id": job_id, "window_days": window_days, "rounds": 0, "avg_seconds": 0.0, "avg_tool_calls": 0.0,
             "by_outcome": [], "command_mix": {"fixed_script": 0.0, "adhoc_inline": 0.0, "template": 0.0},
             "same_round_retries": 0, "coverage": {"rounds_extracted": 0, "rounds_pending": 0, "rounds_without_calls": 0}}
    with _reader(owner_home) as conn:
        if conn is None:
            return empty
        rows = conn.execute(
            "SELECT status,first_exit,seconds,tool_calls,shell_calls,fixed_script,adhoc_inline,template,doc_read,"
            "retries,coverage FROM usage_rounds WHERE job_id=? AND ended_at>=? AND ended_at<=?",
            (job_id, since, current)).fetchall()
    if not rows:
        return empty
    groups: dict[str, list] = {}
    totals = {"seconds": 0.0, "calls": 0, "counted": 0, "shell": 0, "fixed": 0, "inline": 0, "template": 0, "retries": 0}
    coverage = {"rounds_extracted": 0, "rounds_pending": 0, "rounds_without_calls": 0}
    for status, first_exit, seconds, calls, shell, fixed, inline, template, docs, retries, state in rows:
        counted = state in _TOOL_CALL_COVERAGE
        totals["seconds"] += seconds
        coverage["rounds_extracted" if counted else "rounds_pending" if state == "pending" else "rounds_without_calls"] += 1
        if counted:
            totals.update(calls=totals["calls"] + calls, counted=totals["counted"] + 1, shell=totals["shell"] + shell,
                          fixed=totals["fixed"] + fixed, inline=totals["inline"] + inline,
                          template=totals["template"] + template + docs, retries=totals["retries"] + retries)
        keys = [status] + ([f"exit_{first_exit}"] if first_exit is not None and counted else [])
        for key in keys:
            group = groups.setdefault(key, [0, 0.0, 0, 0])
            group[0] += 1
            group[1] += seconds
            group[2] += calls if counted else 0
            group[3] += int(counted)
    by_outcome = [{"key": key, "rounds": value[0], "avg_seconds": _avg(value[1], value[0]),
                   "avg_tool_calls": _avg(value[2], value[3])}
                  for key, value in sorted(groups.items(), key=lambda item: (-item[1][0], item[0]))]
    shell = totals["shell"]
    return {**empty, "rounds": len(rows), "avg_seconds": _avg(totals["seconds"], len(rows)),
            "avg_tool_calls": _avg(totals["calls"], totals["counted"]), "by_outcome": by_outcome,
            "command_mix": {"fixed_script": _avg(totals["fixed"], shell, 4), "adhoc_inline": _avg(totals["inline"], shell, 4),
                            "template": _avg(totals["template"], shell, 4)},
            "same_round_retries": totals["retries"], "coverage": coverage}


# LLM: 脚本/工作流：执行器与引擎的运行（镜像行）加上 shell 指纹命中构成 runs；监控归属按 fingerprint/scheduled_target/tool
#   三种来源分组，执行器镜像行不带监控、不重复计入 by_monitor。skill：拆成携带注入与主动使用，主动使用另给不同任务数、
#   效果与分版本计数；生命周期来自学习注册表（内置 skill 为 None）。
# 函数用途: 统计单个脚本、工作流或 skill 在窗口内的使用情况。
def asset_usage(owner_home, kind, asset_id, *, window_days=7, now=None) -> dict:
    if kind == "monitor":
        return monitor_usage(owner_home, asset_id, window_days=window_days, now=now)
    if kind not in {"script", "workflow", "skill"}:
        raise ValueError("ASSET_KIND_INVALID: kind 只能是 script、workflow、skill 或 monitor")
    since, current = _window(window_days, now)
    if kind == "skill":
        return _skill_usage(owner_home, asset_id, since, current, window_days)
    result = {"kind": kind, "id": asset_id, "window_days": window_days, "runs": 0, "failures": 0, "last_status": "",
              "by_monitor": [], "fingerprint_hits": 0}
    with _reader(owner_home) as conn:
        if conn is None:
            return result
        rows = conn.execute("SELECT source,job_id,count,failures,outcome,ended_at FROM run_asset_usage "
                            "WHERE kind=? AND ref=? AND ended_at>=? AND ended_at<=?",
                            (kind, asset_id, since, current)).fetchall()
    monitors: dict[str, int] = {}
    latest = (0.0, "")
    for source, job_id, count, failures, outcome, ended_at in rows:
        if source in {"runner", "engine", "fingerprint"}:
            result["runs"] += count
            result["failures"] += failures
            status = outcome if source != "fingerprint" else ("failed" if failures else "succeeded")
            latest = max(latest, (ended_at, status))
        if source == "fingerprint":
            result["fingerprint_hits"] += count
        if job_id:
            monitors[job_id] = monitors.get(job_id, 0) + count
    result["last_status"] = latest[1]
    result["by_monitor"] = [{"monitor": {"kind": "monitor", "id": job_id}, "runs": runs}
                            for job_id, runs in sorted(monitors.items(), key=lambda item: (-item[1], item[0]))]
    return result


# LLM: 主动=manual_get/manual_search/executed，携带=host_injected；不同任务数只数非空 task_key；
#   helped/hurt 来自任务结束时自动记录的效果表（每个 skill×任务至多一条）。by_version 的版本号由学习注册表里
#   当前版本与上一稳定版本的 sha 换算，换算不到时保留事件里的内容 sha256（没有则为空串）。
# 函数用途: 计算 skill 的拆分使用指标。
def _skill_usage(owner_home, skill_id, since, current, window_days) -> dict:
    from .usage_store import _ACTIVE_SKILL_EVENTS, _CARRIED_SKILL_EVENTS

    lifecycle, version_names = _skill_lifecycle(owner_home, skill_id)
    result = {"kind": "skill", "id": skill_id, "window_days": window_days, "carried_injections": 0, "active_uses": 0,
              "distinct_tasks": 0, "helped": 0, "hurt": 0, "lifecycle": lifecycle,
              "last_active_use_at": None, "by_version": []}
    with _reader(owner_home) as conn:
        if conn is None:
            return result
        events = conn.execute("SELECT event,task_key,version,at FROM usage_skill_events WHERE skill_id=? AND at>=? "
                              "AND at<=?", (skill_id, since, current)).fetchall()
        outcomes = conn.execute("SELECT outcome,count(*) FROM usage_skill_outcomes WHERE skill_id=? AND at>=? AND at<=? "
                                "GROUP BY outcome", (skill_id, since, current)).fetchall()
    tasks, versions, last = set(), {}, 0.0
    for event, task_key, version, at in events:
        if event in _CARRIED_SKILL_EVENTS:
            result["carried_injections"] += 1
        elif event in _ACTIVE_SKILL_EVENTS:
            result["active_uses"] += 1
            if task_key:
                tasks.add(task_key)
            name = version_names.get(version, version)
            versions[name] = versions.get(name, 0) + 1
            last = max(last, at)
    result.update(distinct_tasks=len(tasks), last_active_use_at=_iso(last),
                  by_version=[{"version": version, "active_uses": count} for version, count in sorted(versions.items())],
                  **{outcome: count for outcome, count in outcomes if outcome in {"helped", "hurt"}})
    return result


# LLM: 只读学习注册表里这个 skill 的维护投影；读不到或不是学习 skill 时返回 (None, {})，不创建任何目录。
# 函数用途: 给出 skill 的生命周期状态、"还差几次转正"，以及内容 sha256 到版本号的换算表。
def _skill_lifecycle(owner_home, skill_id) -> tuple[dict | None, dict[str, str]]:
    from ..capability.skill_learning_maintenance import uses_to_establish
    from ..capability.skill_learning_store import SkillLearningStore

    home = Path(owner_home)
    try:
        if not (home / "data" / "skill_learning").is_dir():
            return None, {}
        registry = SkillLearningStore(home / "data" / "skill_learning", home / "skills").load_registry()
    except Exception:  # noqa: BLE001 - 只读统计不因注册表异常失败。
        return None, {}
    record = registry.skills.get(skill_id)
    if record is None:
        return None, {}
    maint = dict(record.maintenance or {})
    names = {str(record.sha256 or "").lower(): str(record.version)}
    stable = maint.get("previous_stable")
    if isinstance(stable, dict) and stable.get("sha256") and stable.get("version") is not None:
        names.setdefault(str(stable["sha256"]).lower(), str(stable["version"]))
    return ({"state": str(maint.get("state") or "trial"), "quality": str(maint.get("quality") or "trial"),
             "uses_to_establish": uses_to_establish(maint)}, names)


# LLM: "高频"排行口径：按窗口内主动使用涉及的不同任务数降序，再按主动使用次数降序、skill 名升序；
#   只统计有过主动使用的 skill，携带注入只作附带数字、不参与排序。最多 limit 项。
# 函数用途: 给出 skill 高频排行。
def frequent_skills(owner_home, *, window_days=7, now=None, limit=50) -> list[dict]:
    from .usage_store import _ACTIVE_SKILL_EVENTS, _CARRIED_SKILL_EVENTS

    since, current = _window(window_days, now)
    active = ",".join(f"'{event}'" for event in sorted(_ACTIVE_SKILL_EVENTS))
    carried = ",".join(f"'{event}'" for event in sorted(_CARRIED_SKILL_EVENTS))
    with _reader(owner_home) as conn:
        if conn is None:
            return []
        rows = conn.execute(
            f"SELECT skill_id,count(DISTINCT CASE WHEN event IN ({active}) AND task_key<>'' THEN task_key END) AS tasks,"
            f"sum(event IN ({active})) AS uses,sum(event IN ({carried})) FROM usage_skill_events "
            "WHERE at>=? AND at<=? GROUP BY skill_id HAVING uses>0 ORDER BY tasks DESC, uses DESC, skill_id LIMIT ?",
            (since, current, int(limit))).fetchall()
    return [{"id": skill_id, "distinct_tasks": tasks, "active_uses": uses, "carried_injections": carried_count}
            for skill_id, tasks, uses, carried_count in rows]


# LLM: 汇总一个监控在窗口内观察到的已登记资产与未登记指纹（执行器镜像行不属于任何监控，不出现）；
#   每项给出出现次数与涉及轮次数，按轮次数、次数降序，最多 limit 项。
# 函数用途: 列出监控实际用到的资产与指纹，供描述引用与候选使用。
def observed_refs(owner_home, job_id, *, window_days=3, now=None, limit=500) -> list[dict]:
    since, current = _window(window_days, now)
    with _reader(owner_home) as conn:
        if conn is None:
            return []
        rows = conn.execute(
            "SELECT kind,ref,rule_id,max(label),sum(count),count(DISTINCT run_id) FROM run_asset_usage "
            "WHERE job_id=? AND ended_at>=? AND ended_at<=? AND source NOT IN ('runner','engine') "
            "GROUP BY kind,ref,rule_id ORDER BY count(DISTINCT run_id) DESC, sum(count) DESC, kind, ref LIMIT ?",
            (job_id, since, current, int(limit))).fetchall()
    return [{"kind": kind, "id": None if kind == "fingerprint" else ref, "fingerprint": ref if kind == "fingerprint" else None,
             "label": label or "", "rule_id": rule_id, "count": count, "rounds": rounds}
            for kind, ref, rule_id, label, count, rounds in rows]


# LLM: 按指纹聚合监控在窗口内的调用：涉及轮次、出现次数、最近 5 个轮次样本与首末出现时间；
#   这是 Wave 2 固化候选的输入，按轮次数降序。
# 函数用途: 列出监控每个执行指纹的跨轮次统计。
def fingerprint_rounds(owner_home, job_id, *, window_days=3, now=None, limit=500) -> list[dict]:
    since, current = _window(window_days, now)
    with _reader(owner_home) as conn:
        if conn is None:
            return []
        rows = conn.execute(
            "SELECT fingerprint,kind,max(path),max(content_sha256),max(asset_id),count(DISTINCT run_id),count(*),"
            "min(started_at),max(started_at),max(label) FROM usage_invocations WHERE job_id=? AND ended_at>=? AND ended_at<=? "
            "GROUP BY fingerprint,kind ORDER BY count(DISTINCT run_id) DESC, count(*) DESC, fingerprint LIMIT ?",
            (job_id, since, current, int(limit))).fetchall()
        samples: dict[str, list[str]] = {}
        wanted = {row[0] for row in rows}
        for fingerprint, run_id in conn.execute(
                "SELECT fingerprint,run_id FROM usage_invocations WHERE job_id=? AND ended_at>=? AND ended_at<=? "
                "ORDER BY ended_at DESC", (job_id, since, current)):
            bucket = samples.setdefault(fingerprint, [])
            if fingerprint in wanted and len(bucket) < 5 and run_id not in bucket:
                bucket.append(run_id)
    return [{"fingerprint": fingerprint, "kind": kind, "path": path, "content_sha256": sha, "asset_id": asset_id or None,
             "rounds": rounds, "occurrences": occurrences, "sample_run_ids": samples.get(fingerprint, []),
             "first_seen": _iso(first), "last_seen": _iso(last), "label": label or ""}
            for fingerprint, kind, path, sha, asset_id, rounds, occurrences, first, last, label in rows]


# LLM: 单轮调用按原发生顺序返回（主记录与同一调用里的附加脚本记录都在内）；是 Wave 2 影子运行对比的输入。
# 函数用途: 返回一轮定时执行的有序调用序列。
def round_invocations(owner_home, run_id) -> list[dict]:
    with _reader(owner_home) as conn:
        if conn is None:
            return []
        rows = conn.execute("SELECT kind,fingerprint,path,content_sha256,args,exit_code,started_at,asset_id "
                            "FROM usage_invocations WHERE run_id=? ORDER BY seq", (str(run_id),)).fetchall()
    return [{"kind": kind, "fingerprint": fingerprint, "path": path, "content_sha256": sha, "args": args,
             "exit_code": exit_code, "started_at": _iso(started), "asset_id": asset_id or None}
            for kind, fingerprint, path, sha, args, exit_code, started, asset_id in rows]


# LLM: 记录的相对路径以调用时的 working_dir 为基准；取同一监控、同一路径与内容最近的至多 limit 次调用记下的目录，
#   新到旧去重。早期构建的表没有 cwd 列、库或表不存在时返回空列表。
# 函数用途: 返回某监控调用某个脚本/文档时用过的工作目录，供 S5 自动固化找源文件。
def invocation_dirs(owner_home, job_id, path, content_sha256, *, limit=64) -> list[str]:
    with _reader(owner_home) as conn:
        if conn is None:
            return []
        try:
            rows = conn.execute("SELECT cwd FROM usage_invocations WHERE job_id=? AND path=? AND content_sha256=? "
                                "ORDER BY ended_at DESC LIMIT ?",
                                (str(job_id), str(path), str(content_sha256), int(limit))).fetchall()
        except sqlite3.Error:
            return []
    return list(dict.fromkeys(row[0] for row in rows if row[0]))
