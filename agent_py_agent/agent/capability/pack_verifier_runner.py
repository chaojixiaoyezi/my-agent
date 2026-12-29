# LLM: 能力包 v2 第 11 条的唯一执行入口：宿主用“已安装、按 sha 钉住、启用时经管理员确认”的包内原版检查程序检查交付物。
#   成员字节只从安装 blob 读（PluginInstallStore.package_bytes 核整包 sha 与描述，read_plugin_member 核成员 sha），工作区副本一律不用；
#   运行只经唯一沙箱入口 AttemptExecutionSandbox：断网、整根只读、只写本次临时目录；沙箱不可用就不跑，记 sandbox_unavailable。
#   结果只认 stdout 的 pack_verifier_result.v1 结构化字段（valid、errors/warnings 的 code），不解释 message，不读模型自述；
#   valid 必须与“errors 为空”一致，退出码只识别超时；stdout 捕获截断、坏编码、读取失败或未EOF先按结构化事实拒绝。
#   关联输入由调用方按包声明解析好再传入，这里只按声明顺序传声明过的参数名；必需输入缺失就不跑，记 verifier_input_unresolved。
#   取消优先于新执行，正在运行的 ToolCancelled 记 cancelled/verifier_cancelled，不解析半截输出；返工/展示由调用方决定。
#   改动同步 test_pack_verifier_runner.py 和 test_pack_verification_cancellation.py。
# 模块用途: 在沙箱里运行能力包声明的检查程序，返回可入账的结构化检查事实。

from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass, field, fields
from pathlib import Path

from ..attempt.sandbox import AttemptExecutionSandbox, AttemptSandboxSpec, SandboxUnavailableError
from ..capability_verification_manifest import (
    TARGET_PLACEHOLDER,
    VerifierDeclaration,
    VerifierInput,
)
from ..capability_verifier_consent import verifier_consent_matches
from ..common.cancellation import ToolCancelled, cancellation_requested
from ..common.nofollow_fs import NoFollowPathError, private_file_digest, resolve_owner_path
from ..plugin_content_activation import PluginContentActivation
from ..plugin_install_store import PluginInstallStore
from ..plugin_installation import PluginInstallationError
from ..plugin_manifest import PluginPackageError
from ..plugin_package import inspect_plugin_package, read_plugin_member
from .pack_verifier_redaction import redact_error_samples

PACK_VERIFIER_RESULT_SCHEMA = "pack_verifier_result.v1"
SUPPORTED_VERIFIER_RUNTIMES = frozenset({"python"})
# 检查程序 stdout 的字节上限；超过即判输出无效，防止异常程序把账本撑大。
MAX_VERIFIER_OUTPUT_BYTES = 1_048_576
# 检查程序成员文件的读取上限（包内脚本通常几十 KB）。
MAX_VERIFIER_MEMBER_BYTES = 4_194_304
# 结果里保留的不同错误/警告码个数上限；超出部分只计入总数。
MAX_VERIFIER_DISTINCT_CODES_COUNT = 64
# 有界摘要里列出的前几条错误码、警告码个数（写工具回执只附这么多）。
MAX_VERIFIER_SUMMARY_CODES_COUNT = 5
# 结果里保留的前几条错误样例（code + 位置）个数；写工具回执的摘要和返工提示都带全这些条（块 8 试点：只带 3 条时模型看不到后面的错误位置）。
MAX_VERIFIER_ERROR_SAMPLES_COUNT = 10
# 错误样例里位置文字的字符上限；位置由检查程序给出，宿主不解释，只截断后转给模型定位。
MAX_VERIFIER_LOCATION_CHARS = 128
# 错误样例里修改提示（hint）的字符上限（3a 2026-10-04 统一合同）：超了截到上限-1 加省略号，总长不超上限。
MAX_VERIFIER_HINT_CHARS = 200
# 双向控制符：可能颠倒显示顺序或伪装文本，转给模型前必须去掉（与换行、控制字符同批清洗）。
_BIDI_CONTROLS = frozenset("\u061c\u200e\u200f\u202a\u202b\u202c\u202d\u202e\u2066\u2067\u2068\u2069")
# 沙箱超时回收后返回的退出码（AttemptExecutionSandbox.run 的 TERM→KILL 约定）。
_SANDBOX_TIMEOUT_EXIT_CODE = 143


