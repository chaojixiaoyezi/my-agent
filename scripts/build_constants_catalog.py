#!/usr/bin/env python3
# LLM: 模块级数值常数的“只读目录”生成器（参数中心 P10）。只做静态扫描：用 ast 解析源码文件，
#   不 import 任何产品代码，不读运行时配置。产物是随包 JSON（agent_py_agent/config/constants_catalog.json），
#   供 /settings internal 与 user_config search 做查找展示；常数的权威位置仍是读取它的那行源码，
#   目录只是投影，绝不参与任何机器判定。协议类常数（状态码、事件名、版本号等）按规则排除。
#   改动扫描规则须同步 agent_py_agent/tests/test_constants_catalog.py（一致性、白名单、协议排除、单位/类别样例）。
# 模块用途: 让人和 my-agent 一眼看到“这个常数在哪个文件哪一行、值多少、单位是什么、干什么用”，
#   要改就去那一行改；--check 模式供守卫测试验证目录与源码一致。
from __future__ import annotations

import argparse
import ast
import json
import operator
import re
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1]
_PACKAGE = _ROOT / "agent_py_agent"
_DEFAULT_OUTPUT = _PACKAGE / "config" / "constants_catalog.json"
# 扫描范围：产品代码主体（与 test_constant_names_unique 同一口径），不含测试、vendor 与数据目录。
_SCANNED = ("agent", "cli")
# 模块级、全大写（允许前导下划线）的常数才算目录对象。
_NAME = re.compile(r"^_*[A-Z][A-Z0-9_]*$")
# 说明要求是中文：紧挨着定义上方的注释行必须含中文字符。
_CJK = re.compile(r"[\u4e00-\u9fff]")

# 单位推导：常数名结尾后缀 → 中文单位；长后缀优先，推不出记空（表示没有单位或不适用）。
_UNIT_SUFFIXES = (
    ("_BYTE_BUDGET", "字节"),
    ("_SECONDS", "秒"),
    ("_SECOND", "秒"),
    ("_MILLISECONDS", "毫秒"),
    ("_MS", "毫秒"),
    ("_MINUTES", "分钟"),
    ("_HOURS", "小时"),
    ("_DAYS", "天"),
    ("_CHARS", "字符"),
    ("_BYTES", "字节"),
    ("_PX", "像素"),
    ("_PIXELS", "像素"),
    ("_FRAMES", "帧"),
    ("_MEMBERS", "个成员"),
    ("_DEPTH", "层"),
    ("_NODES", "个节点"),
    ("_SKILLS", "个技能"),
    ("_TOKENS", "tokens"),
    ("_TOKEN", "tokens"),
    ("_COUNT", "个"),
    ("_PERCENT", "%"),
    ("_TURNS", "轮"),
    ("_FILES", "个文件"),
    ("_ENTRIES", "条"),
    ("_ROWS", "行"),
    ("_RECORDS", "条"),
    ("_CHECKPOINTS", "个检查点"),
    ("_OFFSETS", "个偏移量"),
    ("_CURSORS", "个游标"),
    ("_DIRS", "个目录"),
    ("_SOURCES", "个来源"),
    ("_CACHED", "个"),
    ("_PATHS", "个路径"),
    ("_IDS", "个"),
    ("_PROPOSALS", "个提案"),
    ("_KEYS_PER_FILE", "个"),
    ("_SIZE", "个"),
    ("_REQUESTS", "次"),
    ("_KB", "KB"),
    ("_MB", "MB"),
    ("_GB", "GB"),
)

