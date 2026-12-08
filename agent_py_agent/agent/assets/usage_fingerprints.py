# LLM: 纯函数模块；只产出哈希、规范化路径/参数与短标签，绝不保存或打印 heredoc/内联代码正文；
#   读文件内容只经调用方注入的 hash_file 回调（本模块不做 I/O），解析失败一律降级为命令模板而不抛错。
# 模块用途: 把一轮定时执行里的 shell 工具调用归类为固定脚本、内联代码、文档读取或命令模板，并算出稳定指纹。
from __future__ import annotations

import hashlib
import posixpath
import re
import shlex
from collections.abc import Callable

# 视为 shell 命令的工具名（与 assets/turn_extractor._commands 同一口径）。
SHELL_TOOL_NAMES = frozenset({"run_command", "terminal_session"})
_INTERPRETERS = frozenset({
    "bash", "sh", "zsh", "dash", "ksh", "python", "python3", "node", "ruby", "perl", "php", "Rscript",
    "deno", "bun", "tsx", "ts-node",
})
_PYTHON_VERSIONED = re.compile(r"^python\d(?:\.\d+)?$")
_INLINE_FLAGS = frozenset({"-c", "-e", "-E", "--eval", "-p", "--print"})
_VALUE_FLAGS = frozenset({"-W", "-X", "-O0", "--require", "-r", "-I"})
_PREFIX_WORDS = frozenset({"env", "time", "nohup", "exec", "command", "builtin", "nice", "caffeinate"})
_DOC_READERS = frozenset({"cat", "sed", "head", "tail", "less", "more", "bat", "jq", "yq", "nl"})
_DOC_SUFFIXES = (".md", ".json", ".yaml", ".yml", ".txt")
_SCRIPT_SUFFIXES = (".sh", ".bash", ".zsh", ".py", ".js", ".mjs", ".cjs", ".ts", ".rb", ".pl", ".php", ".r")
_SEPARATORS = frozenset({"&&", "||", ";", "|", "&", "|&", ";;", "(", ")"})
_REDIRECT = re.compile(r"^\d*(?:>>?|<<?|>&|<&|&>>?)")
_ENV_ASSIGN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
_HEREDOC = re.compile(r"(?<!<)<<(?!<)(-?)[ \t]*(?:'([^'\n]+)'|\"([^\"\n]+)\"|\\?([A-Za-z_][A-Za-z0-9_.-]*))")
_TS = re.compile(r"\d{4}-?\d{2}-?\d{2}(?:[T _-]?\d{2}:?\d{2}(?::?\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:?\d{2})?)?")
_TMP = re.compile(r"(?:/private)?/tmp/[^\s'\"]*|/var/folders/[^\s'\"]*|(?<![\w/])tmp[._-][A-Za-z0-9._-]+")
_UUID = re.compile(r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b")
_HEXID = re.compile(r"\b(?=[0-9a-fA-F]*\d)[0-9a-fA-F]{8,}\b|\b[A-Za-z]+_[0-9a-fA-F]{12,}\b")
_NUMBER = re.compile(r"(?<![A-Za-z_])\d+(?:\.\d+)?")
_SECRET_FLAG = re.compile(r"(?i)(token|secret|password|passwd|api[_-]?key|auth|cookie|credential)")
_LONG_OPAQUE = re.compile(r"^[A-Za-z0-9+/=_.:-]{24,}$")
_WORD = re.compile(r"^[A-Za-z][A-Za-z0-9_.:-]{0,31}$")


# LLM: 统一的规范化正文：换行归一、去行尾空白、去首尾空行；只用于算哈希，结果不落盘。
# 函数用途: 计算内联代码正文的 sha256，使仅行尾空白/CRLF 不同的正文得到同一哈希。
def body_sha256(body: str) -> str:
    lines = [line.rstrip() for line in str(body).replace("\r\n", "\n").replace("\r", "\n").split("\n")]
    return hashlib.sha256("\n".join(lines).strip("\n").encode("utf-8", "surrogatepass")).hexdigest()


# LLM: 指纹按"种类 + 规范化键"取 sha256；种类前缀保证不同种类同名键不会相撞。
# 函数用途: 生成一个调用的稳定指纹。
def fingerprint_of(kind: str, parts: tuple[str, ...]) -> str:
    return hashlib.sha256("\0".join((kind, *parts)).encode("utf-8", "surrogatepass")).hexdigest()


# LLM: 时间戳、临时目录、UUID/长十六进制编号、数字依次替换为占位符；顺序固定，保证同一命令多轮同指纹。
# 函数用途: 规范化命令模板或脚本参数，去掉每轮都变的部分。
def normalize_template_text(text: str) -> str:
    value = _TS.sub("<ts>", str(text))
    value = _TMP.sub("<tmp>", value)
    value = _UUID.sub("<id>", value)
    value = _HEXID.sub("<id>", value)
    value = _NUMBER.sub("<n>", value)
    return " ".join(value.split())


# LLM: 逐行找 heredoc 起始符（排除 <<<），正文行按出现顺序收集到结束符为止；正文只用于哈希，返回的命令文本不含正文。
#   结束符缺失时把剩余行都当正文（与 shell 行为一致），不抛错。
# 函数用途: 拆出命令中的 heredoc 正文，返回(去掉正文的命令文本, 正文列表)。
def split_heredocs(command: str) -> tuple[str, list[str]]:
    lines = str(command).replace("\r\n", "\n").split("\n")
    kept, bodies, index = [], [], 0
    while index < len(lines):
        line = lines[index]
        kept.append(line)
        index += 1
        for match in _HEREDOC.finditer(line):
            strip_tabs = match.group(1) == "-"
            delimiter = match.group(2) or match.group(3) or match.group(4) or ""
            body = []
            while index < len(lines):
                candidate = lines[index].lstrip("\t") if strip_tabs else lines[index]
                index += 1
                if candidate == delimiter:
                    break
                body.append(lines[index - 1])
            bodies.append("\n".join(body))
    return "\n".join(kept), bodies


# LLM: shlex 先按 posix 规则切词并把 && || ; | 等作为独立记号；引号不配对时退回空白切分，不抛错。
#   以反斜杠续行的物理行先拼接；每个逻辑行再按分隔记号切成命令段。
# 函数用途: 把去掉 heredoc 正文的命令文本切成命令段（每段是记号列表）。
def command_segments(text: str) -> list[list[str]]:
    logical, buffer = [], ""
    for raw in str(text).split("\n"):
        if raw.endswith("\\"):
            buffer += raw[:-1] + " "
            continue
        logical.append(buffer + raw)
        buffer = ""
    if buffer:
        logical.append(buffer)
    segments: list[list[str]] = []
    for line in logical:
        if not line.strip():
            continue
        try:
            lexer = shlex.shlex(line, posix=True, punctuation_chars=True)
            lexer.whitespace_split = True
            tokens = list(lexer)
        except ValueError:
            tokens = line.split()
        current: list[str] = []
        for token in tokens:
            if token in _SEPARATORS:
                if current:
                    segments.append(current)
                current = []
            else:
                current.append(token)
        if current:
            segments.append(current)
    return segments


# LLM: 只剥离前缀词、环境变量赋值与 timeout 时长，返回(真正的程序记号列表, 是否含环境赋值)；不改原记号。
# 函数用途: 找到一段命令里真正执行的程序及其参数。
def _strip_prefixes(tokens: list[str]) -> list[str]:
    index = 0
    while index < len(tokens):
        token = tokens[index]
        name = posixpath.basename(token)
        if _ENV_ASSIGN.match(token):
            index += 1
        elif name in _PREFIX_WORDS:
            index += 1
            while index < len(tokens) and tokens[index].startswith("-"):
                index += 1
        elif name in {"timeout", "gtimeout"}:
            index += 1
            while index < len(tokens) and (tokens[index].startswith("-") or _NUMBER.fullmatch(tokens[index].rstrip("smhd"))):
                index += 1
        else:
            break
    return tokens[index:]


# LLM: 解释器名按 basename 判定，带版本号的 python3.x 也算；不认绝对路径之外的别名。
# 函数用途: 判断记号是否是脚本解释器。
def _is_interpreter(token: str) -> bool:
    name = posixpath.basename(token)
    return name in _INTERPRETERS or bool(_PYTHON_VERSIONED.match(name))


# LLM: 带斜杠的相对/绝对路径或 ./ 开头才算固定路径；裸文件名走 PATH 查找，视为命令模板。
# 函数用途: 判断程序记号本身是不是一个直接执行的脚本路径。
def _is_path_token(token: str) -> bool:
    return "/" in token and not token.startswith(("-", "$", "<", ">")) and "=" not in token


# LLM: 参数截在第一个重定向记号之前；疑似凭据的 flag 值与长不透明串一律替换为占位符，再做模板规范化，上限 200 字。
# 函数用途: 生成可保存的规范化参数串，不保留凭据或一次性编号。
def normalize_args(tokens: list[str]) -> str:
    safe, mask_next = [], False
    for position, token in enumerate(tokens):
        following = tokens[position + 1] if position + 1 < len(tokens) else ""
        if _REDIRECT.match(token) or (token.isdigit() and following[:1] in {">", "<"}):
            break
        if mask_next:
            safe.append("<redacted>")
            mask_next = False
            continue
        if token.startswith("-") and _SECRET_FLAG.search(token):
            if "=" in token:
                safe.append(token.split("=", 1)[0] + "=<redacted>")
            else:
                safe.append(token)
                mask_next = True
            continue
        if _ENV_ASSIGN.match(token) and _SECRET_FLAG.search(token.split("=", 1)[0]):
            safe.append(token.split("=", 1)[0] + "=<redacted>")
            continue
        safe.append("<opaque>" if _LONG_OPAQUE.match(token) and not _is_path_token(token) else token)
    return normalize_template_text(" ".join(safe))[:200]


# LLM: cwd 只来自同一调用里显式的 cd 或调用参数；相对路径按 posix 规则拼接，不访问文件系统、不展开 ~ 之外的变量。
# 函数用途: 把脚本/文档路径解析成(用于记录的规范化路径, 可读文件的绝对路径或空串)。
def resolve_path(token: str, cwd: str, workspace_root: str) -> tuple[str, str]:
    raw = token
    if raw.startswith("~/"):
        return posixpath.normpath(raw), ""
    absolute = posixpath.normpath(raw) if raw.startswith("/") else (
        posixpath.normpath(posixpath.join(cwd, raw)) if cwd.startswith("/") else "")
    shown = absolute or posixpath.normpath(posixpath.join(cwd, raw) if cwd else raw)
    root = workspace_root.rstrip("/")
    if root and absolute and (absolute == root or absolute.startswith(root + "/")):
        shown = posixpath.relpath(absolute, root)
    return shown, absolute


# LLM: 程序记号后跳过开关（-W/-X 等取值开关多跳一个），-c/-e 返回内联代码、-m 返回模块、"-" 返回读 stdin。
# 函数用途: 解析解释器调用，返回(种类, 值, 余下参数)；种类为 script/inline/module/stdin/none。
def _interpreter_target(tokens: list[str]) -> tuple[str, str, list[str]]:
    index = 1
    while index < len(tokens):
        token = tokens[index]
        if token in _INLINE_FLAGS:
            return ("inline", tokens[index + 1], tokens[index + 2:]) if index + 1 < len(tokens) else ("none", "", [])
        if token == "-m":
            return ("module", tokens[index + 1] if index + 1 < len(tokens) else "", tokens[index + 2:])
        if token == "-":
            return "stdin", "", tokens[index + 1:]
        if token in _VALUE_FLAGS:
            index += 2
            continue
        if token.startswith("-"):
            index += 1
            continue
        if _REDIRECT.match(token):
            return "stdin", "", []
        return "script", token, tokens[index + 1:]
    return "stdin", "", []


# LLM: 段级判定只看结构化记号：cd 改工作目录；解释器+路径或直接执行的路径是脚本；-c/-e 是内联代码；
#   cat/sed/head/tail/less 读 .md/.json/.yaml/.txt 是文档读取；其余是模板。返回 None 表示该段只是 cd。
# 函数用途: 判定一个命令段的种类与目标。
def _classify_segment(tokens: list[str], state: dict) -> dict | None:
    tokens = _strip_prefixes(tokens)
    if not tokens:
        return None
    program = tokens[0]
    name = posixpath.basename(program)
    if name == "cd":
        target = tokens[1] if len(tokens) > 1 else ""
        if target and not target.startswith(("-", "$", "~")):
            state["cwd"] = posixpath.normpath(target if target.startswith("/") or not state["cwd"]
                                              else posixpath.join(state["cwd"], target))
        return None
    if name in {"source", "."} and len(tokens) > 1:
        return {"kind": "script", "target": tokens[1], "args": tokens[2:], "program": name}
    if _is_interpreter(program):
        kind, value, rest = _interpreter_target(tokens)
        if kind == "script":
            return {"kind": "script", "target": value, "args": rest, "program": name}
        if kind == "inline":
            return {"kind": "heredoc", "body": value, "program": name}
        if kind == "stdin":
            return {"kind": "stdin", "program": name}
        return {"kind": "template", "program": name}
    if _is_path_token(program):
        return {"kind": "script", "target": program, "args": tokens[1:], "program": ""}
    if name in _DOC_READERS:
        for token in tokens[1:]:
            if not token.startswith("-") and token.lower().endswith(_DOC_SUFFIXES) and not _REDIRECT.match(token):
                return {"kind": "doc_read", "target": token, "program": name}
    return {"kind": "template", "program": name}


# LLM: 标签只取程序名与一个纯单词子命令（如 git status），不含路径、参数值或正文，可安全展示。
# 函数用途: 生成模板指纹的短标签。
def _template_label(segments: list[list[str]]) -> str:
    for tokens in segments:
        stripped = _strip_prefixes(tokens)
        if not stripped or posixpath.basename(stripped[0]) == "cd":
            continue
        label = posixpath.basename(stripped[0])[:32]
        if len(stripped) > 1 and _WORD.match(stripped[1]) and not stripped[1].startswith("-"):
            label += " " + stripped[1]
        return label
    return "shell"


# LLM: 一次调用只有一个主种类（固定脚本 > 内联代码 > 文档读取 > 模板），用于命令构成占比；
#   同一调用里出现的其它脚本路径额外记为 script 调用，供同轮重试与候选统计使用。
#   hash_file(绝对路径) 由调用方提供并负责缓存/上限；缺失或不可读返回空串。正文永不出现在返回值里。
# 函数用途: 把一次 shell 工具调用解析成有序的调用记录列表（第一条是主记录）。
def classify_shell_call(command: str, *, cwd: str = "", workspace_root: str = "",
                        hash_file: Callable[[str], str] | None = None) -> list[dict]:
    text, heredocs = split_heredocs(command)
    segments = command_segments(text)
    state = {"cwd": posixpath.normpath(cwd) if cwd else ""}
    scripts, inline, docs, stdin_programs = [], [], [], []
    for tokens in segments:
        found = _classify_segment(tokens, state)
        if found is None:
            continue
        if found["kind"] == "script":
            shown, absolute = resolve_path(found["target"], state["cwd"], workspace_root)
            scripts.append((shown, absolute, normalize_args(found["args"])))
        elif found["kind"] == "heredoc":
            inline.append((found["program"], body_sha256(found["body"])))
        elif found["kind"] == "doc_read":
            docs.append(resolve_path(found["target"], state["cwd"], workspace_root))
        elif found["kind"] == "stdin":
            stdin_programs.append(found["program"])
    inline.extend(((stdin_programs[0] if stdin_programs else "shell"), body_sha256(body)) for body in heredocs)
    digest = hash_file or (lambda _path: "")
    records: list[dict] = []
    for shown, absolute, args in scripts:
        sha = digest(absolute) if absolute else ""
        records.append({"kind": "script", "fingerprint": fingerprint_of("script", (shown, sha)), "path": shown,
                        "content_sha256": sha, "args": args, "label": posixpath.basename(shown)[:64]})
    if not records and inline:
        program, sha = inline[0]
        records.append({"kind": "heredoc", "fingerprint": fingerprint_of("heredoc", (sha,)), "path": "",
                        "content_sha256": sha, "args": "", "label": f"{program} inline"[:64]})
    if not records and docs:
        shown, absolute = docs[0]
        sha = digest(absolute) if absolute else ""
        records.append({"kind": "doc_read", "fingerprint": fingerprint_of("doc_read", (shown, sha)), "path": shown,
                        "content_sha256": sha, "args": "", "label": posixpath.basename(shown)[:64]})
    if not records:
        template = normalize_template_text(text)
        records.append({"kind": "template", "fingerprint": fingerprint_of("template", (template,)), "path": "",
                        "content_sha256": "", "args": "", "label": _template_label(segments)})
    return records


# LLM: 命令构成三类只按主记录：script→fixed_script，heredoc→adhoc_inline，其余(doc_read/template)→template。
# 函数用途: 把主记录种类映射到监控健康指标 command_mix 的桶名。
def command_mix_bucket(kind: str) -> str:
    return {"script": "fixed_script", "heredoc": "adhoc_inline"}.get(kind, "template")