# LLM: 请求只带宿主已解析的结构化身份与绝对路径；target 和 inputs 里的文件由调用方按交付物/输入声明挑出。
#   inputs 是声明输入；凭据来源仅由宿主作用域装配，不进入脚本 argv 或公开核验事实。
# 类用途: 描述一次“用某个包的某个检查程序检查某个交付物”的宿主请求。
@dataclass(frozen=True)
class PackVerifierRequest:
    owner: object
    installation: object
    verifier_id: str
    target: Path
    workspace_root: Path
    inputs: tuple[tuple[str, Path], ...] = ()
    host_credential_env_names: frozenset[str] = field(default_factory=frozenset, repr=False)


# LLM: 事实字段是入账唯一来源；status 包含 passed/failed/not_run/error/cancelled，取消不属于质量错误，不得触发返工。
#   计数按 code 聚合且有上限，不保存 message；error_samples 只留前几条错误的 code 和截断后的 location（宿主不解释，只转给模型定位）。
#   inputs 每项记参数名、来源、是否必需、相对路径和 sha256（没找到时为空）。
# 类用途: 保存一次宿主检查的结构化结果，并给出入账事实和有界摘要两种投影。
@dataclass(frozen=True)
class PackVerificationResult:
    verifier_id: str
    package_id: str
    status: str
    reason_code: str = ""
    package_version: str = ""
    package_sha256: str = ""
    member: str = ""
    member_sha256: str = ""
    runtime: str = ""
    target: str = ""
    target_sha256: str = ""
    inputs: tuple[dict, ...] = ()
    valid: bool | None = None
    returncode: int | None = None
    duration_ms: int = 0
    error_counts: dict[str, int] = field(default_factory=dict)
    warning_counts: dict[str, int] = field(default_factory=dict)
    error_samples: tuple[dict, ...] = ()

    # 函数用途: 生成写进运行事件和 channel_delivery 的完整结构化事实。
    def to_fact(self) -> dict:
        fact = {key: (dict(value) if isinstance(value, dict) else value) for key, value in self.__dict__.items()}
        fact["inputs"] = [dict(item) for item in self.inputs]
        fact["error_samples"] = [dict(item) for item in self.error_samples]
        return fact

    # LLM: 只接受本模块 to_fact 写出的形状（宿主自己的账本），未知键忽略；用于收尾复用写后结果，不重跑检查程序。
    # 函数用途: 从入账事实恢复检查结果。
    @classmethod
    def from_fact(cls, fact: dict) -> PackVerificationResult:
        names = {item.name for item in fields(cls)}
        values = {key: value for key, value in fact.items() if key in names}
        values["inputs"] = tuple(dict(item) for item in values.get("inputs", ()))
        values["error_samples"] = tuple(dict(item) for item in values.get("error_samples", ()))
        return cls(**values)

    # LLM: 只给通过/失败、错误与警告总数、前几条错误码和警告码、结果里保存的全部错误样例（最多 MAX_VERIFIER_ERROR_SAMPLES_COUNT 条）；
    #   错误总数多于样例条数时 error_samples_truncated=True，让模型知道还有没列出的错误。不含 message，供写工具回执附带。
    # 函数用途: 生成有界的检查摘要。
    def summary(self) -> dict:
        error_count = sum(self.error_counts.values())
        return {"verifier_id": self.verifier_id, "status": self.status, "reason_code": self.reason_code,
                "valid": self.valid, "error_count": error_count,
                "warning_count": sum(self.warning_counts.values()),
                "error_codes": _top_codes(self.error_counts), "warning_codes": _top_codes(self.warning_counts),
                "error_samples": [dict(item) for item in self.error_samples],
                "error_samples_truncated": error_count > len(self.error_samples), "target": self.target}