# 跨业务共享合同不能为展示单位改名；只为这些明确量纲的名字补单位，不豁免目录完整性或中文说明。
_UNIT_OVERRIDES = {
    "FINISHED_RECHECK_LIMIT": "个后台片",
    "KEPT_CLOSEOUT_PARKED_STATUS": "状态码",
    "RECENT_REQUEST_LIMIT": "个请求",
    "HISTORY_WINDOW_LINES": "行",
    "LLM_RECORDS_AGGREGATE_MAX_MODELS": "个模型",
    "OPENAI_COMPAT_MAX_MESSAGES": "条消息",
    "POLICY_RULES_MAX_PER_OWNER": "条规则",
    "POLICY_PENDING_MAX_PER_OWNER": "条",
    "POLICY_HISTORY_MAX_SEGMENTS": "个分段",
    "SCOPE_RULES_MAX_PER_OWNER": "条规则",
    "SCOPE_TASK_RULES_MAX_PER_TASK": "条规则",
    "POLICY_JUDGE_WORKERS": "个线程",
    "SIDE_QUESTIONS_MAX_PER_CONVERSATION": "个问题",
    "SIDE_QUESTIONS_MAX_CONCURRENT_PER_OWNER": "个问题",
    "SIDE_QUESTION_WORKERS": "个线程",
    "SIDE_QUESTION_CONTEXT_MAX_MESSAGES": "条消息",
    "AGENT_PROMPT_HISTORY_MAX_PER_ROLE": "个版本",
    "PROMPT_TRIGGERS_MAX_PER_ROLE": "条规则",
    "SKILL_ZIP_MAX_COMPRESSION_RATIO": "倍",
    "CUSTOM_TOOLS_MAX_PER_OWNER": "个工具",
    "NOTIFY_CHANNELS_MAX_PER_OWNER": "个渠道",
    "NOTIFY_DRAIN_BATCH": "条",
    "NOTIFY_WORKERS": "个线程",
    "OPS_UPDATE_LOG_RING": "条",
    "FS_WATCH_MAX_SUBSCRIPTIONS_PER_OWNER": "个订阅",
    "FS_WATCH_MAX_ENTRIES_PER_SCAN": "个目录项",
    "FS_SEARCH_MAX_CONCURRENT": "个查询",
    "SCM_MAX_SUBSCRIPTIONS_PER_OWNER": "个订阅",
    "SCM_MAX_PATHS_PER_ACTION": "条路径",
    "ACP_MAX_SESSIONS_PER_OWNER": "个会话",
    "WEB_TERMINAL_MAX_SESSIONS_PER_OWNER": "个会话",
    "PRESENCE_MAX_MEMBERS_PER_DOC": "个成员",
    "ABORTED_TICKETS_LIMIT": "张票据",
    "ARTIFACT_OFFSET_APPEND_WITNESS_LIMIT": "条",
    "ARTIFACT_OFFSET_BUILD_QUEUE": "个索引",
    "ARTIFACT_OFFSET_BUILD_WORKERS": "个线程",
    "ARTIFACT_OFFSET_MAX_CANDIDATES": "行",
    "ARTIFACT_OFFSET_MAX_COLD_APPEND_LINKS": "条",
    "ARTIFACT_OFFSET_MAX_LIVE_GENERATIONS": "代",
    "ASSET_GENERATION": "代",
    "ATTACHMENT_TOTAL": "字节",
    "BACKGROUND_DISPATCH_HISTORY_LIMIT": "条",
    "BATCH_LIMIT": "条",
    "BATCH_READY_DAYS": "个日分组",
    "BATCH_WAIT": "秒",
    "BUCKET_HASH_MASK": "整数",
    "BURST_GROUPS": "个批次",
    "BYTE_LIMIT": "字节",
    "CACHE_ENTRY_OVERHEAD": "字节",
    "CACHE_EPOCH": "代",
    "CLAIM_TOKEN_LOCK_NS": "整数",
    "CONTROL_RECHECK_LIMIT": "条回执",
    "DEADLINE_HEAP_SLACK": "条",
    "DISCOVERY_DEADLINE_CAPACITY": "个任务",
    "DISCOVERY_TICK_PAGES": "页",
    "DISPLAY_WORKERS": "个线程",
    "DUE_PROMOTION_BATCH": "个请求",
    "EGRESS_AUDIT_PAGE_MAX": "条",
    "FILE_LIMIT": "个文件",
    "FIRST_STAGING_MONTH": "月",
    "GROUP_LIMIT": "个成员",
    "HISTORY_PREPARATION_RETRY_LIMIT": "次",
    "HISTORY_REPAIR_LIMIT": "条",
    "HISTORY_REPAIR_PARALLELISM": "个线程",
    "HISTORY_WAIT_SIGNAL_PAGE": "条提示",
    "INBOX_RETRY_AFTER": "秒",
    "LEASE_RENEW_OWNER_QUEUE_LIMIT": "个任务",
    "LEASE_RENEW_OWNER_WORKERS": "个线程",
    "LEASE_RENEW_QUEUE_LIMIT": "个任务",
    "LINUX_CLOCK_REALTIME_COARSE": "时钟编号",
    "LEASE_RENEW_RETRY_LIMIT": "次",
    "LIST_PAGE_MAX_KEYS": "个会话",
    "MAX_LABELS": "个标签",
    "MAX_LABEL_LENGTH": "字符",
    "MAX_LABEL_SERIES": "条",
    "MAX_PROBES": "个在途任务",
    "MAX_PENDING_DAYS": "个日分组",
    "MAX_ROUTES": "条线路",
    "MIGRATION_PAGE": "条",
    "NATIVE_COMMAND_BATCH": "个操作",
    "NATIVE_READ_LIMIT": "个管道",
    "ORPHAN_JOURNAL_PAGE": "行",
    "OWNER_COMPLETED_BURST": "个请求",
    "PAGE": "条",
    "PATH_LOCK_ROOTS_PER_SHARD": "个目录",
    "PROBE_DELAY": "秒",
    "PROC_PIDLISTFDS": "操作编号",
    "PROCESS_HEARTBEAT_MAX_AGE": "秒",
    "PROCESS_SESSION_PAGE_MAX": "个会话",
    "PROJECTION_JOURNAL_LIMIT": "字节",
    "PROPOSAL_CHANGE_WINDOW": "条",
    "RECHECK_LIMIT": "张票据",
    "RECLAIM_BATCH": "条",
    "RECOVERY_RECHECK_DELAY": "秒",
    "REFERENCE_CHUNK_ITEMS": "条",
    "SQLITE_ROW_ID_MAX": "整数",
    "TIMING_SAMPLE_STRIDE": "次",
    "UNCLOSED_RETIREMENT_CURSOR": "序号",
    "WATERMARK_BATCH": "条",
    "WATERMARK_BATCH_DELAY": "秒",
    "WATERMARK_INTERVAL": "秒",
    "WINDOWS_CAPTURE_WORKERS": "个采集任务",
}