# 函数用途: 按出现次数取前几个 code（次数相同按名字排）。
def _top_codes(counts: dict[str, int]) -> list[str]:
    return sorted(counts, key=lambda code: (-counts[code], code))[:MAX_VERIFIER_SUMMARY_CODES_COUNT]


# LLM: 已取消零执行；运行中共用 ToolCancelled 转 cancelled/verifier_cancelled；不把半截 stdout 当检查结论，不退回无沙箱。
# 函数用途: 按宿主请求核对同意与原件、运行检查并记录正常/失败/取消事实。
def run_pack_verifier(request: PackVerifierRequest) -> PackVerificationResult:
    if cancellation_requested():
        return cancelled_pack_verifier(request)
    entry = request.installation
    manifest = entry.manifest
    base = {"verifier_id": request.verifier_id, "package_id": manifest.plugin_id,
            "package_version": manifest.version, "package_sha256": entry.package_sha256}
    verifier = _declared_verifier(manifest, request.verifier_id)
    if verifier is None:
        return PackVerificationResult(**base, status="error", reason_code="verifier_not_declared")
    base.update(member=verifier.member, runtime=verifier.runtime,
                target=_relative(request.target, request.workspace_root))
    refusal = _refusal_reason(entry, verifier)
    if refusal:
        return PackVerificationResult(**base, status="not_run", reason_code=refusal)
    try:
        base.update(inputs=tuple(_input_fact(item, path, request.workspace_root)
                                 for item, path in _provided_inputs(verifier, request)))
    except NoFollowPathError:
        return PackVerificationResult(**base, status="not_run", reason_code="verifier_input_unresolved")
    if any(item["required"] and not item["path"] for item in base["inputs"]):
        return PackVerificationResult(**base, status="not_run", reason_code="verifier_input_unresolved")
    if not request.target.is_file():
        return PackVerificationResult(**base, status="error", reason_code="target_missing")
    try:
        member_bytes = _pinned_member(request, verifier)
    except (PluginInstallationError, PluginPackageError, ValueError):
        return PackVerificationResult(**base, status="error", reason_code="verifier_member_mismatch")
    try:
        base.update(member_sha256=hashlib.sha256(member_bytes).hexdigest(), target_sha256=_file_sha256(request.target))
    except NoFollowPathError:
        return PackVerificationResult(**base, status="error", reason_code="target_unreadable")
    started = time.monotonic()
    try:
        outcome = _sandboxed_run(request, verifier, member_bytes)
    except ToolCancelled:
        return PackVerificationResult(**base, status="cancelled", reason_code="verifier_cancelled",
                                      duration_ms=int((time.monotonic() - started) * 1000))
    result = _run_result(outcome, verifier, base)
    # location 是检查程序写的任意文字，转给模型前把宿主路径脱敏（9b 复审 F4）
    return redact_error_samples(result, request, outcome[2]) if outcome is not None else result


# LLM: 用已声明的包/检查程序和目标身份写未运行的取消事实，不读 blob、不建临时目录、不做沙箱探测。
# 函数用途: 为取消后剩余目标生成 cancelled 账本结果，和运行中取消共用原因码。
def cancelled_pack_verifier(request: PackVerifierRequest) -> PackVerificationResult:
    entry = request.installation
    verifier = _declared_verifier(entry.manifest, request.verifier_id)
    return PackVerificationResult(request.verifier_id, entry.manifest.plugin_id, "cancelled", "verifier_cancelled",
                                  package_version=entry.manifest.version, package_sha256=entry.package_sha256,
                                  member=getattr(verifier, "member", ""), runtime=getattr(verifier, "runtime", ""),
                                  target=_relative(request.target, request.workspace_root))


# LLM: 只有已激活的内容代次、且同意摘要覆盖当前声明，才允许宿主运行包内代码；运行方式不认识的不跑（开放世界：不拒绝安装）。
# 函数用途: 返回不能运行的结构化原因，可以运行时返回空串。
def _refusal_reason(entry, verifier: VerifierDeclaration) -> str:
    activation = getattr(entry, "activation", None)
    if (not isinstance(activation, PluginContentActivation) or activation.phase != "active"
            or not verifier_consent_matches(entry.manifest, entry.package_sha256, activation.verifier_consent_sha256)):
        return "verifier_consent_missing"
    if verifier.runtime not in SUPPORTED_VERIFIER_RUNTIMES:
        return "unsupported_runtime"
    return ""


# LLM: 整包摘要与描述由 package_bytes 复核，成员摘要由 read_plugin_member 复核；任何不符都抛错，调用方记 verifier_member_mismatch。
# 函数用途: 从安装 blob 读出检查程序成员的原始字节。
def _pinned_member(request: PackVerifierRequest, verifier: VerifierDeclaration) -> bytes:
    data = PluginInstallStore(request.owner).package_bytes(request.installation)
    return read_plugin_member(inspect_plugin_package(data), verifier.member, max_bytes=MAX_VERIFIER_MEMBER_BYTES)


# LLM: 临时目录在宿主自己的临时区，结束即删；沙箱整根只读、只写临时目录、断网；超时按 TERM→KILL 回收。
#   沙箱不可用（含不能断网）时返回 None，一个进程都不起。临时目录路径也一并返回，供 location 脱敏把它换成 <verifier>。
# 函数用途: 把原件写进临时目录，在沙箱里运行，返回进程结果、耗时和本次临时目录。
def _sandboxed_run(request: PackVerifierRequest, verifier: VerifierDeclaration,
                   member_bytes: bytes) -> tuple[subprocess.CompletedProcess, float, str] | None:
    temp = Path(tempfile.mkdtemp(prefix="pack-verifier-"))
    try:
        script = temp / "verifier.py"
        script.write_bytes(member_bytes)
        script.chmod(0o600)
        sandbox = AttemptExecutionSandbox(_sandbox_spec(request, temp))
        try:
            # 先显式确认沙箱可用且能断网，再启动进程；不可用时一个进程都不起
            sandbox.require_ready()
            started = time.monotonic()
            completed = sandbox.run(_argv(script, verifier, request), timeout=float(verifier.timeout_seconds))
        except SandboxUnavailableError:
            return None
        return completed, time.monotonic() - started, str(temp)
    finally:
        shutil.rmtree(temp, ignore_errors=True)


# LLM: 先识别原超时合同；同步capture的stdout截断、非法UTF-8或读取错误均以既有invalid码拒绝，绝不送JSON解析。
#   stderr这些事实不改变stdout判定；正常stdout保持原1MiB校验，缺字段的旧结果兼容，联测捕获/encoding/cancellation。
# 函数用途: 把沙箱运行结果转成检查事实，格式损坏或读取失败的stdout不能被判为通过。
def _run_result(outcome: tuple[subprocess.CompletedProcess, float, str] | None, verifier: VerifierDeclaration,
                base: dict) -> PackVerificationResult:
    if outcome is None:
        return PackVerificationResult(**base, status="not_run", reason_code="sandbox_unavailable")
    completed, elapsed, _ = outcome
    base.update(returncode=completed.returncode, duration_ms=int(elapsed * 1000))
    if completed.returncode == _SANDBOX_TIMEOUT_EXIT_CODE and elapsed >= verifier.timeout_seconds:
        return PackVerificationResult(**base, status="error", reason_code="verifier_timeout")
    capture = getattr(completed, "capture", {}) or {}
    if capture.get("streams_eof", {}).get("stdout") is False:
        return PackVerificationResult(**base, status="error", reason_code="verifier_output_invalid")
    if capture.get("streams_truncated", {}).get("stdout", False):
        return PackVerificationResult(**base, status="error", reason_code="verifier_output_invalid")
    if capture.get("streams_invalid_utf8", {}).get("stdout", False):
        return PackVerificationResult(**base, status="error", reason_code="verifier_output_invalid")
    if capture.get("errors", {}).get("stdout"):
        return PackVerificationResult(**base, status="error", reason_code="verifier_output_invalid")
    return _parsed_result(completed.stdout or "", base)