# 类别判定：按顺序命中第一条关键字（只读常数名，纯展示用，不参与守卫）。重试在超时前（_MAX_RETRIES 算重试），
# 超时在上限前（名字带 TIMEOUT 的按超时归类更贴切），比例阈值在上限前（_MAX_PERCENT 算比例）。
_CATEGORY_RULES = (
    ("重试", ("RETRY", "RETRIES", "ATTEMPT", "REDISPATCH")),
    ("超时", ("TIMEOUT",)),
    ("比例阈值", ("RATIO", "PERCENT", "THRESHOLD", "FACTOR")),
    ("上限预算", ("MAX", "LIMIT", "BUDGET", "RESERVE")),
)

# 协议类常数不收：状态码、事件名、schema/格式版本号、协议标记、类型名。这些是协议身份不是可调数值。
_PROTOCOL_MARKERS = ("VERSION", "STATUS", "EVENT", "SCHEMA", "PROTOCOL", "CODE")

# 数值字面量的算术求值表（只处理“简单算术”，与 _is_numeric 的判定范围一致）。
_UNARY = {ast.USub: operator.neg, ast.UAdd: operator.pos}
_BINARY = {
    ast.Add: operator.add,
    ast.Sub: operator.sub,
    ast.Mult: operator.mul,
    ast.Div: operator.truediv,
    ast.FloorDiv: operator.floordiv,
    ast.Mod: operator.mod,
    ast.Pow: operator.pow,
}


# LLM: 只认数字字面量与由它们组成的简单算术（四则、整除、取模、乘方、正负号）；布尔、字符串、列表不是数值。
#   与 test_constant_names_unique 的同一判定口径，保证目录与“同名常数守卫”看到的集合一致。
# 函数用途: 判断赋值右边是不是纯数值表达式。
def _is_numeric(node: ast.AST) -> bool:
    if isinstance(node, ast.Constant):
        return type(node.value) in (int, float)
    if isinstance(node, ast.UnaryOp) and type(node.op) in _UNARY:
        return _is_numeric(node.operand)
    if isinstance(node, ast.BinOp) and type(node.op) in _BINARY:
        return _is_numeric(node.left) and _is_numeric(node.right)
    return False