# LLM: 来源上界由原宿主请求承运，不从包正文或脚本参数读取；不改变原断网与目录权限。
# 函数用途: 生成只读根、私有临时写区和凭据擦洗来源一致的核验沙箱规格。
def _sandbox_spec(request: PackVerifierRequest, temp: Path) -> AttemptSandboxSpec:
    owner_home = Path(getattr(request.owner, "home_dir", request.workspace_root))
    return AttemptSandboxSpec(attempt_view=temp, staging_root=temp, shared_workspace=request.workspace_root,
                              owner_home=owner_home, network_access=False, implicit_attempt_write_roots=False,
                              extra_write_roots=(temp,), read_only_root=True,
                              host_credential_env_names=request.host_credential_env_names)


# LLM: 解释器用宿主自身的 Python（-I -S：不读环境变量、不加 site），参数模板只替换唯一的 {target}，
#   关联输入的参数名只来自包声明，按声明顺序追加，没找到的不传。
# 函数用途: 组装在沙箱里运行检查程序的命令行。
def _argv(script: Path, verifier: VerifierDeclaration, request: PackVerifierRequest) -> list[str]:
    args = [str(request.target) if arg == TARGET_PLACEHOLDER else arg for arg in verifier.args]
    for item, path in _provided_inputs(verifier, request):
        if path is not None:
            args.extend((item.flag, str(path)))
    return [sys.executable, "-I", "-S", str(script), *args]


# LLM: 只遍历包声明的输入；调用方多给的参数名直接忽略，不是普通文件的按没找到处理（返回 None）。
# 函数用途: 把调用方解析好的输入按包声明顺序对齐。
def _provided_inputs(verifier: VerifierDeclaration, request: PackVerifierRequest) -> list[tuple[VerifierInput, Path | None]]:
    provided = dict(request.inputs)
    pairs = []
    for item in verifier.inputs:
        path = provided.get(item.flag)
        pairs.append((item, path if isinstance(path, Path) and path.is_file() else None))
    return pairs


# 函数用途: 生成一条关联输入的入账事实（没找到时路径和摘要为空）。
def _input_fact(item: VerifierInput, path: Path | None, root: Path) -> dict:
    return {"flag": item.flag, "source": item.source, "required": item.required,
            "path": _relative(path, root) if path is not None else "",
            "sha256": _file_sha256(path) if path is not None else ""}


# LLM: 只认 schema 与 valid 布尔，以及 errors/warnings 里每项的字符串 code；valid 必须等于“没有错误”，
#   自相矛盾（声称有效却带错误，或声称无效却没有错误）和格式不对一律 verifier_output_invalid。
# 函数用途: 把检查程序 stdout 解析成结构化检查结果。
def _parsed_result(stdout: str, base: dict) -> PackVerificationResult:
    payload = _json_object(stdout)
    if payload is None or payload.get("schema") != PACK_VERIFIER_RESULT_SCHEMA or type(payload.get("valid")) is not bool:
        return PackVerificationResult(**base, status="error", reason_code="verifier_output_invalid")
    errors, warnings = _code_counts(payload.get("errors", [])), _code_counts(payload.get("warnings", []))
    if errors is None or warnings is None or payload["valid"] != (not errors):
        return PackVerificationResult(**base, status="error", reason_code="verifier_output_invalid")
    return PackVerificationResult(**base, status="passed" if payload["valid"] else "failed", valid=payload["valid"],
                                  error_counts=errors, warning_counts=warnings,
                                  error_samples=_error_samples(payload.get("errors", [])))


# LLM: 只在 _code_counts 已确认合法 code 后调用；原 stdout 已受字节上限约束，先清控制字符但不截断绝对路径。
#   hint 是检查程序给的修改提示（可选、字符串，3a 2026-10-04 统一合同）：只取这一个自由文本字段，别的键一律不转；
#   hint 先清换行/控制符，暂取原 stdout 上限；脱敏后才应用展示字符上限，避免长宿主路径提前吃掉有效位置。
#   两个文本字段不参与状态判定；pack_verifier_redaction 在入账前统一替换路径并限制最终长度。
# 函数用途: 准备前几条错误的位置和提示供统一脱敏，不向模型或账本直接交付未脱敏文本。
def _error_samples(items: list) -> tuple[dict, ...]:
    samples = []
    for item in items[:MAX_VERIFIER_ERROR_SAMPLES_COUNT]:
        location = item.get("location") if isinstance(item.get("location"), str) else ""
        cleaned = "".join(char for char in location if ord(char) >= 32 and ord(char) != 127)
        sample = {"code": item["code"], "location": cleaned}
        hint = _clean_hint(item.get("hint") if isinstance(item.get("hint"), str) else "", max_chars=MAX_VERIFIER_OUTPUT_BYTES)
        if hint:
            sample["hint"] = hint
        samples.append(sample)
    return tuple(samples)


# LLM: hint 与 location 同源（检查程序写的任意文字），转给模型前按统一合同机械清洗：\r\n、\r、\n 和 Unicode 行分隔符
#   （U+2028/U+2029）压空格并去控制符；默认展示上限 MAX_VERIFIER_HINT_CHARS，脱敏准备阶段显式使用 stdout 的既有上限。
#   超限取前 max_chars-1 个加省略号；本入口不代替路径脱敏，也不解释提示内容。
# 函数用途: 把检查程序提示清成有界单行文本；最终交付由脱敏器使用默认展示预算完成。
def _clean_hint(text: str, *, max_chars: int = MAX_VERIFIER_HINT_CHARS) -> str:
    spaced = text
    for newline in ("\r\n", "\r", "\n", "\u2028", "\u2029"):
        spaced = spaced.replace(newline, " ")
    cleaned = "".join(char for char in spaced
                      if not (ord(char) < 32 or 0x7F <= ord(char) <= 0x9F) and char not in _BIDI_CONTROLS)
    return cleaned if len(cleaned) <= max_chars else cleaned[: max_chars - 1] + "…"


# 函数用途: 在字节上限内把 stdout 解析成 JSON 对象，失败返回 None。
def _json_object(stdout: str) -> dict | None:
    if len(stdout.encode("utf-8")) > MAX_VERIFIER_OUTPUT_BYTES:
        return None
    try:
        payload = json.loads(stdout)
    except ValueError:
        return None
    return payload if isinstance(payload, dict) else None


# LLM: 每项必须是带非空字符串 code 的对象；不同 code 个数有上限，超出的计入 "_other"。
# 函数用途: 把错误或警告列表聚合成按 code 计数，格式不对返回 None。
def _code_counts(items: object) -> dict[str, int] | None:
    if not isinstance(items, list):
        return None
    counts: dict[str, int] = {}
    for item in items:
        code = item.get("code") if isinstance(item, dict) else None
        if not isinstance(code, str) or not code or len(code) > 128:
            return None
        key = code if code in counts or len(counts) < MAX_VERIFIER_DISTINCT_CODES_COUNT else "_other"
        counts[key] = counts.get(key, 0) + 1
    return counts


# 函数用途: 按编号找包声明里的检查程序。
def _declared_verifier(manifest, verifier_id: str) -> VerifierDeclaration | None:
    capability = getattr(manifest, "capability", None)
    verification = getattr(capability, "verification", None)
    verifiers = verification.verifiers if verification is not None else ()
    return next((item for item in verifiers if item.id == verifier_id), None)


# 函数用途: 计算文件内容的 sha256。
def _file_sha256(path: Path) -> str:
    return private_file_digest(resolve_owner_path(path))[0]


# 函数用途: 把绝对路径换成工作区相对路径；不在工作区内时只保留文件名，账本不记宿主绝对路径。
def _relative(path: Path, root: Path) -> str:
    try:
        return path.resolve().relative_to(root.resolve()).as_posix()
    except ValueError:
        return path.name