# LLM: 对 _is_numeric 判定通过的表达式求值；不支持的节点返回 None（防御，正常扫描不会走到）。纯函数。
# 函数用途: 算出常数定义右边的实际数值，写进目录的 value 字段。
def _eval_numeric(node: ast.AST) -> int | float | None:
    if isinstance(node, ast.Constant):
        return node.value
    if isinstance(node, ast.UnaryOp):
        return _UNARY[type(node.op)](_eval_numeric(node.operand))
    if isinstance(node, ast.BinOp):
        left, right = _eval_numeric(node.left), _eval_numeric(node.right)
        if left is None or right is None:
            return None
        return _BINARY[type(node.op)](left, right)
    return None


# LLM: 协议类排除规则集中在这里，守卫测试用样例钉住（HTTP_STATUS_OK 不收、SCHEMA_VERSION 不收、EVENT_READY 不收）。
#   名字含版本/状态/事件/schema/协议/码字样的，或以 _TYPE 结尾的，都算协议身份不是可调数值。
# 函数用途: 判断一个常数名是否属于协议类（不收进目录）。
def _is_protocol_constant(name: str) -> bool:
    upper = name.upper()
    return any(marker in upper for marker in _PROTOCOL_MARKERS) or upper.endswith("_TYPE")


# LLM: 明确合同名字优先取量纲，其余按后缀匹配；未知名字继续为空，不用通用单位掩盖缺失。
#   未注明量纲的普通 BUDGET 仍返回空串；目录只是展示投影，不改变运行时常数或协议排除规则。
# 函数用途: 从常数名后缀推导单位（秒/毫秒/字符/字节/tokens/百分比等）。
def unit_for_name(name: str) -> str:
    stripped = str(name or "").lstrip("_")
    if stripped == "INT64_MAX":
        return "整数"
    if stripped in _UNIT_OVERRIDES:
        return _UNIT_OVERRIDES[stripped]
    for suffix, unit in _UNIT_SUFFIXES:
        if stripped.endswith(suffix):
            return unit
    return ""


# LLM: 按 _CATEGORY_RULES 顺序命中第一条；没命中是“其它”。只读名字，纯展示分类，不影响任何机器判定。
# 函数用途: 给一个常数分展示类别（上限预算/超时/比例阈值/重试/其它）。
def category_for_name(name: str) -> str:
    upper = str(name or "").upper()
    for category, markers in _CATEGORY_RULES:
        if any(marker in upper for marker in markers):
            return category
    return "其它"


# LLM: 只取紧挨着定义上方的最近一行非空注释；必须含中文字符才算说明（英文 noqa 一类不算）。
#   多行注释块只取最近一行，够“一眼看懂干什么用”之用。纯函数，不解析注释内容。
# 函数用途: 从源码行里取常数上方的中文说明；没有则返回空串。
def _description(lines: list[str], lineno: int) -> str:
    index = lineno - 2
    while index >= 0 and not lines[index].strip():
        index -= 1
    if index < 0:
        return ""
    text = lines[index].strip()
    if text.startswith("#") and _CJK.search(text):
        return text.lstrip("#").strip()
    return ""


# LLM: 只认模块级单目标赋值（NAME = …）和带值的注解赋值（NAME: T = …）；其它语句返回 None。纯函数。
# 函数用途: 取出一条模块级语句赋值的名字与右值，供常数定位/收集共用同一判定。
def _assigned_name(node: ast.stmt) -> tuple[str, ast.expr] | None:
    if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
        return node.targets[0].id, node.value
    if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.value is not None:
        return node.target.id, node.value
    return None


# LLM: 目录只收全大写、非协议类、右值可静态求出数值的模块级常数；与 _module_entries 同一判定。纯函数。
# 函数用途: 判断一个模块级赋值是否属于常数目录收录范围。
def _is_catalog_constant(target: str, value: ast.expr) -> bool:
    return bool(_NAME.match(target)) and not _is_protocol_constant(target) and _is_numeric(value)


# LLM: 收集一个源码文件里所有合格的模块级数值常数（全大写、非协议类、数字字面量或简单算术），
#   每个条目带名字、相对路径、计算值、单位、类别、上方中文说明。不存行号：目录唯一失效时机是常数
#   增删、改名、改值、改说明或改单位/类别，源码里插入空行/换行这类行号漂移不应当让目录过期（行号由
#   查看入口在运行时按名字定位）。注释行取同一份源文件的行数组。单个文件读不出来或语法错误时跳过。
# 函数用途: 把一个 .py 文件变成常数目录条目列表。
def _module_entries(root: Path, path: Path) -> list[dict]:
    try:
        source = path.read_text(encoding="utf-8")
    except OSError:
        return []
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return []
    lines = source.splitlines()
    relative = str(path.relative_to(root).as_posix())
    entries: list[dict] = []
    for node in tree.body:
        assigned = _assigned_name(node)
        if assigned is None or not _is_catalog_constant(*assigned):
            continue
        target, value = assigned
        entries.append({
            "name": target,
            "file": relative,
            "value": _eval_numeric(value),
            "unit": unit_for_name(target),
            "category": category_for_name(target),
            "description": _description(lines, node.lineno),
        })
    return entries


# LLM: 全量扫描产品代码（agent 与 cli），按文件路径+名字排序输出稳定列表；不 import 任何产品模块。
#   每次调用都是全新扫描，不缓存，保证 --check 与写文件用同一份结果。不用行号排序：行号不属于目录内容。
# 函数用途: 生成完整的常数目录条目列表。
def build_catalog(root: Path | None = None) -> list[dict]:
    base = Path(root) if root is not None else _ROOT
    entries: list[dict] = []
    for package in _SCANNED:
        for path in sorted((base / "agent_py_agent" / package).rglob("*.py")):
            entries.extend(_module_entries(base, path))
    entries.sort(key=lambda entry: (entry["file"], entry["name"]))
    return entries


# LLM: --check 的核心：重扫源码与随包 JSON 的 constants 逐项比较（忽略元数据字段），返回差异描述列表；
#   空列表表示一致。目录文件缺失、JSON 损坏都算差异。守卫测试直接调它，不依赖子进程。
# 函数用途: 检查随包常数目录是否与当前源码一致，不一致时给出可读差异。
def check_catalog(root: Path | None = None, catalog_path: Path | None = None) -> list[str]:
    entries = build_catalog(root)
    output = Path(catalog_path) if catalog_path is not None else _DEFAULT_OUTPUT
    if not output.is_file():
        return [f"常数目录文件不存在：{output}"]
    try:
        current = json.loads(output.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return [f"常数目录文件读不了：{output}（{exc}）"]
    stored = current.get("constants")
    if not isinstance(stored, list):
        return [f"常数目录缺少 constants 列表：{output}"]
    if stored != entries:
        return [f"常数目录与源码不一致：目录 {len(stored)} 项，源码扫描 {len(entries)} 项（目录过期，请重新生成）"]
    return []


# LLM: 默认或--write显式生成；--check只读校验，两种显式动作互斥；--root/--output可换路径，原扫描/求值规则不变。
# 函数用途: 命令行生成或校验常数目录。
def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="生成或校验模块级数值常数目录（参数中心 P10）")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--check", action="store_true", help="只校验目录与源码是否一致，不写文件")
    mode.add_argument("--write", action="store_true", help="显式生成目录（与默认动作一致）")
    parser.add_argument("--root", default=None, help="项目根目录（默认当前仓库根）")
    parser.add_argument("--output", default=None, help="输出 JSON 路径（默认随包 config/constants_catalog.json）")
    args = parser.parse_args(argv)
    root = Path(args.root).resolve() if args.root else _ROOT
    output = Path(args.output) if args.output else (root / "agent_py_agent" / "config" / "constants_catalog.json")
    if args.check:
        differences = check_catalog(root, output)
        if not differences:
            print(f"常数目录与源码一致（{len(build_catalog(root))} 项）。")
            return 0
        for line in differences:
            print(line)
        return 1
    entries = build_catalog(root)
    payload = {
        "schema_version": 1,
        "generated_by": "scripts/build_constants_catalog.py",
        "count": len(entries),
        "constants": entries,
    }
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"已生成常数目录：{output}（{len(entries)} 项）。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())