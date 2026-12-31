# LLM: 路径裁决只有这一份实现；每个策略在构造时冻结宿主根，远端推送配置/防重放账本及MFA/SSO认证库均沿宿主凭据与配置保护，跨进程运输和Darwin投影不得减弱原拒绝。
# 模块用途: 判断Owner/工作根及宿主管理、配置、远端推送与认证秘密路径的访问边界，不读取文件正文。

from __future__ import annotations

import json
import logging
import math
import os
import platform
import re
import stat
import sys
import time
import unicodedata

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows
    fcntl = None
from collections import Counter
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field, fields, is_dataclass, replace
from functools import cached_property
from hashlib import sha256
from itertools import chain, count
from pathlib import Path
from threading import Lock
from typing import ClassVar, Literal
from urllib.parse import urlsplit

PATH_ACCESS_MODE_NORMAL = "normal"
PATH_ACCESS_MODE_FULL = "full"
DEFAULT_PATH_ACCESS_MODE = PATH_ACCESS_MODE_NORMAL
DEFAULT_DANGEROUS_PATH_ROOTS = (
    "/etc",
    "/private/etc",
    "/System",
    "/bin",
    "/sbin",
    "/usr/bin",
    "/usr/sbin",
    "/var/db",
    "/var/root",
    "/root",
    "~/.ssh",
    "~/.gnupg",
    "~/.aws",
    "~/.kube",
    "~/.docker",
)
_VALID_MODES = frozenset((PATH_ACCESS_MODE_NORMAL, PATH_ACCESS_MODE_FULL))
_PROTECTION_FD_SUPPORTED = (
    os.open in os.supports_dir_fd and os.stat in os.supports_dir_fd and os.stat in os.supports_follow_symlinks
)
# 一次运行的读取范围只有这三种，与 PathAccessPolicy.check 的判定顺序一一对应：先看 owner 墙，再看 full，最后是 normal。
# 常量用途: 给“按调用方实际路径范围渲染工具说明”这类展示用；它们是宿主策略的归类，不是授权本身。
PATH_SCOPE_OWNER_WALL = "owner_wall"
PATH_SCOPE_FULL = "full"
PATH_SCOPE_NORMAL = "normal"
# 这两类运行（子代理与控制面）受 SubAgentManager 的 owner 墙约束，即使父代理是管理员 Full Access。
_CHILD_CONTEXT_SCOPES = frozenset({"task_local", "control_plane"})

# 文件系统根级目录是操作系统本体而不是"工作目录"：管理员即使 full-access 也不把它自动
# 继承给子代理或当成工具执行根。这是写死的少量常量，不是可扩张的名单，也不做任何危险判断；
# 判据只看归一化后的真实路径，不读模型文字。
# 常量用途: 列出不得作为可继承工作根自动下发的根级目录。
UNINHERITABLE_ROOT_DIRS = ("/", "/System", "/usr", "/bin", "/sbin", "/private/etc", "/etc")

# H2（2026-10-01）宿主托管存储的唯一声明：owner home 里内容只由宿主组件按生命周期读写的目录（相对 owner home 的路径片段）。
#   data/plugins 是插件安装库（installations.json、packages/ 包库、environments/ 解压环境、data/ 插件私有数据），由安装、启用、停用、
#   换代统一裁决；模型的文件工具和 shell 直接读写会绕过这些裁决（真实复现：run_command 用 unzip 从包库读出已停用、已换代的旧包）。
#   必须与规范布局 user_space.owner_resolver 的 plugins_dir 一致（test_host_managed_store_access 有守卫用例）；新增同类存储只在这里加。
#   本模块被原样打进插件 SDK，所以布局写成路径片段而不是导入 owner_resolver。
# 常量用途: 列出对模型工具不开放的宿主托管存储；私密交互密钥和加密材料与插件同样禁止直接读写，任何权限模式生效。
PRIVATE_INTERACTIONS_OWNER_PARTS: tuple[str, ...] = ("data", "private_interactions")
# Gateway/adapter 的服务队列是整机控制面，可能含多 owner 正文；即使物理放在 main 下，也不是管理员 Agent 的业务资料。
HOST_MANAGED_OWNER_STORE_PARTS: tuple[tuple[str, ...], ...] = (
    ("data", "plugins"), PRIVATE_INTERACTIONS_OWNER_PARTS, ("workspace", "runtime", "services"),
    ("data", "asset_evolution"), ("data", "source_manifests"), ("data", "asset_extractions"),
)
# 只读例外不拆整机服务隐藏根；Shell挂载体积及队列保护保持原声明。
ADMIN_READABLE_SERVICE_LOG_OWNER_PARTS: frozenset[tuple[str, ...]] = frozenset({
    ("workspace", "runtime", "services", "gateway", "gateway.log"),
    ("workspace", "runtime", "services", "gateway", "supervisor.log"),
})

# H3（2026-10-02）宿主配置的唯一声明：改配置只有参数中心（user_config、/settings）和 manage_models（/model）两个权威入口，
#   模型的文件工具和命令直接写这些目录会绕过边界键、修改账本、撤销和模型目录检查（be 复审语义记忆时发现）。读取照常，只拒写。
#   数据根下 config/（用户配置及备份、模型目录、共享模型档案、修改账本、管理员密码）与 system/config/；每个 owner home 的 config/
#   （capability_config.yaml）。必须与 home_layout 的 config_dir、system_config_dir 及 runtime_config_reload.default_capability_config_path
#   一致（test_host_files_access 有守卫用例）。本模块被原样打进插件 SDK，所以写成路径片段。
#   data/feishu-directory 是通知机器人存的全公司姓名和部门（adapter.feishu_directory），模型只能经 notify_people 按姓名找人。
# 常量用途: 列出对模型工具只读的宿主配置目录（分别相对数据根、相对 owner home）。
HOST_CONFIG_HOME_PARTS: tuple[tuple[str, ...], ...] = (
    ("config",),
    ("system", "config"),
    ("remote_push",),
    ("local_users_auth",),
    ("data", "feishu-directory"),
)
HOST_CONFIG_OWNER_PARTS: tuple[tuple[str, ...], ...] = (("config",),)

# H3 宿主运行状态（3a 2026-10-02 扩项，A 类“绝对只读”的唯一声明）：owner home 里只由宿主写的权威账本、控制面和派生数据，模型的
#   文件工具与命令在任何模式下都只能读、不能写（按路径拒写，不管存不存在；不可被任何允许根穿透）。来源：9b 的家目录盘点
#   （~/.my-agent/decision-evidence/owner-home-host-files-inventory-a9c2b691f/）与原 tool_runtime_ledger 控制面清单中的绝对项
#   （已从那里删掉，每条路径只在一处）。可被本任务工作目录穿透的任务树根（runs/、tasks/）不在这里，见
#   agent_core.tool_runtime_ledger._attach_owner_control_write_guards（B 类）。owner 根的 data/ 整个归 A 类（3a 2026-10-02 定）：
#   那里全是宿主状态（调度、决策、上下文校准、skill 提案与学习、产物备份、核验证据库、维护标记，data/plugins 另是 H2 宿主托管
#   存储），宿主以后还会往里加新东西；逐个列子目录是封闭清单，新目录默认没保护，违反“开放世界不靠写死清单”。模型确实该写的
#   路径只能作为显式例外列出（写明原因和用例），目前没有。agents/（旧子代理运行状态与派工报告；现在子代理工作区在
#   <任务根>/work/agents/ 下）不是任务树，归 A 类。注意：能力包核验记录在 <任务根>/data/，不是 owner 根的 data/。宿主自己的写入
#   （记忆工具、Curator、策略服务、维护、runtime 仓库）在宿主进程里，不经过模型工具，不受影响。
#   - 文件：权限、配额、保留、记忆、skill、工具策略，审计流水，记忆操作流水与候选；每个文件旁的 .lock 一并保护（抢锁会卡住宿主写入）。
#   - 目录：能力申请、临时授权、Compact、日志、审计、会话与事件库（workspace/runtime）、Curator 事务、记忆归档、缓存、回收站、
#     owner 级正式 skill（skills/ 与家目录根的 .agents/skills/；项目工作区里的 skills 不在 owner home 下，不受影响）。
#   - SQLite 库连 -wal/-shm/-journal 伴随文件一起保护：runtime.db（runtime_db.schema.RUNTIME_DB_FILENAME）。
# 常量用途: 列出 owner home 里对模型工具只读的宿主运行状态（文件、目录、SQLite 库）。
HOST_STATE_OWNER_FILES: tuple[tuple[str, ...], ...] = (
    ("permissions.json",), ("quota.json",), ("retention.json",), ("memory_policy.json",), ("skill_policy.json",),
    ("tool_policy.json",), ("owner_status.json",), ("audit_log.jsonl",), ("memory", "ops.jsonl"), ("memory", "candidates.jsonl"),
    # 治理基线只能由宿主更新；governance_policy.json和governance_reviews已分别由config/、data/整根保护。
    ("memory", "SOUL_ADMIN_BASE.md"), ("memory", "AGENTS_ADMIN_BASE.md"),
)
HOST_STATE_OWNER_DIRS: tuple[tuple[str, ...], ...] = (
    ("capability_requests",), ("temporary_grants",), ("compact",), ("logs",), ("audit",), ("workspace", "runtime"),
    ("data",), ("agents",),
    # 共享用量来源投影及写前intent；规范workspace/runtime已整根保护，旧会话根补同一物理家族。
    ("conversations", ".model_usage_sources"), ("sessions", ".model_usage_sources"),
    ("sessions", "conversations", ".model_usage_sources"),
    ("memory", "curator"), ("memory", "candidates.jsonl.records"), ("memory_archive",), ("cache",), ("trash",), ("skills",), (".agents", "skills"),
)
HOST_STATE_OWNER_SQLITE: tuple[str, ...] = ("runtime.db",)
SQLITE_SIDECAR_SUFFIXES: tuple[str, ...] = ("-wal", "-shm", "-journal")
HOST_STATE_LOCK_SUFFIX = ".lock"
# H2/H3 宿主托管文件的拒绝码：写边界（tooling/write_boundary）拒在这些码上时原码上报给模型，不再换成通用 WRITE_FORBIDDEN
#   （9b 二审建议，3a 定），模型能按码看到该改用哪个宿主工具（错误合同里的 recovery_hint）。
# 常量用途: 列出要原码透传的宿主托管文件拒绝码。
HOST_FILE_DENIAL_CODES: frozenset[str] = frozenset({
    "PATH_HOST_MANAGED_STORE_BLOCKED", "PATH_HOST_CONFIG_WRITE_BLOCKED", "PATH_HOST_STATE_WRITE_BLOCKED",
    "PATH_HOST_CREDENTIAL_BLOCKED", "PERSONA_WRITE_REQUIRES_TOOL", "PATH_AGENTS_SOURCE_PROTECTION_INVALID",
})
# H3：宿主给沙箱里跑的模型命令设的环境标记，值 "1" 表示这个进程在宿主命令沙箱里、宿主状态只读（任何模式）。只由
#   tooling/shell._subprocess_text_env 设（不进沙箱的宿主命令会去掉它）；my-agent CLI 按它把启动时的权限类失败换成结构化错误码
#   （cli/host_state_guard）。
# 常量用途: 命令沙箱里“宿主状态只读”的环境变量名。
HOST_STATE_READ_ONLY_ENV = "MY_AGENT_HOST_STATE_READ_ONLY"

# H3 任务内的宿主托管位置（ae 能力包块 4）：相对规范任务根的路径片段，模型工具只读。规范任务根与
#   conversation.workspace_paths.canonical_task_root 一致：owner home 下 runs/<日期>/<键>、tasks/<日期>/<名>、audits/<编号>
#   （守卫用例在 test_host_files_access）。data/pack_verification 是能力包核验的原件清单与核验账本。
# 常量用途: 列出规范任务根的布局与任务里对模型工具只读的宿主托管位置。
TASK_ROOT_LAYOUT: tuple[tuple[str, int], ...] = (("runs", 2), ("tasks", 2), ("audits", 1))
HOST_STATE_TASK_PARTS: tuple[tuple[str, ...], ...] = (("data", "pack_verification"),)
# 常量用途: POSIX ERE 的元字符，路径拼进正则前逐个转义（host_readonly_patterns）。
_ERE_SPECIAL = frozenset(".^$*+?()[]{}|\\")

# H3 凭据（3a 定）：宿主配置里存放密钥的位置，文件工具连读也拒；命令只拒写不拒读（读取不在 H3 范围，命令能读到凭据是已知边界）。相对数据根。
#   用户配置的文件名由部署决定（Gateway --config），所以按“数据根 config/ 下名字里有 yaml/yml 段的文件”认，备份
#   desktop.yaml.bak-* 一并算上；数据根里 owner home 之外任何一层叫 secrets 的目录也按密钥目录处理。
# 常量用途: 列出对模型文件工具不可读的宿主凭据位置。
HOST_CREDENTIAL_HOME_PARTS: tuple[tuple[str, ...], ...] = (
    ("local_users_auth",),
    ("data", "feishu-directory"),
    ("config", "admin-password.json"),
    ("config", "shared-model-profiles.json"),
    ("config", "model-profiles"),
)
HOST_CONFIG_YAML_SEGMENTS = frozenset({"yaml", "yml"})
HOST_SECRET_DIR_NAME = "secrets"

# 选项1-B 凭据文件名 denylist(抄 长期助手 file_safety):这些每每装 API key/密码,文件工具一律拒。
_CREDENTIAL_FILENAMES = frozenset(
    {
        ".git-credentials",
        "auth.json",
        ".anthropic_oauth.json",
        ".credentials.json",
        ".netrc",
        ".pgpass",
    }
)


# LLM: 按文件名识别.env家族与已知凭据存储文件；.env.example作为公开模板放行，仅用于常规模式兜底。
# 函数用途: 判断给定文件名是否属于需要拦截的敏感凭据文件。
def _is_credential_filename(name: str) -> bool:
    """文件名是否是凭据文件(.env 家族 / 凭据存储)。.env.example 是文档化模板,放行(不含真密钥)。"""
    n = str(name or "").strip().lower()
    if not n or n == ".env.example":
        return False
    if n in _CREDENTIAL_FILENAMES:
        return True
    # .env / .env.local / .env.production …(.env.example 上面已放行)
    return n == ".env" or n.startswith(".env.")


# LLM: 描述来自同一政策声明，新增托管项自动进入目录；本模块仍仅用标准库，兼容 SDK 字节分发。
# 函数用途: 提供 H2/H3/凭据匹配家族的只读目录，不检查存在或读取文件。
def host_path_descriptions() -> tuple[dict[str, object], ...]:
    families = (
        ("managed", "owner", HOST_MANAGED_OWNER_STORE_PARTS),
        ("config", "home", HOST_CONFIG_HOME_PARTS), ("config", "owner", HOST_CONFIG_OWNER_PARTS),
        ("state", "owner", (*HOST_STATE_OWNER_FILES, *HOST_STATE_OWNER_DIRS)),
        ("state", "owner", tuple((name + suffix,) for name in HOST_STATE_OWNER_SQLITE
                                 for suffix in ("", *SQLITE_SIDECAR_SUFFIXES))),
        ("state", "owner", tuple((*parts[:-1], parts[-1] + HOST_STATE_LOCK_SUFFIX) for parts in HOST_STATE_OWNER_FILES)),
        ("state", "task", HOST_STATE_TASK_PARTS), ("credential", "home", HOST_CREDENTIAL_HOME_PARTS),
    )
    paths = tuple({"kind": kind, "base": base, "parts": parts} for kind, base, groups in families for parts in groups)
    matches = ({"kind": "credential", "base": "home", "match": "config/*." + segment + "*"}
               for segment in sorted(HOST_CONFIG_YAML_SEGMENTS))
    return (*paths, *matches, {"kind": "credential", "base": "home", "match": "**/" + HOST_SECRET_DIR_NAME + "/**"})


# 只保留最近一组已解析的危险根。先按本次环境、链接和 home 过滤，再复用相同路径；
# 并发替换只影响命中率，不缓存解析结果或 owner 权限。超长配置不常驻。
_last_dangerous_roots: tuple[Path, ...] = ()


def _share_resolved_roots(roots: tuple[Path, ...]) -> tuple[Path, ...]:
    global _last_dangerous_roots
    previous = _last_dangerous_roots
    if roots == previous and all(str(a) == str(b) for a, b in zip(roots, previous)):
        return previous
    if len(roots) <= len(DEFAULT_DANGEROUS_PATH_ROOTS):
        _last_dangerous_roots = roots
    return roots


# LLM: 结构化决定供宿主和插件共同消费；code 保留原权限分类，不从消息正文推导放行。
# 类用途: 表达路径是否允许以及明确拒绝原因。
@dataclass(frozen=True)
class PathAccessDecision:
    allowed: bool
    code: str = ""
    message: str = ""
    dangerous_root: str = ""


# LLM: 所有根在宿主构造时固定；owner 墙优先于 full，隔离进程应恢复原字段而非调用 from_values 重读环境。
# 类用途: 保存不可变的路径权限，统一核心文件工具和插件读取的裁决。
@dataclass(frozen=True)
class PathAccessPolicy:
    mode: str = DEFAULT_PATH_ACCESS_MODE
    dangerous_roots: tuple[Path, ...] = ()
    # 多用户隔离硬墙(0 层):设了 owner_scope_root = per-user/group agent 时,my-agent 数据目录
    #   只放行自己的 owner home 与 shared/ 公共能力区。其它 owner、identity、system、全局索引、
    #   根级模板和运行数据一律拒绝；即使 path_access_mode=full 也不能跨过租户边界。
    #   不设 = 本地管理员/单租户原行为(整个 .my-agent 豁免)。
    owner_scope_root: Path | None = None
    agent_home_root: Path | None = None
    host_exclusive_roots: tuple[Path, ...] = field(default=(), kw_only=True)
    workspace_roots: tuple[Path, ...] = field(default=(), kw_only=True)
    business_aggregate_roots: tuple[Path, ...] = field(default=(), kw_only=True)
    foreground_admin_full_access: bool = field(default=False, kw_only=True)
    _workspace_warning_emitted: ClassVar[bool] = False
    _workspace_warning_lock: ClassVar = Lock()

    # LLM: 配置读取只在构造处发生；配置切换应重建策略，不原地改变已在执行的调用。agent_home_root 同 from_values：拿得到宿主解析出
    #   的数据根（home_paths.root）就传进来，不传才退回环境变量。
    # 函数用途: 冻结显式工作区及可信 owner 的 workspace；只影响危险根门，不签发 owner 墙外访问权。
    @classmethod
    def from_config(cls, config: object | None, *, agent_home_root: object = None,
                    owner_scope_root: object = None, foreground_admin_full_access: bool = False) -> PathAccessPolicy:
        root = _normalized_root(agent_home_root) if agent_home_root else _my_agent_home_root()
        configured = getattr(config, "workspace_root", "")
        workspaces = [configured] if isinstance(configured, str) else list(configured or ())
        owner = _normalized_root(owner_scope_root) if owner_scope_root else (
            root / "owners" / "local" / "main" if root is not None else None)
        if owner is not None:
            workspaces.append(owner / "workspace")
        policy = cls.from_values(
            mode=getattr(config, "path_access_mode", DEFAULT_PATH_ACCESS_MODE),
            dangerous_roots=getattr(config, "path_dangerous_roots", DEFAULT_DANGEROUS_PATH_ROOTS),
            agent_home_root=root, owner_scope_root=owner_scope_root,
            host_exclusive_roots=retained_host_exclusive_paths(host_exclusive_paths(root, config), root, config=config, foreground_admin_full_access=foreground_admin_full_access) if root is not None else (),
            workspace_roots=workspaces, foreground_admin_full_access=foreground_admin_full_access,
        )
        policy._warn_workspace_under_dangerous_root()
        return policy

    # LLM: 构造时仅记录危险布局告警，不改变权限；进程内锁保护去重标志。
    # 函数用途: 提醒工作区位于危险根下，且每个进程只提醒一次。
    def _warn_workspace_under_dangerous_root(self) -> None:
        """危险根下的工作区启动告警每进程仅一次；并发构造不重复刷日志，不改变权限结论。"""
        with PathAccessPolicy._workspace_warning_lock:
            if PathAccessPolicy._workspace_warning_emitted:
                return
            for workspace in self.workspace_roots:
                for dangerous in self.dangerous_roots:
                    if _is_relative_to(workspace, dangerous):
                        PathAccessPolicy._workspace_warning_emitted = True
                        logging.getLogger(__name__).warning(
                            "PATH_WORKSPACE_UNDER_DANGEROUS_ROOT workspace_root=%s dangerous_root=%s",
                            workspace, dangerous,
                            extra={"code": "PATH_WORKSPACE_UNDER_DANGEROUS_ROOT",
                                   "workspace_root": str(workspace), "dangerous_root": str(dangerous)},
                        )
                        return

    # LLM: 当前用户 home 过滤与数据根豁免必须由宿主计算一次；直接恢复协议字段不得再次应用此环境归一化。
    #   数据根的唯一权威是宿主启动时解析出的结果（home_paths：配置 my_agent_home 优先，其次环境变量），由构造处经
    #   agent_home_root 结构化传入（宿主 owner home 或写边界 canonical_owner_home_root 反推）；传了就不读进程环境变量。
    #   只有没有任何宿主事实时才按 owner 墙反推、再退回 MY_AGENT_HOME。两者不一致时（配置写了固定 home）若只看环境变量，
    #   H2/H3 的宿主文件判定会落到另一个目录上（9b 二审实测 Full Access 写进了 permissions.json 等）。
    # 函数用途: 规范化模式、危险根与工作区，并固定 owner 及数据根事实，工作区列表不能事后变更策略。
    @classmethod
    def from_values(
        cls,
        *,
        mode: object = DEFAULT_PATH_ACCESS_MODE,
        dangerous_roots: Iterable[object] | None = None,
        owner_scope_root: object = None,
        agent_home_root: object = None,
        host_exclusive_roots: Iterable[object] = (),
        workspace_roots: Iterable[object] = (),
        business_aggregate_roots: Iterable[object] = (),
        foreground_admin_full_access: bool = False,
    ) -> PathAccessPolicy:
        memo: dict[str, Path] = {}
        normalized_mode = normalize_path_access_mode(mode)
        scope = _resolve_normalized_root(owner_scope_root, memo) if owner_scope_root else None
        home = _current_user_home() if scope is None else None
        if home is not None:
            memo[str(home)] = home
        roots = _resolve_dangerous_roots(dangerous_roots or DEFAULT_DANGEROUS_PATH_ROOTS, memo)
        # 当前用户 home 的整根放行只属于无 owner scope 的本地管理员：root 部署时否则会误伤
        # /root/my-agent-src。远程 owner 必须保留 /root 等宿主 home 危险根；它自己的数据目录会先经
        # MY_AGENT_HOME + owner_scope_root 窄白名单放行，不能借宿主进程身份读取 /root/secret。
        roots = _share_resolved_roots(tuple(dict.fromkeys(root for root in roots if root != home)))
        data_root = _resolve_normalized_root(agent_home_root, memo) if agent_home_root else None
        if data_root is None:
            data_root = (_data_root_above(scope) if scope else None) or _my_agent_home_root()
        exclusive = tuple(dict.fromkeys(path for value in host_exclusive_roots if (path := _resolve_normalized_root(value, memo)) is not None))
        workspaces = tuple(dict.fromkeys(path for value in workspace_roots if (path := _resolve_normalized_root(value, memo)) is not None))
        return cls(mode=normalized_mode, dangerous_roots=roots, owner_scope_root=scope, agent_home_root=data_root,
                   host_exclusive_roots=exclusive, workspace_roots=workspaces,
                   foreground_admin_full_access=foreground_admin_full_access is True and scope is None,
                   business_aggregate_roots=tuple(dict.fromkeys(root for item in business_aggregate_roots
                       if (root := _aggregate_lexical_root(item)) is not None)))

    # LLM: 宿主托管存储最先拒绝（PATH_HOST_MANAGED_STORE_BLOCKED，H2）；之后 owner 墙强于模式；模式放行后再拒宿主凭据
    #   （PATH_HOST_CREDENTIAL_BLOCKED，H3），所以原有拒绝码不变。只读构造时冻结的根，不受另一个会话或子进程环境影响。
    #   这是读写共用的裁决；写还要再过 check_write / host_write_decision。
    # 函数用途: 解析目标并判断是否位于当前 owner 或管理员允许访问的路径范围，不读取内容。
    def check(self, path: str | Path) -> PathAccessDecision:
        return self._check_target(path)[1]

    def _resolve_target(self, path: str | Path) -> tuple[Path, Path]:
        resolved, verified_parent = _resolve_access_leaf(Path(path).expanduser(), self.agent_home_root)
        return resolved, resolved if verified_parent else _canonical_host_path(resolved, self.agent_home_root)

    def _check_target(self, path: str | Path) -> tuple[Path | None, PathAccessDecision]:
        """保留读门核验的同一目标，写门和墙外授权不再用原拼写重新解析。"""
        try:
            _, resolved = self._resolve_target(path)
        except (OSError, RuntimeError, ValueError):
            return None, PathAccessDecision(False, "PATH_RESOLUTION_FAILED", "路径解析失败，请检查路径是否有效。")
        return resolved, self._read_decision(resolved)

    def _read_decision(self, resolved: Path) -> PathAccessDecision:
        aggregate = self._business_aggregate_store_of(resolved)
        if aggregate is not None:
            return PathAccessDecision(False, "PATH_HOST_MANAGED_STORE_BLOCKED",
                "当前业务范围不能用通用文件入口读取宿主跨项目记忆/会话/业务资产原始聚合账；未读取正文。"
                "请用 memory_search(query=...)、remember(action=list) 或 session_search(mode=search, query=...) 按当前结构化范围查询；勿改裸路径绕范围。普通工程文件仍可按原授权读取。", str(aggregate))
        # H2：宿主托管存储（插件安装库、包库）不随 owner 墙、Full Access 或数据根豁免开放，最先判定。
        store = self._host_managed_store_of(resolved)
        if store is not None and not self._foreground_target(resolved):
            return PathAccessDecision(
                False,
                "PATH_HOST_MANAGED_STORE_BLOCKED",
                f"宿主托管存储（插件、私密交互、整机服务队列）不对模型工具开放，请使用对应宿主工具: target={resolved}",
                str(store),
            )
        decision = self._mode_decision(resolved)
        if not decision.allowed:
            return decision
        return self._host_credential_decision(resolved)

    # LLM: H3 写门：先走 check（读写共用的全部拒绝），再拒宿主配置与宿主运行状态。核心写边界（tooling/write_boundary）与插件
    #   写入上下文（workspace_write_context）都调它，两边裁决保持一致；文件工具的 resolve_write_path 因要先过墙外授权根，单独调
    #   host_write_decision。
    # 函数用途: 判断模型工具能否写这个路径。
    def check_write(self, path: str | Path) -> PathAccessDecision:
        resolved, decision = self._check_target(path)
        if resolved is None or not decision.allowed:
            return decision
        return self._host_write_decision(resolved)

    # LLM: H3：只判宿主托管文件（配置：HOST_CONFIG_*；运行状态：HOST_STATE_*），按解析后的真实路径、大小写无关地比较，目标不存在
    #   也判；与宿主配置或 owner 运行状态文件是同一个硬链接时同样拒绝。不读文件内容，硬链接比对只读元数据。数据根未知时放行。
    # 函数用途: 目标是宿主配置时返回 PATH_HOST_CONFIG_WRITE_BLOCKED，是宿主运行状态时返回 PATH_HOST_STATE_WRITE_BLOCKED。
    def host_write_decision(self, path: str | Path) -> PathAccessDecision:
        try:
            _, resolved = self._resolve_target(path)
        except (OSError, RuntimeError, ValueError):
            return PathAccessDecision(False, "PATH_RESOLUTION_FAILED", "路径解析失败，请检查路径是否有效。")
        return self._host_write_decision(resolved)

    def _host_write_decision(self, resolved: Path) -> PathAccessDecision:
        asset = _asset_store_write_decision(resolved, self.agent_home_root, self.owner_scope_root)
        if asset is not None:
            return asset
        if self.agent_home_root is None:
            return PathAccessDecision(True)
        return ((None if self._foreground_target(resolved) and not _foreground_task_record(resolved, self.agent_home_root) else _host_write_block(resolved, self.agent_home_root))
                or _persona_write_decision(resolved, self.agent_home_root, self.owner_scope_root)
                or PathAccessDecision(True))

    def _foreground_target(self, resolved: Path) -> bool:
        if self.foreground_admin_full_access is not True or self.agent_home_root is None:
            return False
        home = owner_home_containing(resolved, self.agent_home_root)
        return home is None or home == self.agent_home_root / "owners" / "local" / "main"

    # 凭据只在模式已放行之后才拒，保留 owner 墙和危险根的拒绝码优先级。
    def _host_credential_decision(self, resolved: Path) -> PathAccessDecision:
        for source in self.host_exclusive_roots:
            if _host_source_contains(resolved, source):
                return PathAccessDecision(False, "PATH_HOST_CREDENTIAL_BLOCKED", "宿主专有配置来源不对工作视图开放。", str(source))
        secret = _host_credential(resolved, self.agent_home_root) if self.agent_home_root else None
        if secret is None or self._foreground_target(resolved):
            return PathAccessDecision(True)
        return PathAccessDecision(
            False,
            "PATH_HOST_CREDENTIAL_BLOCKED",
            "宿主凭据（用户配置、模型档案、管理员密码、密钥目录）不对模型的文件工具开放：看设置用 user_config，"
            f"看模型和服务商用 manage_models（都是脱敏视图）: target={resolved}",
            str(secret),
        )

    # LLM: check 拆出的模式裁决，顺序不变：owner 墙 → full → normal（凭据文件名、数据根豁免、危险根）。
    # 函数用途: 按 owner 墙和路径模式裁决；可信工作区仅跳过危险根，凭据及后续宿主保护保持原顺序。
    def _mode_decision(self, resolved: Path) -> PathAccessDecision:
        # owner 隔离是租户边界，不是普通安全模式。远程 owner 的文件可见面
        # 只有自己 home + shared；不仅是 .my-agent 里的其他目录，宿主其他位置也默认拒绝。
        # 必须先于 full 判定，避免 path_access_mode=full 变成跨租户/跨宿主读权。
        home_root = self.agent_home_root
        if self.owner_scope_root is not None:
            return self._owner_wall_decision(resolved, home_root)
        if self.mode == PATH_ACCESS_MODE_FULL:
            return PathAccessDecision(True)
        # 无 owner wall 的 legacy normal 模式仍保护常见凭据文件；显式 Full Access 与
        # owner 自己家已在上方结构化放行，不靠自然语言猜授权。
        if _is_credential_filename(resolved.name):
            return _credential_file_decision(resolved)
        # my-agent 自己的数据目录(home,默认 ~/.my-agent,可经 MY_AGENT_HOME 覆盖)豁免 dangerous_roots:
        # agent 写自己的产物/记忆/审计天经地义。否则 root 用户场景下 /root 被列危险目录,会误伤
        # /root/.my-agent/.../output(agent 自己的产物目录)。豁免精确到 home 子树——/root/.ssh 等敏感
        # 目录不在 my-agent home 下,仍被 dangerous_roots 拦截,口子不扩大(resolve 已展开 .. 防逃逸)。
        if home_root is not None and _is_relative_to(resolved, home_root):
            return PathAccessDecision(True)
        # 两端均为 realpath：只允许严格子路径，根本身或包含危险根的宽工作区不能开洞；
        # 目标 symlink 指向工作区外时不会匹配。这里只跳过下方危险根门，check 仍核宿主凭据。
        if any(resolved != workspace and _is_relative_to(resolved, workspace)
               and not any(_is_relative_to(dangerous, workspace) for dangerous in self.dangerous_roots)
               for workspace in self.workspace_roots):
            return PathAccessDecision(True)
        for root in self.dangerous_roots:
            if _is_relative_to(resolved, root):
                return PathAccessDecision(
                    False,
                    "PATH_DANGEROUS_ROOT_BLOCKED",
                    f"路径位于危险目录，当前 path_access_mode=normal 不允许访问: target={resolved} dangerous_root={root}",
                    str(root),
                )
        return PathAccessDecision(True)

    # LLM: owner 墙分支从 _mode_decision 拆出（只为降低嵌套，判定与顺序不变）：自己 home 放行；数据根里按 _owner_scope_decision
    #   分 shared/控制面/别人的家，放行后再拒凭据文件名；数据根以外一律 PATH_OWNER_SCOPE_BLOCKED。
    # 函数用途: 隔离 owner 的路径裁决。
    def _owner_wall_decision(self, resolved: Path, home_root: Path | None) -> PathAccessDecision:
        assert self.owner_scope_root is not None
        # WorkspaceOnly 的唯一硬边界就是 owner home。用户自己的文件（包含项目自用
        # .env/认证配置）不再被第二层文件名 denylist 误伤；凭据仍不会被日志主动输出，
        # 也不能借此跨到其他 owner 或宿主目录。
        if _is_relative_to(resolved, self.owner_scope_root):
            return PathAccessDecision(True)
        if home_root is None or not _is_relative_to(resolved, home_root):
            return PathAccessDecision(
                False,
                "PATH_OWNER_SCOPE_BLOCKED",
                f"当前用户只能访问自己的数据目录和 shared 公共能力区: target={resolved}",
                str(self.owner_scope_root),
            )
        decision = self._owner_scope_decision(resolved, home_root)
        if decision.allowed and _is_credential_filename(resolved.name):
            return _credential_file_decision(resolved)
        return decision

    # H2 以 HOST_MANAGED_OWNER_STORE_PARTS 和构造时冻结的数据根为准。目录遍历与 check 共用别名映射及日志例外。
    # 函数用途: 返回路径所在的宿主托管存储根；不在其中返回 None。
    def host_managed_store(self, path: str | Path) -> Path | None:
        try:
            _, resolved = self._resolve_target(path)
        except (OSError, RuntimeError, ValueError):
            return None
        return self._business_aggregate_store_of(resolved) or self._host_managed_store_of(resolved)

    def _business_aggregate_store_of(self, resolved: Path) -> Path | None:
        return next((root for root in self.business_aggregate_roots if _host_source_contains(resolved, root)), None)

    def is_host_managed_store_resolved(self, resolved: Path) -> bool:
        """目录遍历已知真实路径时，沿用托管区与例外判据。"""
        resolved = _canonical_host_path(resolved, self.agent_home_root)
        return self._business_aggregate_store_of(resolved) is not None or self._host_managed_store_of(resolved) is not None

    def is_admin_readable_service_log_ancestor(self, resolved: Path) -> bool:
        """只沿获准服务日志的声明路径进入隐藏目录。"""
        resolved = _canonical_host_path(resolved, self.agent_home_root)
        parts = self._admin_service_log_parts(resolved)
        return (
            parts is not None
            and any(len(parts) < len(log) and log[:len(parts)] == parts for log in ADMIN_READABLE_SERVICE_LOG_OWNER_PARTS)
            and self._business_aggregate_store_of(resolved) is None
        )

    # LLM: 管理员身份及regular日志形状由同一helper核验；只豁免H2，H3写门及services整体隐藏不变。
    # 函数用途: 为Full/Auto/Ask管理员开放规范日志只读，其他owner仍由原托管存储门拒绝。
    def _host_managed_store_of(self, resolved: Path) -> Path | None:
        if self.agent_home_root is None:
            return None
        if self._is_admin_readable_service_log(resolved):
            return None
        return _host_managed_store(resolved, self.agent_home_root)

    # LLM: 冻结owner墙必须为空或casefold精确等于local/main；再核home白名单及单链接regular元数据，不授跨租户或写权。
    # 函数用途: 在唯一读例外中识别Full/Auto/Ask管理员，排除其他本地/Provider用户及所有队列、目录、链接别名。
    def _is_admin_readable_service_log(self, resolved: Path) -> bool:
        if self._admin_service_log_parts(resolved) not in ADMIN_READABLE_SERVICE_LOG_OWNER_PARTS:
            return False
        try:
            info = resolved.stat()
        except OSError:
            return False
        return stat.S_ISREG(info.st_mode) and info.st_nlink == 1

    def _admin_service_log_parts(self, resolved: Path) -> tuple[str, ...] | None:
        if self.agent_home_root is None:
            return None
        main = self.agent_home_root / "owners" / "local" / "main"
        if self.owner_scope_root is not None and _relative_folded(self.owner_scope_root, main) != ():
            return None
        return _relative_folded(resolved, main)

    # LLM: 只有 owner 普通墙拒绝允许原明确授权根复核，跨 owner/控制面等拒绝不能覆盖；复核保留冻结工作区与宿主专属根。
    # 函数用途: 为核心文件工具和隔离插件统一检查已授权的墙外工作路径。
    def check_with_external_roots(
        self, resolved: Path, granted_external_roots: tuple[Path, ...],
        *, external_policy: PathAccessPolicy | None = None,
    ) -> PathAccessDecision:
        try:
            return self.resolve_for_read(resolved, granted_external_roots, external_policy=external_policy)[1]
        except (OSError, RuntimeError, ValueError):
            return PathAccessDecision(False, "PATH_RESOLUTION_FAILED", "路径解析失败，请检查路径是否有效。")

    def resolve_for_read(self, path: Path, granted_external_roots: tuple[Path, ...] = (),
                         *, external_policy: PathAccessPolicy | None = None) -> tuple[Path, PathAccessDecision]:
        """同一次现场解析交出实际访问位置与裁决。宿主别名仅用于裁决，保留调用方的路径拼写。"""
        resolved, target = self._resolve_target(path)
        decision = self._read_decision(target)
        if decision.code != "PATH_OWNER_SCOPE_BLOCKED" or not any(
                target.is_relative_to(root) for root in granted_external_roots):
            return resolved, decision
        policy = external_policy or PathAccessPolicy.from_values(
            mode=self.mode, dangerous_roots=self.dangerous_roots, agent_home_root=self.agent_home_root,
            host_exclusive_roots=self.host_exclusive_roots, workspace_roots=self.workspace_roots,
            business_aggregate_roots=self.business_aggregate_roots,
        )
        decision = policy._read_decision(target) if policy.agent_home_root == self.agent_home_root else policy.check(target)
        return resolved, decision

    # LLM: 在my-agent数据根内执行多租户owner级隔离裁决，仅放行当前owner私有子树与只读共享资源目录。
    # 函数用途: 判断目标路径在多用户owner隔离围栏内是否允许访问。
    def _owner_scope_decision(self, resolved: Path, home_root: Path) -> PathAccessDecision:
        """多用户隔离:my-agent 数据目录内的 owner 级判定。

        - 自己 owner home 子树 → 放行(自己家随便读写);
        - shared/ → 放行公共 skills/scripts 等只读/受管能力区；内置工具来自代码 registry，
          管理员扩展工具来自显式安装的 plugin，不从 shared Markdown/目录自动执行；
        - admin_grants/ → 拦(宿主保留的控制目录，owner 不能写入或借此改变权限);
        - owners/ 下但不是自己的 → 拦(别人的家,PATH_CROSS_OWNER_BLOCKED);
        - 其余 .my-agent 顶层事实源全部拦；共享能力只有 shared/ 一个权威位置。
        """
        assert self.owner_scope_root is not None
        if _is_relative_to(resolved, self.owner_scope_root):
            return PathAccessDecision(True)
        shared_root = home_root / "shared"
        if _is_relative_to(resolved, shared_root):
            return PathAccessDecision(True)
        admin_grants_root = home_root / "admin_grants"
        if _is_relative_to(resolved, admin_grants_root):
            # 这是历史布局中仍保留的宿主控制目录，不再是 Full Access 的运行时来源。
            # owner-scoped agent 仍一律拦，避免用户通过写控制面文件改变自己的权限。
            return PathAccessDecision(
                False,
                "PATH_ADMIN_GRANTS_BLOCKED",
                f"禁止访问宿主保留的 admin_grants 控制目录: target={resolved}",
                str(admin_grants_root),
            )
        owners_root = home_root / "owners"
        if _is_relative_to(resolved, owners_root):
            return PathAccessDecision(
                False,
                "PATH_CROSS_OWNER_BLOCKED",
                f"禁止访问其他用户的数据目录(多用户隔离): target={resolved}",
                str(owners_root),
            )
        return PathAccessDecision(
            False,
            "PATH_OWNER_SCOPE_BLOCKED",
            f"当前用户只能访问自己的数据目录和 shared 公共能力区: target={resolved}",
            str(home_root),
        )


# LLM: 凭据文件名拒绝仅作常规模式未归属路径的兜底守卫，owner私有区与显式Full Access必须在调用前先行裁决。
# 函数用途: 生成统一的凭据文件拒绝结果，供未处于 owner 私有区或 Full Access 的路径使用。
def _credential_file_decision(resolved: Path) -> PathAccessDecision:
    return PathAccessDecision(
        False,
        "PATH_CREDENTIAL_FILE_BLOCKED",
        f"禁止读写凭据文件(可能含 API key/密码): target={resolved}；如需看结构请用 .env.example。",
        resolved.name,
    )


# LLM: 将路径访问模式字符串归一化为合法枚举值，未知或空输入回落到normal安全模式。
# 函数用途: 规范化路径访问模式配置值。
def normalize_path_access_mode(value: object) -> str:
    text = str(value or "").strip().lower()
    return text if text in _VALID_MODES else PATH_ACCESS_MODE_NORMAL


# LLM: 本 run 真正生效的 owner 墙只在这里算：子代理/控制面用 SubAgentManager 的墙，其次是 agent 当前工具视图自己的墙，
#   再次是写边界里已冻结的值，最后是执行注册表自己的墙。写边界合并、执行门、快照冻结和子代理读取预检都调用它，
#   不接受模型参数或自然语言；本机管理员 Full Access 的主 run 各项皆空，即没有 owner 墙。
# 函数用途: 算出一次运行实际受哪道 owner 墙约束，返回墙的根路径；空串表示没有 owner 墙。
def effective_owner_scope_root(agent: object = None, *, context_scope: object = "default",
                               write_boundary: object = None, registry_scope: object = "") -> str:
    candidates: list[object] = []
    if (str(context_scope or "").strip().lower() or "default") in _CHILD_CONTEXT_SCOPES:
        candidates.append(getattr(getattr(agent, "subagents", None), "owner_scope_root", ""))
    candidates.append(getattr(getattr(agent, "tools", None), "owner_scope_root", ""))
    if isinstance(write_boundary, dict):
        candidates.append(write_boundary.get("effective_owner_scope_root"))
    candidates.append(registry_scope)
    return next((text for text in (str(item or "").strip() for item in candidates) if text), "")


# LLM: 只把（有效 owner 墙, 路径模式）归成三种范围之一，顺序与 check 相同：有墙时 full 也越不过墙。
# 函数用途: 告诉展示层这次运行属于哪种读取范围，好给出与路径门一致的说明。
def path_scope_regime(owner_scope_root: object, path_access_mode: object) -> str:
    if str(owner_scope_root or "").strip():
        return PATH_SCOPE_OWNER_WALL
    return PATH_SCOPE_FULL if normalize_path_access_mode(path_access_mode) == PATH_ACCESS_MODE_FULL else PATH_SCOPE_NORMAL


# macOS F_GETPATH 返回缓冲区字节数（MAXPATHLEN）
_GETPATH_BUFFER_BYTES = 1024
_F_GETPATH = getattr(fcntl, "F_GETPATH", None) if fcntl is not None else None
_GETPATH_BUFFER = bytes(_GETPATH_BUFFER_BYTES)
_HAS_PROC_SELF_FD = os.name != "nt" and _F_GETPATH is None and os.path.isdir("/proc/self/fd")
_RESOLVED_ROOT_DIRS: dict[str, tuple[Path, tuple[int, int], bytes]] = {}


def directory_real_path(descriptor: int) -> bytes | None:
    try:
        if _F_GETPATH is not None:
            return bytes(fcntl.fcntl(descriptor, _F_GETPATH, _GETPATH_BUFFER)).split(b"\0", 1)[0] or None
        if _HAS_PROC_SELF_FD:
            real = os.readlink(f"/proc/self/fd/{descriptor}")
            if real and not real.endswith(" (deleted)"):
                return os.fsencode(real)
    except OSError:
        return None
    return None


_directory_real_path = directory_real_path


# LLM: Linux 报出的是这个句柄现在的名字：被删掉、被别的文件顶替的带 (deleted)，被改名的是新名字，所以一次就能答"现在这个路径就是它"。
#   macOS 报的可能是旧名字，答不了，一律 False，由调用方按路径再看一次。
# 函数用途: 问系统，已打开的文件此刻是不是正好在这个路径上。
def descriptor_is_at(descriptor: int, path: str | os.PathLike[str]) -> bool:
    return _HAS_PROC_SELF_FD and directory_real_path(descriptor) == os.fsencode(path)

# LLM: 系统报得出真实位置时只信它：就是判过的那一处，或者那一处同样允许读。报不出时（没有 /proc，或者刚被删掉、顶替）按名字再看一次，
#   名字上此刻必须还是手上这个文件，而且仍然允许。
# 函数用途: 判过名字、打开以后，核对手上这个文件确实在允许读的地方。
def opened_where_allowed(descriptor: int, path: Path, allowed: Callable[[Path], PathAccessDecision]) -> bool:
    actual = directory_real_path(descriptor)
    if actual is not None:
        return actual == os.fsencode(path) or allowed(Path(os.fsdecode(actual))).allowed
    return os.path.samestat(os.lstat(path), os.fstat(descriptor)) and allowed(path).allowed


# absent: only Linux has O_PATH; it opens the name alone, so nothing is read and no lock of an open database is touched
NAME_ONLY = getattr(os, "O_PATH", 0) if _HAS_PROC_SELF_FD else 0


def _kernel_path(text: str) -> str:
    descriptor = os.open(text, NAME_ONLY | os.O_CLOEXEC)
    try:
        return os.readlink(f"/proc/self/fd/{descriptor}")
    finally:
        os.close(descriptor)


# LLM: 一句话里要问六七十次规范位置，逐级查看每次十来眼，所以先直接问内核：它报出的真实路径与要的路径一字不差，路上就
#   没有链接。末尾几级还不存在时往上找到存在的那一级，并确认紧接着的那一级不是断掉的链接。macOS 由内核拒绝任一级链接，带 .. 或答不上来都算 False。
# 函数用途: 问一个路径是不是已经是规范位置，通常只要一次打开；strict 时最后一级也必须存在。
def is_real_path(target: Path, *, strict: bool = False) -> bool:
    if target.anchor != "/" or ".." in target.parts:
        return False
    if not NAME_ONLY:
        # absent: 无整条路径拒绝链接的内核标志时，由完整解析逐级判断。
        if not hasattr(os, "O_NOFOLLOW_ANY"):
            return False
        try:
            fd = os.open(target, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW_ANY)
        except FileNotFoundError:  # absent: 内核在无链接前缀下确认缺失，严格解析仍须报告具体位置。
            return not strict
        except OSError:  # absent: 非目录、链接或权限不足时不能据此判断原路径。
            return False
        os.close(fd)
        return True
    try:
        return _kernel_path(str(target)) == str(target)
    except FileNotFoundError:  # absent: the name itself is not there yet; its folder decides
        return not strict and _missing_in_a_real_folder(target)
    except OSError:  # absent: the step-by-step way gives the exact answer or error
        return False


def _missing_in_a_real_folder(target: Path) -> bool:
    missing = str(target)
    for level in target.parents:
        folder = str(level)
        try:
            return _kernel_path(folder) == folder and not os.path.lexists(missing)
        except FileNotFoundError:  # absent: this level is missing as well, the one above decides
            missing = folder
        except OSError:  # absent: the step-by-step way gives the exact answer or error
            return False
    return False


# 函数用途: 一次打开看清规范位置上的一个目录；没有、不是目录、路上有链接或系统答不了都是 None，由逐级查看的老路给准确答案。
def real_folder_stat(folder: Path) -> os.stat_result | None:
    if not NAME_ONLY:
        return None
    try:
        descriptor = os.open(folder, NAME_ONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except OSError:  # absent: missing, no folder or a link; the step-by-step way names which one
        return None
    try:
        return os.fstat(descriptor) if descriptor_is_at(descriptor, folder) else None
    finally:
        os.close(descriptor)


# 函数用途: 返回路径的规范位置，结果和报错都与 Path.resolve 相同。
def real_path(path: str | os.PathLike[str], *, strict: bool = False) -> Path:
    target = Path(path)
    return target if is_real_path(target, strict=strict) else target.resolve(strict=strict)


# 函数用途: 现场解析权限目标。macOS 只打开目录，核实目录的磁盘拼写，再从同一句柄看末级是不是链接。
def resolve_access_path(target: Path) -> Path:
    return _resolve_access_leaf(target, None)[0]


def _resolve_access_leaf(target: Path, home_root: Path | None) -> tuple[Path, bool]:
    """第二项只证明本次文件核对已排除宿主目录别名，不能沿用到下一次权限检查。"""
    if (_F_GETPATH is None or not _PROTECTION_FD_SUPPORTED or target.anchor != "/"
            or not target.name or ".." in target.parts):
        return real_path(target), False
    parent = target.parent
    try:
        descriptor = os.open(parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            if directory_real_path(descriptor) == os.fsencode(parent):
                try:
                    leaf = os.stat(target.name, dir_fd=descriptor, follow_symlinks=False)
                except FileNotFoundError:  # absent: 已核实父目录，缺少末级时非严格解析保留原拼写。
                    return target, False
                if not stat.S_ISLNK(leaf.st_mode):
                    # 文件最近的现存目录就是这个父目录。沿用同一句柄，仍现场核盘上拼写和路径身份。
                    # 目录本身也可能是别名，仍由 _canonical_host_path 从目录自身查起。
                    if home_root is None or not stat.S_ISREG(leaf.st_mode) or not parent.is_relative_to(home_root / "owners"):
                        return target, False
                    current = os.stat(parent, follow_symlinks=False)
                    if os.path.samestat(current, os.fstat(descriptor)) and directory_real_path(descriptor) == os.fsencode(parent):
                        return target, True
        finally:
            os.close(descriptor)
    except OSError:  # keep: 无法直接证明目录和末级时，仍由原解析逐级给出结果或错误。
        return target.resolve(strict=False), False
    return target.resolve(strict=False), False


# 函数用途: 同批声明只解析一次相同拼写。大小写和别名必须解析后再按原 Path 语义合并，保留首次顺序。
def resolve_access_paths(paths: Iterable[Path]) -> tuple[Path, ...]:
    resolved: dict[str, Path] = {}
    for path in paths:
        name = str(path)
        if name not in resolved:
            resolved[name] = resolve_access_path(path)
    return tuple(dict.fromkeys(resolved.values()))


def _verified_dir_location(path: Path, read_name: Callable[[int], bytes | None] = _directory_real_path) -> tuple[tuple[int, int], bytes] | None:
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
    try:
        descriptor = os.open(path, flags)
    except OSError:
        return None
    try:
        info = os.fstat(descriptor)
        real = read_name(descriptor)
    except OSError:
        return None
    finally:
        os.close(descriptor)
    if real is None or not stat.S_ISDIR(info.st_mode):
        return None
    return (info.st_dev, info.st_ino), real


def _protection_path_stamp(path: Path) -> tuple[int, ...] | None:
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return None
    return info.st_mode, info.st_dev, info.st_ino, info.st_ctime_ns


def _ordinary_protection_paths(paths: tuple[Path, ...]) -> bool:
    observed = {}
    for path in paths:
        if path.anchor != "/" or ".." in path.parts or len(path.parts) > 128:
            return False
        parent, pending = path.parent, []
        while parent.name and parent not in observed:
            pending.append(parent)
            parent = parent.parent
        if parent in observed and (stamp := observed[parent]) is not None and not stat.S_ISDIR(stamp[0]):
            return False
        for directory in reversed(pending):
            stamp = _protection_path_stamp(directory)
            if stamp is not None and not stat.S_ISDIR(stamp[0]):
                return False
            observed[directory] = stamp
        if path not in observed:
            leaf = _protection_path_stamp(path)
            if leaf is not None and stat.S_ISLNK(leaf[0]):
                return False
            observed[path] = leaf
    # 前缀与末级声明都须保持相同身份或仍然缺失；异常不能当成缺失。
    return all(_protection_path_stamp(path) == stamp for path, stamp in observed.items())


def resolve_protection_paths(paths: tuple[Path, ...]) -> tuple[Path, ...]:
    """同批只读/拒写声明合并公共前缀；别名、漂移或不确定时整批走原解析。"""
    if os.name == "posix" and 4 <= len(paths) <= 256:
        try:
            if _ordinary_protection_paths(paths):
                return paths
        except OSError:
            pass
    return tuple(path.resolve(strict=False) for path in paths)


def _resolve_root_path(raw: Path, _memo: dict[str, Path] | None = None) -> Path:
    global _RESOLVED_ROOT_DIRS
    key = str(raw)
    if _memo is not None and key in _memo:
        return _memo[key]
    deep = os.name != "nt" and raw.is_absolute() and len(raw.parts) >= 8 and ".." not in raw.parts
    if is_real_path(raw):
        resolved = raw
    elif (deep and (held := _RESOLVED_ROOT_DIRS.get(key)) and held[0] == raw
          and _verified_dir_location(raw) == held[1:]):
        resolved = held[0]
    else:
        resolved = resolve_access_path(raw) if deep and _F_GETPATH is not None else raw.resolve(strict=False)
        if deep and resolved == raw:
            location = _verified_dir_location(raw)
            if location is not None and location[1] == os.fsencode(key):
                if len(_RESOLVED_ROOT_DIRS) >= 256:
                    _RESOLVED_ROOT_DIRS = {}
                _RESOLVED_ROOT_DIRS[key] = (resolved, *location)
    if _memo is not None:
        _memo[key] = resolved
    return resolved


# 函数用途: 先按展开后的名字去重，同一目录只核对一次。只复用普通名字的类型，链接目标每次现查。
def _resolve_dangerous_roots(values: Iterable[object], memo: dict[str, Path]) -> tuple[Path, ...]:
    paths: dict[str, Path] = {}
    for value in values:
        text = os.path.expandvars(str(value or "").strip())
        if text:
            try:
                raw = Path(text).expanduser()
            # absent: 无法展开的用户主目录沿用原有无有效根语义。
            except (OSError, RuntimeError, ValueError):
                continue
            paths[str(raw)] = raw

    # 固定的系统根与禁止继承的根共用本步结论。可编辑的配置、家目录及其下的链接每次现查。
    settled = sys.modules.get(f"{__package__}.common.settled_files")
    if settled is not None and "kinds_now" in vars(settled) and os.name == "posix":
        groups: dict[Path, list[Path]] = {}
        for key, raw in paths.items():
            if key in memo or key in UNINHERITABLE_ROOT_DIRS or key in DEFAULT_DANGEROUS_PATH_ROOTS:
                continue
            if raw.anchor == "/" and raw.name and ".." not in raw.parts:
                groups.setdefault(raw.parent, []).append(raw)
        for parent, members in groups.items():
            try:
                folder = (_system_root_path(str(parent)) if str(parent) in UNINHERITABLE_ROOT_DIRS
                          else _resolve_root_path(parent, memo))
                kind, modes = settled.kinds_now(folder, tuple(p.name for p in members))
            except (OSError, RuntimeError, ValueError):  # keep: 整组无法核对时保留每个声明，下面逐个解析。
                continue
            if kind == stat.S_IFDIR:
                for raw, mode in zip(members, modes, strict=True):
                    if mode != stat.S_IFLNK:
                        memo[str(raw)] = folder / raw.name
    result = []
    for key, raw in paths.items():
        try:
            if key not in memo:
                system = key in UNINHERITABLE_ROOT_DIRS or key in DEFAULT_DANGEROUS_PATH_ROOTS
                memo[key] = _system_root_path(key) if system else _resolve_root_path(raw)
            result.append(memo[key])
        except (OSError, RuntimeError, ValueError):  # absent: 当前声明没有可解析的位置，其他声明继续有效。
            continue
    return tuple(result)


def _resolve_normalized_root(value: object, memo: dict[str, Path] | None = None) -> Path | None:
    text = os.path.expandvars(str(value or "").strip())
    if not text:
        return None
    try:
        raw = Path(text).expanduser()
        if memo is not None and str(raw) in memo:
            return memo[str(raw)]
        return _resolve_root_path(raw, memo)
    except (OSError, RuntimeError, ValueError):
        return None


# LLM: 展开环境变量与用户主目录并执行非严格resolve，空值或路径解析异常安全返回None。
# 函数用途: 将原始路径输入规范化为绝对Path对象。
def _normalized_root(value: object) -> Path | None:
    return _resolve_normalized_root(value)


# LLM: 获取当前操作系统用户的家目录规范化路径，异常时返回None而不中断策略构造。
# 函数用途: 安全解析当前系统用户的家目录路径。
def _current_user_home() -> Path | None:
    try:
        return _resolve_root_path(Path.home())
    except (OSError, RuntimeError, ValueError):
        return None


# LLM: 解析MY_AGENT_HOME环境变量或默认~/.my-agent根目录，用于豁免危险根下的自身数据目录。
# 函数用途: 返回当前生效的my-agent宿主数据根目录路径。
def _my_agent_home_root() -> Path | None:
    """my-agent 数据目录根(默认 ~/.my-agent,可经 MY_AGENT_HOME 覆盖)。agent 写自己 home 子树
    豁免 dangerous_roots——修 root 用户场景下 /root 被列危险目录误伤 /root/.my-agent 产物的问题。"""
    raw = os.environ.get("MY_AGENT_HOME", "").strip() or "~/.my-agent"
    try:
        return _resolve_root_path(Path(os.path.expandvars(raw)).expanduser())
    except (OSError, RuntimeError, ValueError):
        return None


# LLM: 任何需要区分"用户工作目录"与"my-agent 运行记录区"的模块都必须用这一个推导，
# 不要再各写一份 parents 遍历；布局不是 owners/<provider>/<owner> 时返回 None，调用方
# 自行决定回退，不能把 None 当成"整个 home 都不可用"。
# 函数用途: 从可信 owner home 反推 my-agent 数据根（例如 ~/.my-agent）。
def agent_home_root_for_owner(owner_home: object) -> Path | None:
    resolved = _normalized_root(owner_home)
    return _data_root_above(resolved) if resolved is not None else None


# 函数用途: 从已经规范化的 owner home 往上找到数据根；只看名字，不碰磁盘。
def _data_root_above(home: Path) -> Path | None:
    for candidate in (home, *home.parents):
        if candidate.name == "owners":
            return candidate.parent
    return None


# LLM: 写边界里宿主写的 canonical_owner_home_root（tool_runtime_ledger._attach_canonical_owner_home_root，来自 home_paths）是本次
#   调用的数据根来源；没有或推不出时返回 None，调用方不改策略的数据根。只做路径运算。
# 函数用途: 从写边界取宿主解析出的数据根。
def data_root_from_boundary(boundary: object) -> Path | None:
    owner_home = boundary.get("canonical_owner_home_root") if isinstance(boundary, dict) else None
    return agent_home_root_for_owner(owner_home) if owner_home else None


# LLM: 规范布局只写在这里：owners/local/<uid>（含 main）、local/users/<uid>、providers/<p>/<users|groups>/<id>。
#   守卫用例在 test_host_managed_store_access。
# 函数用途: owners 之下的各段（已 casefold）里，前几段正好是一个人的目录；不是任何人的目录返回 0。
def _owner_home_depth(parts: tuple[str, ...]) -> int:
    if len(parts) >= 3 and parts[:2] == ("local", "users"):
        return 3
    if len(parts) >= 2 and parts[0] == "local" and parts[1]:
        return 2
    return 4 if len(parts) >= 4 and parts[0] == "providers" and parts[2] in {"users", "groups"} else 0


# LLM: 只做路径运算、不读文件；调用方传已 resolve 的路径与数据根。
#   比较大小写无关（见 _relative_folded），返回值取输入路径自己的写法。
# 函数用途: 从规范布局反推一个路径所在的 owner home；不在任何 owner home 里返回 None。
def owner_home_containing(path: Path, agent_home_root: Path) -> Path | None:
    parts = _relative_folded(path, agent_home_root / "owners")
    depth = 0 if parts is None else _owner_home_depth(parts)
    return _prefix_of(path, parts, depth) if depth else None


# 函数用途: 手上没有数据根时，只凭布局从绝对路径里认出个人目录，不碰磁盘；个人目录以外返回 None。
def owner_home_by_layout(path: Path) -> Path | None:
    folded = tuple(part.casefold() for part in path.parts)
    for index, part in enumerate(folded, start=1):
        if part == "owners" and (depth := _owner_home_depth(folded[index:])):
            return Path(*path.parts[:index + depth])
    return None


# 对外入口也接受 resolve 后仍保留目录别名的路径。策略内部已统一映射，直接使用同一份规范路径判据。
def host_managed_store_for_path(path: Path, agent_home_root: Path) -> Path | None:
    return _host_managed_store(_canonical_host_path(path, agent_home_root), agent_home_root)


def _host_managed_store(path: Path, agent_home_root: Path) -> Path | None:
    home = owner_home_containing(path, agent_home_root)
    if home is None:
        return None
    return _declared_root_containing(path, home, HOST_MANAGED_OWNER_STORE_PARTS)


def host_managed_store_resolved(resolved_path: Path, agent_home_root: Path) -> bool:
    """仅按规范路径归类托管存储，调用方另行核验身份和日志例外。"""
    return host_managed_store_for_path(resolved_path, agent_home_root) is not None


# 写门已解析目标并统一目录别名，大小写按已有宿主路径合同折叠。
# 函数用途: 阻止文件工具绕过Owner资产Store并提示正确恢复入口。
def _asset_store_write_decision(path: Path, agent_home_root: Path | None,
                                owner_scope_root: Path | None) -> PathAccessDecision | None:
    root = Path(os.path.realpath(agent_home_root)) if agent_home_root is not None else None
    home = owner_home_containing(path, root) if root is not None else None
    if home is None and owner_scope_root is not None:
        explicit = Path(os.path.realpath(owner_scope_root))
        if _relative_folded(path, explicit) is not None:
            home = explicit
    if home is None:
        return None
    parts = _relative_folded(path, home)
    if not parts or parts[0] not in ('scripts', 'workflows'):
        return None
    hint = 'scripts(action=update)' if parts[0] == 'scripts' else 'workflows(action=save)'
    return PathAccessDecision(False, 'PATH_HOST_MANAGED_STORE_BLOCKED',
        f'Owner资产只能通过正式存储工具修改，请使用 {hint}。', str(home / parts[0]))


# LLM: H3 规范路径在数据根 config/、system/config/ 或任一 owner home 的 config/（含目录本身）里就返回该目录，否则 None。
#   与 owner 墙无关：隔离 owner 声明自家根为工作目录时，自家 config/ 也靠它拒写。
# 函数用途: 判断一个已解析路径是否落在宿主配置目录里。
def host_config_root_for_path(path: Path, agent_home_root: Path) -> Path | None:
    return _host_config_root(_canonical_host_path(path, agent_home_root), agent_home_root)


def _host_config_root(path: Path, agent_home_root: Path) -> Path | None:
    found = _declared_root_containing(path, agent_home_root, HOST_CONFIG_HOME_PARTS)
    if found is not None:
        return found
    home = owner_home_containing(path, agent_home_root)
    return None if home is None else _declared_root_containing(path, home, HOST_CONFIG_OWNER_PARTS)


def host_exclusive_paths(home_paths: object, config: object | None) -> tuple[Path, ...]:
    """仅投影可信布局和原 schema 声明的配置/SecretRef 文件来源，不读正文或猜 HOME。"""
    raw_root = home_paths if isinstance(home_paths, (str, Path)) else getattr(home_paths, 'root', None)
    root = _normalized_root(raw_root)
    if root is None:
        raise ValueError('HOST_EXCLUSIVE_ROOT_REQUIRED')
    paths = [*(root.joinpath(*parts) for parts in HOST_CONFIG_HOME_PARTS), root / HOST_SECRET_DIR_NAME]
    return tuple(dict.fromkeys((*paths, *configured_host_source_paths(config))))


def custom_hidden_paths(config: object | None) -> list[Path]:
    """配置里点名要藏起来的路径，已换成真实路径。"""
    memo: dict[str, Path] = {}
    # absent: 配置可缺席，未显式声明额外隐藏根时只应用宿主固有边界。
    return [_host_source_path(value, memo) for value in getattr(config, 'host_exclusive_path_roots', ()) or ()]


# 函数用途: 按原声明次序验证绝对路径；同批出现多次的同名来源只查一次，下一批重新核实。
def _host_source_path(value: str | Path, memo: dict[str, Path]) -> Path:
    path = Path(value).expanduser()
    if not path.is_absolute():
        raise ValueError('HOST_EXCLUSIVE_SOURCE_INVALID')
    key = str(path)
    if key not in memo:
        memo[key] = resolve_access_path(path)
    return memo[key]


def configured_host_source_paths(config: object | None) -> tuple[Path, ...]:
    """同一来源解析叶；在 SecretRef 解析前冻结文件名，上界随 config replace 保留，不含凭据值。"""
    memo: dict[str, Path] = {}
    # absent: 配置没有额外隐藏根时，配置文件和配置字段中的来源仍独立核对。
    for value in getattr(config, 'host_exclusive_path_roots', ()) or ():
        _host_source_path(value, memo)
    config_path = getattr(config, 'config_path', '')
    if isinstance(config_path, (str, Path)) and str(config_path):
        _host_source_path(config_path, memo)
    if is_dataclass(config) and not isinstance(config, type):
        sources = getattr(config, 'config_sources', {}) or {}
        for item in fields(config):
            if not (item.metadata.get('secret_ref') or item.metadata.get('credential_environment_source')):
                continue
            source = sources.get(item.name, {}) if isinstance(sources, dict) else {}
            values = (getattr(config, item.name), source.get('source') if isinstance(source, dict) else None)
            for value in values:
                if isinstance(value, str) and value.strip().startswith('file:'):
                    _host_source_path(value.strip()[5:].strip(), memo)
    return tuple(dict.fromkeys(memo.values()))


def _host_source_contains(path: Path, source: Path) -> bool:
    """大小写相似不等于同文件；按真实身份区分敏感卷的业务文件，无法核验时保持拒绝。"""
    if path.is_relative_to(source):
        return True
    if _relative_folded(path, source) is None:
        return False
    candidate = Path(*path.parts[:len(source.parts)])
    try:
        return candidate.samefile(source)
    except OSError:
        return True


# LLM: H3 凭据按规范路径判断（声明见 HOST_CREDENTIAL_HOME_PARTS）：命中声明位置、数据根 config/ 下的 YAML 配置文件（含备份），
#   或 owner home 之外名为 secrets 的目录时返回命中的那一层，否则 None。owner home 里是用户自己的工作，不按目录名拦。
# 函数用途: 判断一个已解析路径是否是宿主凭据。
def host_credential_for_path(path: Path, agent_home_root: Path) -> Path | None:
    return _host_credential(_canonical_host_path(path, agent_home_root), agent_home_root)


def _host_credential(path: Path, agent_home_root: Path) -> Path | None:
    found = _declared_root_containing(path, agent_home_root, HOST_CREDENTIAL_HOME_PARTS)
    if found is not None:
        return found
    parts = _relative_folded(path, agent_home_root)
    if parts is None or owner_home_containing(path, agent_home_root) is not None:
        return None
    if len(parts) == 2 and parts[0] == "config" and HOST_CONFIG_YAML_SEGMENTS & set(parts[1].split(".")[1:]):
        return path
    if HOST_SECRET_DIR_NAME in parts:
        return _prefix_of(path, parts, parts.index(HOST_SECRET_DIR_NAME) + 1)
    return None


# LLM: H3 运行状态按规范路径判断：owner home 里声明的宿主权威文件（含 SQLite 伴随文件，不管存不存在），或规范任务根里声明的
#   宿主托管位置（HOST_STATE_TASK_PARTS）时返回命中的那一层，否则 None。
# 函数用途: 判断一个已解析路径是否是宿主运行状态。
def host_state_for_path(path: Path, agent_home_root: Path) -> Path | None:
    return _host_state(_canonical_host_path(path, agent_home_root), agent_home_root)


def _host_state(path: Path, agent_home_root: Path) -> Path | None:
    home = owner_home_containing(path, agent_home_root)
    if home is None:
        return None
    found = _declared_root_containing(path, home, _owner_state_parts())
    if found is not None:
        return found
    task = task_root_containing(path, home)
    return None if task is None else _declared_root_containing(path, task, HOST_STATE_TASK_PARTS)


# LLM: 与 conversation.workspace_paths.canonical_task_root 同一布局（TASK_ROOT_LAYOUT），只做路径运算、大小写无关；
#   路径就是任务根本身或更深时返回任务根，否则 None。
# 函数用途: 从规范布局找出路径所在的任务根。
def task_root_containing(path: Path, owner_home: Path) -> Path | None:
    parts = _relative_folded(path, owner_home)
    for name, depth in TASK_ROOT_LAYOUT:
        if parts and parts[0] == name and len(parts) > depth:
            return _prefix_of(path, parts, depth + 1)
    return None


# LLM: 移走一个文件夹等于动它下面的一切：路径落在受保护的位置里、或者是它的上级，都算。清单与命令沙箱同源，按 owner 布局比较。
#   一个任务目录能整个移走，前提是里面没有核验记录；装着许多任务的日期目录不逐个翻，一律算有。
# 函数用途: 判断移走个人目录里的这个路径，会不会带走由宿主保管的东西；两个路径都要先走到真实位置。
def holds_host_files(path: Path, owner_home: Path) -> bool:
    parts = _relative_folded(path, owner_home)
    if parts is None:
        return False
    for item in (*HOST_MANAGED_OWNER_STORE_PARTS, *HOST_CONFIG_OWNER_PARTS, *_owner_state_parts()):
        if parts[:len(item)] == tuple(part.casefold() for part in item[:len(parts)]):
            return True
    task = task_root_containing(path, owner_home)
    if task is None:
        return parts[0] in {name for name, _ in TASK_ROOT_LAYOUT} and path.is_dir()
    inside = _relative_folded(path, task)
    return any(inside[:len(item)] == item or inside == item[:len(inside)] and os.path.lexists(task.joinpath(*item))
               for item in HOST_STATE_TASK_PARTS)


# LLM: H3：给命令沙箱列 owner 级的只读覆盖。owner_home 给出时只列这个 owner 的 config/ 和运行状态文件（数据根的配置本来就在
#   owner 墙外）；为空时列数据根的 config/、system/config/ 和全部已存在 owner home 的。任务里的宿主托管位置不在这里：
#   它们只按写边界的结构化 task_root 由 registry_invoke 交给沙箱（3a 定：不从工作目录或写根反推）。不按存在过滤：macOS 对
#   还不存在的路径也能拒写，Linux 由挂载层只挂已存在的。
# 函数用途: 列出要对模型命令设成只读的 owner 级宿主托管路径。
def host_readonly_paths(agent_home_root: Path, owner_home: Path | None = None) -> tuple[Path, ...]:
    homes = (owner_home,) if owner_home is not None else _existing_owner_homes(agent_home_root)
    return _readonly_from_homes(agent_home_root, homes, include_home=owner_home is None)


# LLM: 纯投影共享原声明，不枚举owner、不按存在性删掉尚未创建的保护路径。
#   own_home 只由 Linux 全权投影给出：挂载层本来就跳过不存在的名称，其他人家里不存在的在这里核一次就不再往下传；本人的照旧全列。
# 函数用途: 从本次owner集合生成宿主只读覆盖。
def _readonly_from_homes(agent_home_root: Path, homes: tuple[Path, ...], *, include_home: bool,
                         own_home: Path | None = None) -> tuple[Path, ...]:
    owner_names = ["/".join(parts) for parts in (*HOST_CONFIG_OWNER_PARTS, *_owner_state_parts())]
    paths = [agent_home_root.joinpath(*parts) for parts in (HOST_CONFIG_HOME_PARTS if include_home else ())]
    for home in homes:
        names = [f"{home}/{name}" for name in owner_names]
        if own_home is not None and home != own_home:
            names = filter(os.path.lexists, names)
        paths.extend(map(Path, names))
    return tuple(dict.fromkeys(paths))


# LLM: 写边界里宿主写的结构化 task_root（当前任务；子代理是它所属任务的 task_workspace_dir）→ 任务里的宿主托管位置
#   （HOST_STATE_TASK_PARTS）。只做路径拼接；registry_invoke 用它把本任务的位置交给命令沙箱，不依赖命令的工作目录在哪
#   （ae 块 4 发现的缺口，3a 定口径）。
# 函数用途: 列出一个任务根里对模型只读的宿主托管位置。
def task_host_state_paths(task_root: Path) -> tuple[Path, ...]:
    return tuple(task_root.joinpath(*parts) for parts in HOST_STATE_TASK_PARTS)


# LLM: 同一份任务布局（TASK_ROOT_LAYOUT × HOST_STATE_TASK_PARTS）的正则投影，给 macOS Seatbelt 盖住 owner home 下全部规范任务根
#   里的宿主托管位置：别的任务的、还没建出来的都算，不逐个列路径（9b 二审建议，3a 定）。owner 集合与 host_readonly_paths 相同
#   （隔离只本 owner，Full Access 全部已有 owner）。POSIX ERE，owner home 先解析符号链接再按字面转义；Seatbelt 在不区分大小写的
#   卷上按不区分大小写匹配（本机实测 RUNS/、DATA/、Pack_Verification 变体都拦住）。Linux bwrap 只能挂已存在的路径，不用它：Linux
#   只保护本任务（registry 按 task_root 给的路径），已知边界。改布局时同步 test_host_files_access.py。
# directory_operation 将目录类型与写操作分开：runs/audits 由宿主建根；业务 tasks 可新建，但不能挪走核验记录的祖先。
# 函数用途: 从原任务布局生成记录拒写或目录操作保护，不把同层业务文件当作目录。
def host_readonly_patterns(agent_home_root: Path, owner_home: Path | None = None, *, directory_operation: str = "") -> tuple[str, ...]:
    homes = (owner_home,) if owner_home is not None else _existing_owner_homes(agent_home_root)
    return _patterns_from_homes(homes, directory_operation=directory_operation)


# LLM: 复用原Seatbelt正则叶函数；只投影本次冻结的homes，不重新枚举或缓存权限结论。
# 函数用途: 生成指定owner的原拒写/目录保护正则。
def _patterns_from_homes(homes: tuple[Path, ...], *, directory_operation: str = "") -> tuple[str, ...]:
    return tuple(pattern for home in homes for pattern in _task_record_patterns(_ere_literal(str(home.resolve(strict=False))), directory_operation=directory_operation))


# LLM: 三类正则，前缀都是已转义的 owner home：
#   1. 核验记录本身及其下内容；
#   2. 布局各级目录本身（runs、runs/<日期>、runs/<日期>/<键>、audits、audits/<编号> 等，不含其下内容）；
#   3. 任务根到记录之间的目录本身（data）。
#   2、3 必须结合实际目录 vnode；runs/audits 拒写，业务 tasks 只拒删除/改名，里面的普通读写照常。9b 三审实测：只有第 1 类时，命令能把别的任务的 data/、
#   日期目录、整个 runs/ 或 audits/ 改名，写进记录再改回来，伪造它的核验记录（7 种绕过）；加上 2、3 后全拦。副作用：模型的命令
#   不能自己新建 runs/audits 宿主任务根；可按已授权的业务 tasks 创建目录。可选层级必须写成显式的 (/[^/]+)? 分组：Seatbelt
#   不认 {m,n} 区间，会静默失效（9b 实测）。
# 函数用途: 给一个 owner home 生成核验记录、布局目录和中间目录三类拒写正则。
def _task_record_patterns(home: str, *, directory_operation: str = "") -> list[str]:
    if directory_operation not in {"", "write", "unlink"}:
        raise ValueError("未知任务目录保护操作")
    selected = [item for item in TASK_ROOT_LAYOUT if not directory_operation or
                ((item[0] == "tasks") == (directory_operation == "unlink"))]
    roots = "|".join(_ere_literal(name) + "/[^/]+" * depth for name, depth in selected)
    parts = "|".join("/".join(_ere_literal(part) for part in item) for item in HOST_STATE_TASK_PARTS)
    layout = [f"^{home}/{_ere_literal(name)}" + "(/[^/]+)?" * depth + "$" for name, depth in selected]
    between = ["/".join(_ere_literal(part) for part in item[:size]) for item in HOST_STATE_TASK_PARTS for size in range(1, len(item))]
    if directory_operation:
        return [*layout, *(f"^{home}/({roots})/{prefix}$" for prefix in dict.fromkeys(between))]
    return [f"^{home}/({roots})/({parts})(/|$)"]


# LLM: 转义POSIX扩展正则表达式中的全部元字符，供沙箱路径匹配规则安全拼接字面路径。
# 函数用途: 把一段文字转成 POSIX ERE 里的字面匹配（给正则元字符加反斜杠）。
def _ere_literal(text: str) -> str:
    return "".join("\\" + char if char in _ERE_SPECIAL else char for char in text)


# LLM: 写门的拒绝结果只在这里拼：配置优先于运行状态，再看硬链接（按它连到的那个文件归类）。提示文字给模型下一步该用的入口。
# 函数用途: 目标是宿主托管文件时返回拒写结果，否则 None。
def _host_write_block(resolved: Path, agent_home_root: Path) -> PathAccessDecision | None:
    linked = _hardlinked_host_file(resolved, agent_home_root)
    target = linked or resolved
    config = _host_config_root(target, agent_home_root)
    if config is not None:
        return PathAccessDecision(
            False, "PATH_HOST_CONFIG_WRITE_BLOCKED",
            "宿主配置目录不对模型工具开放写入：改设置请用 user_config（参数中心，带边界检查、修改记录和撤销），"
            f"改模型和服务商请用 manage_models；读取不受影响: target={resolved}", str(config))
    state = _host_state(target, agent_home_root)
    if state is not None:
        return PathAccessDecision(
            False, "PATH_HOST_STATE_WRITE_BLOCKED",
            "宿主运行状态（runtime.db 等权威账本、Owner级 skills/ 与家目录根 .agents/skills/、能力包核验记录）只由宿主写，模型工具不能改；"
            f"{_ordinary_skill_hint(target, agent_home_root)}，固定脚本请用 scripts 工具"
            f"（勿对普通 Skill 调 package_build），任务与运行状态经对应宿主工具改变，读取不受影响: target={resolved}", str(state))
    return None


# LLM: <owner_home>/workspace/.agents/skills 对模型可写，且是每个 Skill 快照的标准根（skill_catalog_roots），工作流 skill_ids
#   和 skill_search 都找得到；cwd 就是 Owner 家目录时 <cwd>/.agents/skills 归宿主，不能再泛泛地让模型写 <workspace>/.agents/skills。
# 函数用途: 拒写提示里给出普通 Skill 的确切可写位置；目标在 Owner 级 Skill 目录下时沿用原 skill 目录名。
def _ordinary_skill_hint(target: Path, agent_home_root: Path) -> str:
    home = owner_home_containing(target, agent_home_root)
    if home is None:
        return "项目/工作区普通 Skill 请写到项目 cwd 下的 .agents/skills/<skill_id>/SKILL.md"
    skills = home / "workspace" / ".agents" / "skills"
    parts = _relative_folded(target, home) or ()
    for prefix in (("skills",), (".agents", "skills")):
        if parts[:len(prefix)] == prefix and len(parts) > len(prefix):
            skill_id = target.parts[len(target.parts) - len(parts) + len(prefix)]
            return f"这个普通 Skill 请改写到 {skills / skill_id / 'SKILL.md'}（可写，工作流 skill_ids 与 skill_search 都能找到）"
    return f"普通 Skill 请写到 {skills}/<skill_id>/SKILL.md（可写，工作流 skill_ids 与 skill_search 都能找到）"


# LLM: 汇总owner目录下受宿主保护的全部状态目录与文件相对路径片段，供路径门与沙箱规则同源消费。
# 函数用途: owner home 里运行状态的全部路径片段：声明的目录，声明的文件及其 .lock，每个 SQLite 库及其伴随文件。
def _owner_state_parts() -> tuple[tuple[str, ...], ...]:
    return (*HOST_STATE_OWNER_DIRS, *_owner_state_file_parts())


# LLM: 仅枚举owner运行状态中的文件级相对路径片段（含.lock与SQLite伴随文件），供硬链接防护比对。
# 函数用途: owner home 里运行状态的文件片段（不含目录）：声明的文件、它们的 .lock、SQLite 库及伴随文件；硬链接比对只看这些。
def _owner_state_file_parts() -> tuple[tuple[str, ...], ...]:
    locks = tuple((*parts[:-1], parts[-1] + HOST_STATE_LOCK_SUFFIX) for parts in HOST_STATE_OWNER_FILES)
    sqlite = tuple((name + suffix,) for name in HOST_STATE_OWNER_SQLITE for suffix in ("", *SQLITE_SIDECAR_SUFFIXES))
    return (*HOST_STATE_OWNER_FILES, *locks, *sqlite)


# LLM: H3 硬链接加固：文件工具自己建不了硬链接，但会顺着已有的硬链接写进去。只在目标是有多个链接的普通文件时才比对：
#   数据根各配置目录里的文件每次直接比；各 owner 的配置与运行状态里声明的文件按 _owner_host_links 的 inode 表找候选（st_dev +
#   st_ino），再排除目标自己、按当前身份复核；表在第一次遇到多链接目标时建立、owner 布局变化时重建，代价不随 owner 数增长。运行状态目录（日志、缓存、归档等可能很大）和
#   任务里的托管位置不枚举。已知差异：表建立后才给某个 owner 宿主文件新建的硬链接，要到布局变化或进程重启才被看到；模型命令在
#   macOS 沙箱里 deny file-link，不能自己建。只读元数据，目标读不了按没命中处理。
# 函数用途: 目标和某个宿主托管文件是同一个文件时返回那个文件，否则 None。
def _hardlinked_host_file(path: Path, agent_home_root: Path) -> Path | None:
    try:
        info = path.stat()
    except OSError:
        return None
    if info.st_nlink < 2 or not stat.S_ISREG(info.st_mode):
        return None
    roots = (agent_home_root.joinpath(*parts) for parts in HOST_CONFIG_HOME_PARTS)
    found = next((item for root in roots for item in _files_at(root) if item != path and _same_file(info, item)), None)
    if found is not None:
        return found
    linked = _owner_host_links(agent_home_root).get((info.st_dev, info.st_ino), ())
    return next((item for item in linked if item != path and _same_file(info, item)), None)


# LLM: 递归枚举给定路径下的普通文件（若自身是文件则返回单元素元组），OSError安全降级为空元组。
# 函数用途: 列出一个路径本身（是文件时）或它下面的全部文件；不存在或读取出错时返回空元组。
def _files_at(root: Path) -> tuple[Path, ...]:
    try:
        info = root.stat()
        if stat.S_ISREG(info.st_mode):
            return (root,)
        if not stat.S_ISDIR(info.st_mode):
            return ()
        return tuple(item for item in root.rglob("*") if item.is_file())
    except OSError:
        return ()


# LLM: 使用os.path.samestat比对设备号与inode，判断候选路径是否与目标stat指向同一底层文件。
# 函数用途: 判断一个路径是否就是已 stat 过的那个文件（同一设备同一 inode）。
def _same_file(info: os.stat_result, candidate: Path) -> bool:
    try:
        return os.path.samestat(info, candidate.stat())
    except OSError:
        return False


# LLM: 返回 path 落在 base 下某个声明片段里时的那一层（写法取自 path），否则 None；比较大小写无关。
# 函数用途: 在基准目录下按声明的路径片段找出包含目标的那一层。
def _declared_root_containing(path: Path, base: Path, declared: tuple[tuple[str, ...], ...]) -> Path | None:
    parts = _relative_folded(path, base)
    if parts is None:
        return None
    for item in declared:
        if parts[:len(item)] == tuple(part.casefold() for part in item):
            return _prefix_of(path, parts, len(item))
    return None


# LLM: macOS 与 Windows 默认文件系统大小写不敏感，而 Path.resolve 保留输入的大小写（本机实测：config/desktop.yaml 写成
#   CONFIG/Desktop.YAML 照样打开同一个文件）。宿主声明位置因此按 casefold 比较；Linux 大小写敏感时只会多拦数据根里
#   仅大小写不同的同名目录，不会少拦。Seatbelt 按磁盘上的真实路径匹配，不受影响。
# 函数用途: 返回 path 相对 base 的各段（已 casefold）；path 不在 base 下时返回 None。
def _relative_folded(path: Path, base: Path) -> tuple[str, ...] | None:
    folded = tuple(part.casefold() for part in path.parts)
    prefix = tuple(part.casefold() for part in base.parts)
    return folded[len(prefix):] if folded[:len(prefix)] == prefix else None


# LLM: 按相对路径深度截取path自base向下的指定层级前缀路径，保持原始大小写组件。
# 函数用途: 取 path 里 base 之后再往下 depth 段的那一层目录（relative 是 path 相对 base 的各段）。
def _prefix_of(path: Path, relative: tuple[str, ...], depth: int) -> Path:
    return Path(*path.parts[:len(path.parts) - len(relative) + depth])


# LLM: owner_home 给出时只列这个 owner 的；为空时列数据根下全部 owner 的（Full Access 的进程沙箱用）。只列已存在的目录，
#   只读目录元数据，不读内容。
# 函数用途: 列出要对模型进程隐藏的宿主托管存储目录。
def host_managed_store_dirs(agent_home_root: Path, owner_home: Path | None = None) -> tuple[Path, ...]:
    homes = (owner_home,) if owner_home is not None else _existing_owner_homes(agent_home_root)
    return _hidden_from_homes(homes)


# LLM: 仅检查声明托管目录是否存在，保持旧符号链接/目录语义，不枚举owner。
# 函数用途: 给同一批owner生成隐藏目录投影。
def _hidden_from_homes(homes: tuple[Path, ...]) -> tuple[Path, ...]:
    return tuple(
        home.joinpath(*parts) for home in homes for parts in HOST_MANAGED_OWNER_STORE_PARTS
        if home.joinpath(*parts).is_dir()
    )


# LLM: 仅一次命令准备内复用，冻结值不承载授权、无跨调用TTL；旧API复用同一组叶函数。
# 类用途: 保存本次沙箱的只读、隐藏和macOS目录保护路径。
@dataclass(frozen=True)
class HostSandboxPaths:
    readonly: tuple[Path, ...] = ()
    hidden: tuple[Path, ...] = ()
    patterns: tuple[str, ...] = ()
    directory_write_patterns: tuple[str, ...] = ()
    directory_unlink_patterns: tuple[str, ...] = ()


# LLM: 默认每次只枚举一次owner并复用全部字段；仅显式compact的Darwin全owner投影免枚举，不能缓存权限或目录。
#   生产shell全权档直接请求Darwin布局投影；已知owner不枚举他人，Linux挂载保持具体覆盖。
# 函数用途: 返回本次新鲜路径快照，或调用方明确选择的Darwin固定拒绝投影。
def host_sandbox_paths(agent_home_root: Path, owner_home: Path | None = None, system: str | None = None,
                       *, compact: bool = False, config: object | None = None, foreground_admin_full_access: bool = False,
                       own_home: Path | None = None) -> HostSandboxPaths:
    mac = (system or platform.system()).casefold() == "darwin"
    if foreground_admin_full_access is True:
        own = agent_home_root / "owners" / "local" / "main"
        prefix = macos_owner_prefix(agent_home_root)
        others = _macos_non_main_owner_prefix(agent_home_root)
        homes = () if mac else tuple(home for home in _existing_owner_homes(agent_home_root) if home != own)
        # own的声明别名也必须解除；其它owner的H2/H3和所有任务核验记录继续保留。
        readonly = _readonly_from_homes(agent_home_root, homes, include_home=False)
        hidden = (*_hidden_from_homes(homes), *retained_host_exclusive_paths(
            host_exclusive_paths(agent_home_root, config), agent_home_root,
            config=config, foreground_admin_full_access=True))
        return HostSandboxPaths(
            readonly=readonly,
            hidden=tuple(hidden),
            patterns=(*_foreground_other_owner_patterns(others), *_task_record_patterns(prefix)) if mac else (),
            directory_write_patterns=tuple(_task_record_patterns(prefix, directory_operation="write")) if mac else (),
            directory_unlink_patterns=tuple(_task_record_patterns(prefix, directory_operation="unlink")) if mac else (),
        )
    if compact and mac and owner_home is None:
        result = _macos_all_owner_paths(agent_home_root)
        return replace(result, hidden=tuple(dict.fromkeys((*result.hidden, *host_exclusive_paths(agent_home_root, config)))))
    homes = (owner_home,) if owner_home is not None else _existing_owner_homes(agent_home_root)
    return HostSandboxPaths(
        readonly=_readonly_from_homes(agent_home_root, homes, include_home=owner_home is None,
                                      own_home=None if mac else own_home),
        hidden=tuple(dict.fromkeys((*_hidden_from_homes(homes), *host_exclusive_paths(agent_home_root, config)))),
        patterns=_patterns_from_homes(homes) if mac else (),
        directory_write_patterns=_patterns_from_homes(homes, directory_operation="write") if mac else (),
        directory_unlink_patterns=_patterns_from_homes(homes, directory_operation="unlink") if mac else (),
    )


# LLM: 只按规范布局生成POSIX ERE，不枚举或读取owner；root按字面转义，local/users必须先于短布局匹配。
# 函数用途: 返回可覆盖已有及未来四种owner布局的锚定前缀。
def macos_owner_prefix(agent_home_root: Path) -> str:
    # POSIX ERE没有前瞻；逐前缀分支排除完整的users容器名，仍允许u/us/user/users2等owner ID。
    local_id = r"([^u/][^/]*|u|u[^s/][^/]*|us|us[^e/][^/]*|use|use[^r/][^/]*|user|user[^s/][^/]*|users[^/]+)"
    return re.escape(str(agent_home_root.resolve(strict=False) / "owners")) + rf"/(local/users/[^/]+|local/{local_id}|providers/[^/]+/(users|groups)/[^/]+)"


# LLM: H2声明的regex投影只增加隐藏，不代替Python裁决或Linux具体挂载；调用者必须放在读allow之后。
# 函数用途: 生成当前owner或全owner托管存储的拒读写模式，不检查存在性。
def macos_hidden_pattern(agent_home_root: Path, owner_home: Path | None = None, *, foreground_admin_full_access: bool = False) -> str:
    prefix = (_macos_non_main_owner_prefix(agent_home_root) if foreground_admin_full_access is True else
        re.escape(str(owner_home.resolve(strict=False))) if owner_home is not None else macos_owner_prefix(agent_home_root))
    parts = "|".join(re.escape("/".join(item)) for item in HOST_MANAGED_OWNER_STORE_PARTS)
    return f"^{prefix}/({parts})(/|$)"


# LLM: 每个原子保留完整相对路径；同类锁/SQLite尾缀共用组，不重复展开，禁止删保护项换取字节达标。
# 函数用途: 从唯一H3声明生成可独立拆分的保护分支。
def _macos_readonly_atoms() -> list[tuple[str, str]]:
    plain = [(re.escape("/".join(item)), "") for item in (*HOST_CONFIG_OWNER_PARTS, *HOST_STATE_OWNER_DIRS)]
    files = [(re.escape("/".join(item)), f"({re.escape(HOST_STATE_LOCK_SUFFIX)})?") for item in HOST_STATE_OWNER_FILES]
    suffix = "(" + "|".join(re.escape(item) for item in SQLITE_SIDECAR_SUFFIXES) + ")?"
    return [*plain, *files, *((re.escape(name), suffix) for name in HOST_STATE_OWNER_SQLITE)]


# LLM: 只在同一deny内合并后缀；使用POSIX ERE普通组，保持开头与目录/文件边界，不引入前瞻或非捕获组。
# 函数用途: 为一个分支批次构造完整的只读模式。
def _macos_readonly_chunk(prefix: str, atoms: list[tuple[str, str]]) -> str:
    groups: dict[str, list[str]] = {}
    for name, suffix in atoms:
        groups.setdefault(suffix, []).append(name)
    parts = [f"({'|'.join(names)}){suffix}" if suffix else "|".join(names) for suffix, names in groups.items()]
    return f"^{prefix}/({'|'.join(parts)})(/|$)"


# LLM: 最终JSON/SBPL字面量严格小于请求预算及768B；根须显式，单原子不可表示时失败关闭，不能跳过保护。
# 函数用途: 按含引号与转义的字节预算切分H3拒写正则，不枚举owner；只有此复数接口维护投影。
def macos_readonly_patterns(root: Path | None = None, owner_home: Path | None = None, *, max_pattern_bytes: int = 700) -> tuple[str, ...]:
    if root is None and owner_home is None:
        raise ValueError("macOS protection requires an explicit root")
    prefix = re.escape(str(owner_home.resolve(strict=False))) if owner_home is not None else macos_owner_prefix(root)
    budget = min(max_pattern_bytes, 768)
    patterns, chunk = [], []
    for atom in _macos_readonly_atoms():
        candidate = _macos_readonly_chunk(prefix, [*chunk, atom])
        if len(json.dumps(candidate, ensure_ascii=False).encode("utf-8")) >= budget:
            if chunk:
                patterns.append(_macos_readonly_chunk(prefix, chunk))
            chunk = [atom]
            candidate = _macos_readonly_chunk(prefix, chunk)
            if len(json.dumps(candidate, ensure_ascii=False).encode("utf-8")) >= budget:
                raise ValueError("macOS protection root exceeds SBPL literal budget")
        else:
            chunk.append(atom)
    if chunk:
        patterns.append(_macos_readonly_chunk(prefix, chunk))
    return tuple(patterns)


def macos_persona_ancestor_patterns(root: Path) -> tuple[str, ...]:
    """仅禁止改动布局目录和 owner 目录自身，正常业务文件仍可写。"""
    owners = re.escape(str(root.resolve(strict=False) / "owners"))
    return (f"^{owners}(/local(/users)?|/providers(/[^/]+(/(users|groups))?)?)?$",
            f"^{macos_owner_prefix(root)}$")


# LLM: 仅压缩Darwin投影；声明仍留在H2/H3原常量，任务目录保持vnode类型及unlink/write分界。
# 函数用途: 用固定数量规则保护全owner宿主状态、人格默认名称和祖先，Linux具体路径不受影响。
def _macos_all_owner_paths(root: Path) -> HostSandboxPaths:
    prefix = macos_owner_prefix(root)
    ancestors = (*macos_persona_ancestor_patterns(root), f"^{prefix}/(memory|workspace|\\.agents)$")
    return HostSandboxPaths(
        readonly=_readonly_from_homes(root, (), include_home=True),
        patterns=(*macos_readonly_patterns(root), *_task_record_patterns(prefix)),
        directory_write_patterns=(*_task_record_patterns(prefix, directory_operation="write"), *ancestors),
        directory_unlink_patterns=tuple(_task_record_patterns(prefix, directory_operation="unlink")),
    )


# LLM: 输入复用本次人格快照的owner，不另扫owners；缓存只限本次父节点解析，不能跨调用缓存权限或链接目标。
#   普通路径交给regex，只有偏离规范路径的符号链接目标保留精确覆盖，否则压缩会丢掉原H2/H3的realpath保护。
# 函数用途: 找出宿主保护位置的实际别名，分别返回只读和完全隐藏的目标。
def macos_host_alias_paths(homes: tuple[Path, ...]) -> tuple[tuple[Path, ...], tuple[Path, ...]]:
    readonly, hidden = set(), set()
    for home in homes:
        resolved = {home: home.resolve(strict=False)}
        groups = ((*HOST_CONFIG_OWNER_PARTS, *_owner_state_parts()), HOST_MANAGED_OWNER_STORE_PARTS)
        for parts, output in ((groups[0], readonly), (groups[1], hidden)):
            for item in parts:
                original = home.joinpath(*item)
                actual = _macos_resolve_owner_path(home, item, resolved)
                if actual != original:
                    output.add(actual)
    return tuple(sorted(readonly)), tuple(sorted(hidden))


# LLM: 每个中间节点仅本次检查一次链接；链接用原resolve语义，普通节点不从根逐层反复lstat。
# 函数用途: 用本次父路径缓存解析一个保护位置，保留中间目录的符号链接目标。
def _macos_resolve_owner_path(home: Path, parts: tuple[str, ...], resolved: dict[Path, Path]) -> Path:
    path = home
    for part in parts:
        original = path / part
        if original not in resolved:
            candidate = resolved[path] / part
            resolved[original] = candidate.resolve(strict=False) if candidate.is_symlink() else candidate
        path = original
    return resolved[path]


# LLM: 通用/Linux具体覆盖保留原main和providers，并包含local用户及local/users布局；Darwin固定投影不调用它。
# 函数用途: 为需要具体路径的调用枚举四种已存在owner，目录异常时保留已确认main，不猜路径。
def _existing_owner_homes(agent_home_root: Path) -> tuple[Path, ...]:
    owners = agent_home_root / "owners"
    main = owners / "local" / "main"
    try:
        local = sorted(path for path in owners.glob("local/*") if path.name != "users" and path.is_dir())
        local.extend(sorted(path for path in owners.glob("local/users/*") if path.is_dir()))
        providers = sorted(
            path for path in owners.glob("providers/*/*/*")
            if path.parent.name in {"users", "groups"} and path.is_dir()
        )
    except OSError:
        local, providers = [], []
    return tuple(dict.fromkeys((*((main,) if main.is_dir() else ()), *local, *providers)))


# LLM: 用户显式声明的工作目录（宿主写入 conversation_execution_cwd /
#   conversation_runtime_workspace_roots，或已授权的 allowed_write_roots）是结构化事实，
#   可以下发成子代理工作根与工具执行根；但文件系统根级目录、以及 my-agent 自己的运行记录区
#   （runs/agents/data/logs/其它 owner 的家）永远不是工作目录。
#   判据只用归一化路径，不读 goal 文字、不读模型自报的产物路径；无法解析的输入按"没有事实"丢弃。
#   根级目录按字面和解析后两种形态一起排除：merged-/usr 系统上 /bin、/sbin 是指向 /usr/bin、/usr/sbin 的符号链接，
#   归一化后不再等于常量本身（2026-09-25 ubuntu-24.04 CI 发现）。
# 函数用途: 把"声明过或已授权的目录"过滤成可以继承给子代理和工具执行层的可信工作根。
def inheritable_declared_work_roots(
    raw_roots: object,
    *,
    owner_home: object = "",
) -> list[str]:
    if not isinstance(raw_roots, (list, tuple)) or not raw_roots:
        return []
    return _inheritable_root_names(raw_roots, owner_home, {})


def inheritable_resolved_work_root(path: Path, *, owner_home: Path | None = None) -> bool:
    """仅给本次校验刚解析过的目录用。变量展开后若换了拼写，仍须现场解析。"""
    memo = {str(path): path}
    if owner_home is not None:
        memo[str(owner_home)] = owner_home
    return bool(_inheritable_root_names((path,), owner_home, memo))


# 函数用途: 同一批声明和 owner 使用同一份路径解析记录。原始拼写不同的链接必须先分别解析。
def _inheritable_root_names(raw_roots: Iterable[object], owner_home: object, memo: dict[str, Path]) -> list[str]:
    # 非 POSIX 的目录联接不一定报告为符号链接，不借父级解析结果推断末级。
    batch = memo if os.name == "posix" else None
    home = _resolve_normalized_root(owner_home, batch)
    agent_home = _data_root_above(home) if home is not None else None
    excluded = _uninheritable_root_forms()
    roots: dict[str, None] = {}
    for raw in raw_roots:
        path = _resolve_normalized_root(raw, batch)
        if path is None:
            continue
        text = str(path)
        if text in excluded:
            continue
        if agent_home is not None and _is_relative_to(path, agent_home):
            if home is None or not _is_relative_to(path, home):
                # 数据根里只有这个 owner 自己的家算工作区；其余是宿主控制面。
                continue
        roots[text] = None
    return list(roots)


# LLM: "墙外已授权工作根"是宿主事实：只从写边界的 allowed_write_roots / product_write_roots 派生，
#   落在 owner 墙内的不算（墙内本来就走 owner 语义），系统根目录、宿主控制面、其它 owner 的家由
#   inheritable_declared_work_roots 过滤掉。工具 handler 的 owner 墙逃生口与创建子代理时的可见性预检共用这一份，
#   不认 workspace_roots，避免"改一个可变列表就放权"。owner_scope 为空（无 owner 墙）时返回空。
# 函数用途: 计算一次工具调用（或一个待创建子代理）可以穿过 owner 墙访问的已授权工作根。
def granted_external_work_roots(write_boundary: object, owner_scope: object) -> tuple[Path, ...]:
    if not str(owner_scope or "").strip() or not isinstance(write_boundary, dict):
        return ()
    values: list[object] = []
    for key in ("allowed_write_roots", "product_write_roots"):
        raw = write_boundary.get(key)
        if isinstance(raw, (list, tuple)):
            values.extend(raw)
    if not values:
        return ()
    owner_path = Path(str(owner_scope)).expanduser()
    owner_root = resolve_access_path(owner_path)
    memo = {str(owner_path): owner_root} if os.name == "posix" else {}
    granted: list[Path] = []
    for item in _inheritable_root_names(values, owner_root, memo):
        root = memo.get(item)
        if root is None:
            root = resolve_access_path(Path(item).expanduser())
        if root == owner_root or _is_relative_to(root, owner_root) or root in granted:
            continue
        granted.append(root)
    return tuple(granted)


# 固定系统目录按步共用位置。相邻目录共用真实父目录，不能把同样的结论用于用户目录。
def _system_root_path(item: str) -> Path:
    step = sys.modules.get(f"{__package__}.common.step_looks")
    if step is None or "in_step" not in vars(step) or os.name != "posix" or not step.in_step():
        return real_path(item)

    def resolve():
        parent, name = os.path.split(item)
        if parent not in ("", "/") and item not in UNINHERITABLE_ROOT_DIRS:
            try:
                candidate = _system_root_path(parent) / name
                if step.kind(candidate) != stat.S_IFLNK:
                    return candidate
            except OSError:  # keep: 父目录不可查时仍按原来的非严格解析保留这条系统边界。
                return real_path(item)
        return real_path(item)

    return step.once(("system work root", item), resolve)


# LLM: 唯一权威常量仍是 UNINHERITABLE_ROOT_DIRS；这里只补每个常量当前宿主上的解析形态，供归一化后的路径比对。
# 函数用途: 返回根级目录的字面与解析后两套字符串，避免符号链接（/bin→/usr/bin）绕过排除。
def _uninheritable_root_forms() -> frozenset[str]:
    forms = set(UNINHERITABLE_ROOT_DIRS)
    for item in UNINHERITABLE_ROOT_DIRS:
        try:
            forms.add(str(_system_root_path(item)))
        except (OSError, RuntimeError, ValueError):
            continue
    return frozenset(forms)


# LLM: 通过Path.relative_to无异常判定path是否位于root子树内，兼容不同Python小版本的路径比对语义。
# 函数用途: 判断目标路径是否属于给定根目录的子路径或本身。
def _is_relative_to(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False



@dataclass(frozen=True, slots=True)
class DelegableScope:
    owner_id: str
    task_id: str
    run_id: str
    approved_roots: tuple[Path, ...]
    permission_version: str
    approved_root_ids: tuple[tuple[int, int], ...] = ()
    owner_root: Path | None = field(default=None, kw_only=True)
    declared_roots: tuple[Path, ...] | None = field(default=None, kw_only=True)

    def to_record(self) -> dict[str, object]:
        return {
            "owner_id": self.owner_id, "task_id": self.task_id, "run_id": self.run_id,
            "approved_roots": [str(root) for root in self.approved_roots],
            "permission_version": self.permission_version,
            "approved_root_ids": [list(identity) for identity in self.approved_root_ids],
            "owner_root": str(self.owner_root) if self.owner_root else "",
            "declared_roots": None if self.declared_roots is None else [str(root) for root in self.declared_roots],
        }

    @classmethod
    def from_record(cls, raw: object) -> DelegableScope | None:
        if not isinstance(raw, dict):
            return None
        roots = raw.get("approved_roots")
        ids = raw.get("approved_root_ids")
        declared = raw.get("declared_roots")
        owner = raw.get("owner_root")
        keys = ("owner_id", "task_id", "run_id", "permission_version")
        if (not all(isinstance(raw.get(key), str) for key in keys)
                or not isinstance(roots, (list, tuple)) or not isinstance(ids, (list, tuple))
                or len(roots) != len(ids)
                or not all(isinstance(path, str) and Path(path).is_absolute() for path in roots)
                or not all(isinstance(row, (list, tuple)) and len(row) == 2
                           and all(type(item) is int and item >= 0 for item in row) for row in ids)
                or not isinstance(owner, str) or (owner and not Path(owner).is_absolute())
                or (declared is not None and (not isinstance(declared, (list, tuple))
                    or not all(isinstance(path, str) and Path(path).is_absolute() for path in declared)))):
            return None
        # 保留原路径与身份，恢复时不能重新 resolve 后把替换的目录签成新根。
        return cls(raw["owner_id"], raw["task_id"], raw["run_id"], tuple(map(Path, roots)),
                   raw["permission_version"], tuple(map(tuple, ids)),
                   owner_root=Path(owner) if owner else None,
                   declared_roots=None if declared is None else tuple(map(Path, declared)))


@dataclass(frozen=True, slots=True)
class DelegationDecision:
    allowed: bool
    code: str
    root: Path | None
    staging_required: bool

    def refusal(self, target: Path, *, task_dir: Path | None = None) -> dict[str, object]:
        relative = None
        if self.root is not None:
            try:
                relative = (target.relative_to(self.root)).as_posix()
            except ValueError:
                pass
        return {
            "code": self.code, "staging_required": self.staging_required,
            "target_path": str(target),
            "staging_location": str(task_dir / "output") if task_dir is not None else "",
            "staging_ref": str(task_dir / "output" / (relative or target.name)) if task_dir is not None else "",
            "expected_relative_location": relative or target.name,
            "parent_apply_tool": "assets.versions.accept",
            "side_effect": "not_started",
        }


def _staging_name(parts: tuple[str, ...]) -> tuple[str, ...]:
    if sys.platform == "darwin":
        return tuple(unicodedata.normalize("NFD", part).casefold() for part in parts)
    if os.name == "nt":
        return tuple(part.rstrip(" .").casefold() for part in parts)
    return parts


def staging_relative_locations(
    targets: list[str], hints: dict[str, str] | None = None, *,
    existing_file: Callable[[tuple[str, ...]], bool] | None = None,
) -> dict[str, str]:
    """Allocate deterministic, mutually nonoverlapping staging file locations."""
    unique = list(dict.fromkeys(map(str, targets)))
    suffixes = {}
    for target in unique:
        path = Path(target)
        parts = path.parts[1:] if path.anchor else path.parts
        suffixes[target] = [
            parts[-size:] for size in range(1, len(parts) + 1) if ".." not in parts[-size:]
        ]
    suffix_counts = Counter(_staging_name(parts) for candidates in suffixes.values() for parts in candidates)
    defaults = {
        target: next((parts for parts in candidates if suffix_counts[_staging_name(parts)] == 1),
                     candidates[-1] if candidates else ())
        for target, candidates in suffixes.items()
    }
    given = {target: Path(str((hints or {}).get(target) or "")) for target in unique}
    hint_counts = Counter(_staging_name(hint.parts) for hint in given.values() if hint.parts)
    preferred = {
        target: hint.parts for target, hint in given.items()
        if hint.parts and not hint.anchor and ".." not in hint.parts
        and hint_counts[_staging_name(hint.parts)] == 1
    }
    default_counts = Counter(_staging_name(parts) for target, parts in defaults.items() if target not in preferred)
    preferred = {
        target: hint for target, hint in preferred.items() if not default_counts[_staging_name(hint)]
    }
    proposals = {target: preferred.get(target, defaults[target]) for target in unique}
    names = {target: _staging_name(parts) for target, parts in proposals.items()}
    proposal_counts = Counter(names.values())
    proposal_parents = {name[:size] for name in names.values() for size in range(1, len(name))}
    ambiguous = {name for name, occurrences in proposal_counts.items() if occurrences > 1}
    assigned = {}
    files = set()
    directories = set()

    # An old shared location cannot supply exact evidence for either target.
    if existing_file:
        for target, name in names.items():
            if name in ambiguous and name and existing_file(proposals[target]):
                files.add(name)
                directories.update(name[:size] for size in range(1, len(name)))

    def assign(target: str, parts: tuple[str, ...]) -> bool:
        name = _staging_name(parts)
        parents = {name[:size] for size in range(1, len(name))}
        if not parts or name in ambiguous or name in files or name in directories or files & parents:
            return False
        files.add(name)
        directories.update(parents)
        assigned[target] = Path(*parts).as_posix()
        return True

    conflicts = []
    for target, name in names.items():
        if (name and proposal_counts[name] == 1 and name not in proposal_parents
                and not any(name[:size] in proposal_counts for size in range(1, len(name)))
                and assign(target, proposals[target])):
            continue
        conflicts.append(target)

    # An issued location with verified bytes wins over an unwritten conflicting location.
    # Without physical evidence, prefer retained hints and then the longer path.
    def priority(target: str) -> tuple[bool, bool, int, str]:
        parts = proposals[target]
        present = bool(existing_file and parts and proposal_counts[names[target]] == 1 and existing_file(parts))
        return not present, target not in preferred, -len(parts), target

    displaced = [target for target in sorted(conflicts, key=priority) if not assign(target, proposals[target])]
    for target in displaced:
        if any(assign(target, parts) for parts in suffixes[target]):
            continue
        for index in count():
            namespace = "staged-" + sha256(f"{target}\0{index}".encode()).hexdigest()
            leaf = suffixes[target][0] if suffixes[target] else ()
            if assign(target, (namespace, *leaf)):
                break
    return {target: assigned[target] for target in unique}


def _path_identity(path: Path) -> tuple[int, int] | None:
    try:
        info = path.stat()
    except (OSError, ValueError):
        return None
    return info.st_dev, info.st_ino


def _admitted_directory_identity(path: Path) -> tuple[int, int] | None:
    try:
        info = path.stat()
    except (OSError, ValueError):
        return None
    return (info.st_dev, info.st_ino) if stat.S_ISDIR(info.st_mode) else None


def freeze_delegable_scope(write_boundary: object, owner_scope: object, *, owner_id: str, task_id: str,
                           run_id: str, permission_version: str = "") -> DelegableScope:
    roots = granted_external_work_roots(write_boundary, owner_scope)
    identities = {_path_identity(Path(root)) for root in UNINHERITABLE_ROOT_DIRS}
    home = _normalized_root(owner_scope)
    data_root = _data_root_above(home) if home is not None else None
    admitted = [(root, identity) for root in roots
                if (data_root is None or not _is_relative_to(data_root, root))
                and (identity := _admitted_directory_identity(root)) is not None and identity not in identities]
    if not permission_version:
        permission_version = sha256(repr((owner_id, admitted)).encode("utf-8")).hexdigest()
    return DelegableScope(owner_id, task_id, run_id, tuple(root for root, _ in admitted), permission_version,
                          tuple(identity for _, identity in admitted), owner_root=home)


def _delegable_relative(path: Path, root: Path, identity: tuple[int, int] | None) -> Path | None:
    try:
        return path.relative_to(root)
    except ValueError:
        pass
    # macOS 大小写、firmlink 和其它同目录别名仅靠 Path 字符串无法证明。
    if identity is not None:
        for ancestor in (path, *path.parents):
            if _path_identity(ancestor) == identity:
                return path.relative_to(ancestor)
    return None


def delegable_path_decision(scope: DelegableScope, target: Path, *,
                            purpose: Literal["create", "grant", "write", "shell"]) -> DelegationDecision:
    resolved = _normalized_root(target)
    if resolved is None or len(scope.approved_roots) != len(scope.approved_root_ids):
        return DelegationDecision(False, "PATH_OUTSIDE_WORKSPACE", None, True)

    # 嵌套已授权根使用最具体的一条；根替换后的拒绝不能被较宽的祖先覆盖。
    candidates = sorted(zip(scope.approved_roots, scope.approved_root_ids), key=lambda item: -len(item[0].parts))
    for root, admitted_id in candidates:
        relative = _delegable_relative(resolved, root, admitted_id)
        if relative is None:
            continue
        if _path_identity(root) != admitted_id:
            return DelegationDecision(False, "PATH_OWNER_SCOPE_BLOCKED", root, True)
        if scope.declared_roots is not None and not any(_within_declared_root(resolved, allowed)
                                                       for allowed in scope.declared_roots):
            return DelegationDecision(False, "PATH_OUTSIDE_WORKSPACE", root, True)
        return DelegationDecision(True, "", root, False)
    original = Path(target).expanduser()
    root = next((root for root, identity in candidates if _delegable_relative(original, root, identity) is not None), None)
    return DelegationDecision(False, "PATH_OWNER_SCOPE_BLOCKED" if root else "PATH_OUTSIDE_WORKSPACE", root, True)


def _within_declared_root(target: Path, root: Path) -> bool:
    # 子集根由宿主按实路径记录；后来指向其它项目的链接不承接原子集。
    return (_normalized_root(root) == root
            and _delegable_relative(target, root, _path_identity(root)) is not None)


def child_delegable_scope(scope: DelegableScope, declared_roots: list[str]) -> DelegableScope:
    """沿父级的原目录身份收窄工作根，禁止在子代理启动时重新签发。"""
    roots = tuple(dict.fromkeys(root for value in declared_roots if (root := _normalized_root(value)) is not None))
    selected = tuple(root for root in roots if delegable_path_decision(scope, root, purpose="create").allowed)
    return DelegableScope(scope.owner_id, scope.task_id, scope.run_id, scope.approved_roots,
                          scope.permission_version, scope.approved_root_ids, owner_root=scope.owner_root,
                          declared_roots=selected)


def active_delegable_roots(scope: DelegableScope, *,
                           purpose: Literal["create", "grant", "write", "shell"]) -> tuple[Path, ...]:
    roots = scope.approved_roots if scope.declared_roots is None else scope.declared_roots
    return tuple(root for root in roots if delegable_path_decision(scope, root, purpose=purpose).allowed)


def recorded_delegable_scope(raw: object, *, owner_scope: object = "") -> DelegableScope | None:
    if raw is None:
        return None
    return DelegableScope.from_record(raw) or DelegableScope("", "", "", (), "", owner_root=_normalized_root(owner_scope))


def in_delegation_owner_root(scope: DelegableScope, target: Path) -> bool:
    resolved = _normalized_root(target)
    if (scope.owner_root is None or resolved is None
            or _delegable_relative(resolved, scope.owner_root, _path_identity(scope.owner_root)) is None):
        return False
    return resolved == target or not any(
        _delegable_relative(target, root, identity) is not None
        for root, identity in zip(scope.approved_roots, scope.approved_root_ids)
    )


def delegation_receipt(scope: DelegableScope, boundary: dict[str, object], *,
                       run_id: str = "", attempt_id: str = "") -> dict[str, object]:
    lineage = boundary.get("delegation_lineage")
    lineage = lineage if isinstance(lineage, dict) else {}
    return {
        "owner_id": scope.owner_id,
        "run_id": run_id or scope.run_id,
        "root_run_id": lineage.get("root_run_id") or scope.run_id,
        "parent_run_id": lineage.get("parent_run_id") or "",
        "attempt_id": attempt_id,
        "initiating_request_id": lineage.get("initiating_request_id") or "",
        "grant_revision": scope.permission_version,
    }


def frozen_tool_external_roots(boundary: dict[str, object] | None, owner_scope: object, *,
                               purpose: Literal["create", "grant", "write", "shell"]) -> tuple[Path, ...]:
    roots = granted_external_work_roots(boundary, owner_scope)
    scope = recorded_delegable_scope((boundary or {}).get("delegable_scope"), owner_scope=owner_scope)
    if scope is None:
        return roots
    return tuple(root for root in roots if delegable_path_decision(scope, root, purpose=purpose).allowed)


__all__ = [
    "DEFAULT_DANGEROUS_PATH_ROOTS",
    "DEFAULT_PATH_ACCESS_MODE",
    "HOST_CONFIG_HOME_PARTS",
    "HOST_CONFIG_OWNER_PARTS",
    "HOST_CONFIG_YAML_SEGMENTS",
    "HOST_CREDENTIAL_HOME_PARTS",
    "HOST_FILE_DENIAL_CODES",
    "HOST_MANAGED_OWNER_STORE_PARTS",
    "HOST_SECRET_DIR_NAME",
    "HOST_STATE_LOCK_SUFFIX",
    "HOST_STATE_OWNER_DIRS",
    "HOST_STATE_OWNER_FILES",
    "HOST_STATE_OWNER_SQLITE",
    "HOST_STATE_READ_ONLY_ENV",
    "HOST_STATE_TASK_PARTS",
    "PATH_ACCESS_MODE_FULL",
    "PATH_ACCESS_MODE_NORMAL",
    "PATH_SCOPE_FULL",
    "PATH_SCOPE_NORMAL",
    "PATH_SCOPE_OWNER_WALL",
    "UNINHERITABLE_ROOT_DIRS",
    "PathAccessDecision",
    "PathAccessPolicy",
    "SQLITE_SIDECAR_SUFFIXES",
    "TASK_ROOT_LAYOUT",
    "agent_home_root_for_owner",
    "data_root_from_boundary",
    "effective_owner_scope_root",
    "granted_external_work_roots",
    "host_config_root_for_path",
    "host_credential_for_path",
    "host_exclusive_paths",
    "configured_host_source_paths",
    "host_readonly_paths",
    "host_readonly_patterns",
    "host_state_for_path",
    "host_managed_store_dirs",
    "host_managed_store_for_path",
    "host_managed_store_resolved",
    "holds_host_files",
    "inheritable_declared_work_roots",
    "normalize_path_access_mode",
    "owner_home_by_layout",
    "owner_home_containing",
    "path_scope_regime",
    "staging_relative_locations",
    "task_host_state_paths",
    "task_root_containing",
]


# LLM: 这些常量仅约束人格来源的拒写投影，不能替代来源仓库或授予读写权限。
# 模块用途: 为现有路径门扩展同owner来源保护，原凭据和整机服务队列规则保持原样。
AGENTS_PROTECTION_CONFIG_MAX_BYTES = 512 * 1024
_AGENTS_PROTECTION_KEYS = frozenset({"schema_version", "owner", "kind", "value", "revision", "updated_by", "updated_at", "identity"})
_PERSONA_PROTECTION_NAMES = ("SOUL.md", "USER.md", "AGENTS.md")

# LLM: 投影不可用不等于来源未配置；调用方必须拒写或拒绝启动，不能返回空保护列表。
# 类用途: 表示来源保护无法安全收窄，等待宿主修复配置或恢复严格文件读取能力。
class AgentsSourceProtectionError(ValueError):
    pass


# LLM: 原拒写投影只保存本次已核验事实，不提供配置/CAS或正文；persona条目的configuration冻结原权威record，空tuple表示缺配置。
# 类用途: 在一次平台投影中保存原名称、必需来源身份及原控制记录，供返回前只读复核。
@dataclass(frozen=True)
class PersonaProtectedPath:
    path: Path
    identity: str | None = None
    configuration: tuple[tuple[str, object], ...] | None = None


# LLM: 显式人格根是宿主事实；插件工厂把cwd写入owner_home时，仅从规范宿主插件库布局反推所属owner，不猜任意cwd。
# 函数用途: 为平台沙箱选取真实人格根，非owner的旧只读环境保持原权限合同。
def persona_sandbox_root(owner_home: Path, explicit_root: Path | None) -> Path | None:
    if explicit_root is not None:
        return Path(explicit_root)
    home = Path(owner_home)
    root = agent_home_root_for_owner(home)
    canonical = owner_home_containing(home, root) if root is not None else None
    if canonical == home:
        return home
    if canonical is not None and host_managed_store_for_path(home, root) is not None:
        return canonical
    if any((home / name).exists() for name in (*_PERSONA_PROTECTION_NAMES, "persona")):
        return home
    return None


# LLM: 每段都用父FD的nofollow stat/open/fstat复核；目录用search/metadata FD而非读取目录数据，本SDK只依赖stdlib。
# 函数用途: 安全打开一个路径节点并拒绝符号链接、文件多链接及节点身份替换。
def _protection_open_node(parent: int, name: str, *, directory: bool) -> int:
    before = os.stat(name, dir_fd=parent, follow_symlinks=False)
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    if directory:
        flags = getattr(os, "O_SEARCH", getattr(os, "O_PATH", os.O_RDONLY)) | os.O_NOFOLLOW | os.O_DIRECTORY
    descriptor = os.open(name, flags, dir_fd=parent)
    try:
        actual = os.fstat(descriptor)
        after = os.stat(name, dir_fd=parent, follow_symlinks=False)
        kind_ok = stat.S_ISDIR(actual.st_mode) if directory else stat.S_ISREG(actual.st_mode) and actual.st_nlink == 1
        if not kind_ok or not os.path.samestat(before, actual) or not os.path.samestat(after, actual):
            raise AgentsSourceProtectionError("PATH_AGENTS_SOURCE_PROTECTION_INVALID: unsafe node")
        return descriptor
    except BaseException:
        os.close(descriptor)
        raise


# LLM: 配置有界、来源只读身份，目录仅search/metadata；缺strict能力不能普通open降级，所有FD在异常时关闭。
# 函数用途: 返回严格路径链身份摘要及可选有界配置原字节，保持业务解析权威不变。
def _protection_file(path: Path, *, read_config: bool = False) -> tuple[bytes, str]:
    parent = descriptor = None
    try:
        if not _PROTECTION_FD_SUPPORTED or not hasattr(os, "O_NOFOLLOW") or not hasattr(os, "O_DIRECTORY"):
            raise AgentsSourceProtectionError("PATH_AGENTS_SOURCE_PROTECTION_INVALID: no strict FD support")
        directory_flags = getattr(os, "O_SEARCH", getattr(os, "O_PATH", os.O_RDONLY)) | os.O_NOFOLLOW | os.O_DIRECTORY
        parent = os.open(path.anchor, directory_flags)
        info = os.fstat(parent)
        chain = [(info.st_dev, info.st_ino)]
        for part in path.parts[1:-1]:
            child = _protection_open_node(parent, part, directory=True)
            os.close(parent)
            parent = child
            info = os.fstat(parent)
            chain.append((info.st_dev, info.st_ino))
        descriptor = _protection_open_node(parent, path.name, directory=False)
        info = os.fstat(descriptor)
        chain.append((info.st_dev, info.st_ino))
        raw = _protection_read_config(descriptor) if read_config else b""
        # 最后按整条原定位复核身份，不能因打开FD后目录被替换而解除原名称的保护。
        current = [(item.lstat().st_dev, item.lstat().st_ino) for item in (*reversed(path.parents), path)]
        if current != chain:
            raise AgentsSourceProtectionError("PATH_AGENTS_SOURCE_PROTECTION_INVALID: changed chain")
        return raw, sha256(json.dumps(chain, separators=(",", ":")).encode()).hexdigest()
    except (OSError, NotImplementedError, RuntimeError) as error:
        raise AgentsSourceProtectionError("PATH_AGENTS_SOURCE_PROTECTION_INVALID: unsafe path") from error
    finally:
        if descriptor is not None:
            os.close(descriptor)
        if parent is not None:
            os.close(parent)


# LLM: 重复JSON键不能由后值覆盖前值；此处仅验证保护需要的小型投影，不供应配置CAS或来源正文。
# 函数用途: 为保护层拒绝含重复键的控制记录。
def _protection_json_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    record: dict[str, object] = {}
    for key, value in pairs:
        if key in record:
            raise AgentsSourceProtectionError("PATH_AGENTS_SOURCE_PROTECTION_INVALID: duplicate key")
        record[key] = value
    return record


# LLM: owner身份只从可信home规范布局反推，不能接受配置自报的owner作为路径授权。
# 函数用途: 返回保护投影期望的canonical owner ID，不符合布局时明确拒绝。
def _protection_owner_id(home: Path) -> str:
    root = agent_home_root_for_owner(home)
    if root is None or owner_home_containing(home, root) != home:
        raise AgentsSourceProtectionError("PATH_AGENTS_SOURCE_PROTECTION_INVALID: owner layout")
    return home.relative_to(root / "owners").as_posix()


# LLM: 定位仅用于增加拒写；绝对规范路径、无..、跨owner/控制根拒绝，不展开环境变量或用户输入别名。
# 函数用途: 验证本地保护定位并保持配置的原始路径名称。
def _protection_locator(value: object, home: Path) -> Path:
    if type(value) is not str or not value or value.strip() != value or "\x00" in value or "\\" in value:
        raise AgentsSourceProtectionError("PATH_AGENTS_SOURCE_PROTECTION_INVALID: locator")
    path = Path(value)
    if not path.is_absolute() or str(path) != value or ".." in path.parts:
        raise AgentsSourceProtectionError("PATH_AGENTS_SOURCE_PROTECTION_INVALID: locator")
    root = agent_home_root_for_owner(home)
    if root is not None and _is_relative_to(path, root) and not _is_relative_to(path, home):
        raise AgentsSourceProtectionError("PATH_AGENTS_SOURCE_PROTECTION_INVALID: cross owner")
    return path


# LLM: 文件门/SDK原tuple[Path]合同不变；配置仍由下方同一只读投影验证，不加载正文/网络或改变配置/CAS。
# 函数用途: 给原调用方返回当前owner人格控制域与任意名本地来源的拒写路径。
def persona_protected_paths(owner_home: Path) -> tuple[Path, ...]:
    return tuple(item.path for item in _persona_protection_snapshot(owner_home))


# LLM: AgentsSourceRepository仍为唯一来源权威；按原读取/验证合同冻结完整record及identity，不再签发CAS或读取正文/网络。
#   配置源失踪不能降为默认缺失路径，默认AGENTS与配置定位重叠时也保留配置identity。
# 函数用途: 生成同一次保护投影的原名称、必需身份与本次权威控制记录快照，不另建业务配置系统。
def _persona_protection_snapshot(owner_home: Path) -> tuple[PersonaProtectedPath, ...]:
    home = Path(owner_home).expanduser().absolute()
    paths = {path: PersonaProtectedPath(path) for path in
             (*(home / name for name in _PERSONA_PROTECTION_NAMES), home / "persona")}
    config = home / "persona/agents_source.json"
    try:
        record = _protection_configuration(config, home)
        paths[config.parent] = PersonaProtectedPath(
            config.parent, configuration=tuple(sorted(record.items())) if record is not None else ())
        if record is None:
            return tuple(paths.values())
        if record["kind"] == "url":
            _protection_url(record)
            return tuple(paths.values())
        locator = _protection_locator(record["value"], home)
        if record["kind"] == "owner_default" and locator != home / "AGENTS.md":
            raise ValueError("default")
        _, actual_identity = _protection_file(locator)
        if record["identity"] != actual_identity:
            raise ValueError("identity changed")
        paths[locator] = PersonaProtectedPath(locator, actual_identity)
        return tuple(paths.values())
    except (OSError, ValueError, TypeError, UnicodeError, RecursionError) as error:
        raise AgentsSourceProtectionError("PATH_AGENTS_SOURCE_PROTECTION_INVALID: cannot safely project source") from error


# LLM: 平台使用前/返回前都复核原完整nofollow身份链，不能因已保存canonical字符串而接受换inode、失踪或symlink。
#   FD仅在本次验证内打开并关闭；这不是从argv构造直到bwrap内核bind的FD固定保证。
# 函数用途: 按同一原身份算法失败关闭已配置来源的后续身份变化。
def validate_persona_source_identity(path: Path, identity: str) -> None:
    _, actual = _protection_file(path)
    if actual != identity:
        raise AgentsSourceProtectionError("PATH_AGENTS_SOURCE_PROTECTION_INVALID: source identity changed")


# LLM: 复用原权威配置读取合同，只比较冻结record含原revision；坏JSON、切源、增代或缺配置变化都拒绝，不刷新旧值/另建CAS。
#   同一record的JSON排版不是新代次；此只读复核不保证返回后至内核bind无竞争，不触及许可或持久配置。
# 函数用途: 在平台保护返回前复核本次配置代次，配置变化不能因旧来源identity仍有效而漏检。
def validate_persona_configuration(item: PersonaProtectedPath) -> None:
    if item.configuration is None:
        return
    try:
        record = _protection_configuration(item.path / "agents_source.json", item.path.parent)
        current = tuple(sorted(record.items())) if record is not None else ()
        if current != item.configuration:
            raise AgentsSourceProtectionError("PATH_AGENTS_SOURCE_PROTECTION_INVALID: configuration changed")
    except (OSError, ValueError, TypeError, UnicodeError, RecursionError) as error:
        raise AgentsSourceProtectionError("PATH_AGENTS_SOURCE_PROTECTION_INVALID: cannot revalidate configuration") from error


# LLM: 保护路径包括控制域子树、源文件、原定位祖先和实际inode别名；不将整个业务workspace按子树拒写。
# 函数用途: 判断候选是否影响一个保护路径，目录祖先只拦节点自身而不拦正常同级业务文件。
def persona_path_is_protected(candidate: Path, protected: tuple[Path, ...]) -> bool:
    resolved = Path(candidate).expanduser().resolve(strict=False)
    for original in protected:
        target = original.resolve(strict=False)
        if (_relative_folded(resolved, target) is not None or _relative_folded(target, resolved) is not None):
            return True
        if _protection_same_inode(resolved, target):
            return True
    return False


def persona_process_protected_paths(owner_home: Path, *, all_owners: bool = False) -> tuple[Path, ...]:
    """进程的精确保护项。全权模式还须叠加布局规则，逐个挂载的平台使用完整投影。"""
    return tuple(item.path for item in persona_process_protection_snapshot(owner_home, all_owners=all_owners))


def persona_process_protection_snapshot(owner_home: Path, *, all_owners: bool = False) -> tuple[PersonaProtectedPath, ...]:
    return persona_process_projection(owner_home, all_owners=all_owners)[1]


def persona_process_projection(owner_home: Path, *, all_owners: bool, declared_homes: tuple[Path, ...] = (),
                               expected_layout: _PersonaOwnerMemo | None = None):
    """同一次观察得到布局代次和保护项。调用方另传的具体 owner 声明也要在使用前后核对。"""
    home = Path(owner_home)
    root = agent_home_root_for_owner(home) if all_owners else None
    if expected_layout is not None and expected_layout.owners.parent != root:
        raise AgentsSourceProtectionError("PATH_AGENTS_SOURCE_PROTECTION_INVALID: changed authority root")
    if root is None:
        return None, _persona_protection_snapshot(home)
    memo = expected_layout if expected_layout is not None else _process_owner_memo(root)
    return memo, _process_protection_items(home, (*memo.process_homes, *declared_homes))


def persona_mount_protection_snapshot(owner_home: Path, *, all_owners: bool) -> tuple[PersonaProtectedPath, ...]:
    """bwrap 无法按布局匹配挂载点，每次仍逐个核对目录、控制记录和配置来源身份。"""
    home = Path(owner_home)
    root = agent_home_root_for_owner(home) if all_owners else None
    homes = _persona_owner_homes(root) if root is not None else ()
    return _process_protection_items(home, homes)


def _process_protection_items(home: Path, others: tuple[Path, ...]) -> tuple[PersonaProtectedPath, ...]:
    homes = dict.fromkeys((home, *others))
    return tuple(dict.fromkeys(item for owner in homes for item in _persona_protection_snapshot(owner)))


def _persona_owner_homes(root: Path) -> tuple[Path, ...]:
    return _process_owner_memo(root).homes


def _process_owner_memo(root: Path) -> _PersonaOwnerMemo:
    memo = _current_persona_owner_memo(root)
    if memo.offenders:
        kind, _ = memo.offenders[0]
        reason = "owner symlink" if kind == "owner" else "owner directory"
        raise AgentsSourceProtectionError(f"PATH_AGENTS_SOURCE_PROTECTION_INVALID: {reason}")
    return memo


# LLM: 配置或全owner枚举不可读时不能猜任意文件名并放行；只拒写且无配置持久副作用。单owner仍按原判定逐次重核；
#   Full Access（owner_home为None）只挑与本次目标相关的owner逐次重核，见 _persona_write_decision。
# 函数用途: 为通用路径门返回人格或来源拒写结果，普通业务路径返回None。
def persona_write_decision(path: Path, agent_home_root: Path, owner_home: Path | None = None) -> PathAccessDecision | None:
    root = Path(agent_home_root)
    try:
        candidate = _canonical_host_path(Path(path).expanduser().resolve(strict=False), root)
    except (OSError, RuntimeError):
        return PathAccessDecision(False, "PATH_AGENTS_SOURCE_PROTECTION_INVALID", "无法安全枚举人格保护范围", str(root))
    return _persona_write_decision(candidate, root, owner_home)


# Linux UAPI 的 CLOCK_REALTIME_COARSE 是 5。用内核报告的一个粗时钟刻度，避免把用户态 CPU 计时频率当成 HZ。
_LINUX_CLOCK_REALTIME_COARSE = 5
_PERSONA_TICK_NS = round(1_000_000_000 * (
    time.clock_getres(_LINUX_CLOCK_REALTIME_COARSE) if sys.platform == "linux" else time.get_clock_info("time").resolution
))


@dataclass(frozen=True)
class _PersonaOwnerGroup:
    """原备忘按布局容器分组。同刻度复核时，其他容器的目录项和人格分类可以原样保留。"""
    homes: tuple[Path, ...]
    candidates: tuple[Path, ...]
    special: tuple[Path, ...]
    configured: tuple[Path, ...]
    linked: dict[tuple[int, int], Path]
    offenders: tuple[tuple[str, Path], ...]

    @cached_property
    def macos_alias_homes(self) -> tuple[Path, ...]:
        # 别名也跟随原分组复用，局部换代时不重新探测其他平台的宿主路径。
        declared = (*HOST_CONFIG_OWNER_PARTS, *_owner_state_parts(), *HOST_MANAGED_OWNER_STORE_PARTS)
        prefixes: dict[str, dict[str, None]] = {}
        for parts in declared:
            group = prefixes.setdefault(parts[0].casefold(), {})
            for end in range(1, len(parts) + 1):
                group[os.sep + os.path.join(*parts[:end])] = None
        return tuple(home for home in self.homes if any(
            os.path.islink(str(home) + suffix)
            for key in _declared_children(home, prefixes, str) for suffix in prefixes[key]
        ))


# LLM: 备忘不保存任何放行或拒写结论，只记下按布局找不到其保护的owner：来源配置投影出错或有保护路径在自家home之外、persona
#   不是目录、默认人格节点是符号链接或lstat出错、owner名折叠大小写后与local/users容器同名（这些每次仍走单owner原判定，修好即
#   自愈）；默认人格节点有多个硬链接时记inode到owner；枚举出错的布局项单列；owners及其各级上层目录的设备/inode用来把别名写法
#   映射回来；特殊owner与有来源配置的owner按折叠大小写的路径记下磁盘写法（canonical），核对记录归属时用。印记是owners与各层
#   布局容器的设备/inode/mtime/ctime。值不可变，按数据根整份替换，不加锁：并发重建得到同样结果，
#   旧印记的备忘会在下一次写时再重建。
# 类用途: 一个数据根下Full Access人格保护的owner备忘。
@dataclass(frozen=True, eq=False)
class _PersonaOwnerMemo:
    built_ns: int
    containers: tuple[Path, ...]
    stamp: tuple[tuple[int, ...] | None, ...]
    owners: Path
    owners_location: Path
    aliases: dict[tuple[int, int], Path]
    groups: dict[Path, _PersonaOwnerGroup]
    process_homes: tuple[Path, ...]
    special: tuple[Path, ...]
    canonical: dict[tuple[str, ...], Path]
    linked: dict[tuple[int, int], Path]
    offenders: tuple[tuple[str, Path], ...]

    def recent_directories(self) -> frozenset[Path] | None:
        """印记不同须按原规则换代。印记相同也可能在采集那一刻发生了第二次变化。"""
        if tuple(_persona_dir_stamp(path) for path in self.containers) != self.stamp:
            return None
        cutoff = self.built_ns - _PERSONA_TICK_NS
        # owners 直接下属的 local 和 providers 已按固定路径各自取印记；它本身没有账号条目。
        return frozenset(path for path, value in zip(self.containers, self.stamp)
                         if value is not None and max(value[2], value[3]) >= cutoff and path in self.groups)

    def is_current(self) -> bool:
        # 渲染后的核对只比较本次布局，不替下一次准入发布新备忘。
        recent = self.recent_directories()
        return recent is not None and all(
            _persona_owner_group(self.owners, directory) == self.groups[directory] for directory in recent
        )

    def owner_groups(self) -> Iterable[_PersonaOwnerGroup]:
        providers = self.owners / "providers"
        return (group for directory, group in self.groups.items() if directory != providers and group.homes)

    @property
    def home_groups(self) -> tuple[tuple[Path, ...], ...]:
        return tuple(group.homes for group in self.owner_groups())

    @cached_property
    def homes(self) -> tuple[Path, ...]:
        return tuple(chain.from_iterable(self.home_groups))

    @property
    def macos_alias_homes(self) -> tuple[Path, ...]:
        # 共同祖先本身有别名时必须保留全部实际目标。
        location = self.owners_location if sys.platform == "darwin" else self.owners.resolve(strict=False)
        if location != self.owners:
            return self.homes
        return tuple(home for group in self.owner_groups() for home in group.macos_alias_homes)


def _declared_children(directory: Path | int, candidates, name):
    """列名只排除缺失的首段。列举代价达到点查数量或涉及卷特有的等价名时直接查声明。"""
    try:
        entries = os.scandir(directory)
    # absent: 目录已移走，子项不存在。沙箱返回前仍由原布局印记复核。
    except (FileNotFoundError, NotADirectoryError):
        return ()
    except PermissionError:
        # 目录可搜索但不可列举时，仍按每个完整的声明路径查询。
        return candidates
    names = set()
    with entries:
        for index, entry in enumerate(entries, 1):
            if index >= len(candidates) or not entry.name.isascii():
                return candidates
            names.add(entry.name.casefold())
    if not names:
        return ()
    return (item for item in candidates if not (key := name(item)).isascii() or key.casefold() in names)


_persona_owner_memos: dict[Path, _PersonaOwnerMemo] = {}


# LLM: 入口已解析目标。每次写只看local/main、备忘里的特殊owner、目标所在owner、目标是布局上层时其下第一个owner、目标与
#   某owner默认人格节点同inode时的那个owner，各走一次原单owner判定。owners或任一布局容器的印记变化时重建备忘：新建、删除、换成
#   符号链接的owner都会改所在容器的时间，来源仓库提交配置后由persona_sources_changed改owners的时间。
#   已知差异：不经产品代码手工改别的owner的agents_source.json或来源文件、把已有默认人格节点换成符号链接或给它新建硬链接，要到
#   下一次布局变化、来源提交或进程重启才被看到；来源配置落盘与改时间之间的瞬间，与原判定"先查后写"之间的竞争同级；大小写敏感
#   卷上名为Users等写法的本地owner，其workspace下与默认节点同名的文件会被多拒（更严）。
#   每次写的代价是O(1)加特殊owner数K与平台数P：产品里每个owner的来源身份策略都拒绝自家home以外的本地来源
#   （PATH_OWNER_SCOPE_BLOCKED），K只来自坏配置、符号链接节点等异常状态；P是平台适配器个数（每个平台的users、groups容器）。
def _persona_write_decision(candidate: Path, root: Path, owner_home: Path | None) -> PathAccessDecision | None:
    if owner_home is not None:
        return _persona_home_write_decision(candidate, owner_home)
    try:
        memo = _current_persona_owner_memo(root)
        if memo.offenders:
            return PathAccessDecision(False, "PATH_AGENTS_SOURCE_PROTECTION_INVALID", "无法安全枚举人格保护范围", str(root))
        # 其他平台只沿用原 Full Access 人格门的目录身份比对。
        if sys.platform != "darwin":
            candidate = _canonical_host_path(candidate, root, memo)
        homes = _persona_relevant_homes(candidate, memo)
    except (AgentsSourceProtectionError, OSError, RuntimeError):
        return PathAccessDecision(False, "PATH_AGENTS_SOURCE_PROTECTION_INVALID", "无法安全枚举人格保护范围", str(root))
    for home in homes:
        decision = _persona_home_write_decision(candidate, home)
        if decision is not None:
            return decision
    return None


def _current_persona_owner_memo(root: Path) -> _PersonaOwnerMemo:
    previous = _persona_owner_memos.get(root)
    if previous is not None and (recent := previous.recent_directories()) is not None:
        if not recent:
            return previous
        memo = _build_persona_owner_memo(root, previous, recent)
    else:
        memo = _build_persona_owner_memo(root)
    _persona_owner_memos[root] = memo
    return memo


# LLM: 跟随符号链接取目录自身的设备、inode与时间：owners本身是链接时取其目标，来源提交改的也是目标的时间。
# 函数用途: 返回一个布局目录的变化印记，目录不存在返回None。
def _persona_dir_stamp(path: Path) -> tuple[int, ...] | None:
    try:
        info = os.stat(path)
    # absent: 布局层不存在就还没有这一层的owner；建出时它和上一层的印记都会变化，备忘随之重建。
    except (FileNotFoundError, NotADirectoryError):
        return None
    return (info.st_dev, info.st_ino, info.st_mtime_ns, info.st_ctime_ns)


def _persona_owner_group(owners: Path, directory: Path) -> _PersonaOwnerGroup:
    offenders: list[tuple[str, Path]] = []
    special: list[Path] = []
    configured: list[Path] = []
    linked: dict[tuple[int, int], Path] = {}
    if directory == owners / "local":
        main = directory / "main"
        homes = [main] if main.is_dir() else []
        for home in _persona_memo_directories(directory, offenders):
            if home.name in {"main", "users"}:
                continue
            homes.append(home)
            # 折叠大小写后与 local/users 同名的账号无法按布局找到，逐次核对。
            if home.name.casefold() == "users":
                special.append(home)
    else:
        homes = _persona_memo_directories(directory, offenders)
    if directory == owners / "providers":
        return _PersonaOwnerGroup(tuple(homes), (), (), (), {}, tuple(offenders))
    for home in homes:
        _classify_persona_owner(home, special, linked, configured)
    explicit = {owners / "local/main", *special, *configured, *linked.values()}
    candidates = tuple(home for home in homes if home in explicit)
    return _PersonaOwnerGroup(tuple(homes), candidates, tuple(special), tuple(configured), linked, tuple(offenders))


def _build_persona_owner_memo(root: Path, previous: _PersonaOwnerMemo | None = None,
                              recent: frozenset[Path] = frozenset()) -> _PersonaOwnerMemo:
    # 用采集开始时刻作下界。旧印记即使放了很久，也必须实际复核一次才能以新时刻继续使用。
    built_ns = time.time_ns()
    owners = root / "owners"
    providers = owners / "providers"
    containers = [owners, owners / "local", owners / "local/users", providers]
    if previous is None:
        known = {path: _persona_dir_stamp(path) for path in containers}
        aliases = {} if sys.platform == "darwin" else _host_directory_aliases(owners)
        location = owners.resolve(strict=False) if sys.platform == "darwin" else owners
    else:
        known = dict(zip(previous.containers, previous.stamp))
        aliases, location = previous.aliases, previous.owners_location
    groups: dict[Path, _PersonaOwnerGroup] = {}

    def collect(directory: Path) -> None:
        # 先取印记再读目录。复核时复用刚刚比对过的印记，新出现的平台要先登记两种作用域。
        if directory not in known:
            known[directory] = _persona_dir_stamp(directory)
        if previous is not None and directory in previous.groups and directory not in recent:
            groups[directory] = previous.groups[directory]
        else:
            groups[directory] = _persona_owner_group(owners, directory)

    for directory in containers[1:]:
        collect(directory)
    for provider in groups[providers].homes:
        for scope in ("users", "groups"):
            directory = provider / scope
            containers.append(directory)
            collect(directory)

    special = tuple(home for group in groups.values() for home in group.special)
    configured = tuple(home for group in groups.values() for home in group.configured)
    linked = {key: home for group in groups.values() for key, home in group.linked.items()}
    canonical: dict[tuple[str, ...], Path] = {}
    for home in (*special, *configured):
        canonical.setdefault(tuple(part.casefold() for part in home.parts), home)
    # 跨组硬链接仍按原枚举顺序取最后一户。只合并各组已选出的候选，稳定组不再逐户遍历。
    explicit = {owners / "local/main", *special, *configured, *linked.values()}
    return _PersonaOwnerMemo(
        built_ns=built_ns, containers=tuple(containers), stamp=tuple(known[path] for path in containers),
        owners=owners, owners_location=location, aliases=aliases, groups=groups,
        process_homes=tuple(home for group in groups.values() for home in group.candidates if home in explicit),
        special=special, canonical=canonical, linked=linked,
        offenders=tuple(item for group in groups.values() for item in group.offenders),
    )


# LLM: owners及其各级上层目录各记一次设备/inode（跟随符号链接），同一身份只留最深的写法；写入路径的某一级与其中之一相同
#   （目录别名、firmlink）时映射回这里的写法。
# 函数用途: 返回owners及其上层目录的别名表。
def _host_directory_aliases(owners: Path) -> dict[tuple[int, int], Path]:
    aliases: dict[tuple[int, int], Path] = {}
    for path in (owners, *owners.parents):
        stamp = _persona_dir_stamp(path)
        if stamp is not None:
            aliases.setdefault((stamp[0], stamp[1]), path)
    return aliases


# LLM: 缺目录为空，非目录或读不了的布局层、符号链接的owner目录记为错误项；scandir用d_type，
#   不对每个子项另做stat。
# 函数用途: 列出一层布局下的owner目录并收集错误项。
def _persona_memo_directories(directory: Path, offenders: list[tuple[str, Path]]) -> list[Path]:
    try:
        info = directory.lstat()
    # absent: 布局层不存在就没有这一层的owner。
    except FileNotFoundError:
        return []
    if not stat.S_ISDIR(info.st_mode):
        offenders.append(("layout", directory))
        return []
    found: list[Path] = []
    try:
        with os.scandir(directory) as entries:
            for entry in entries:
                if not _canonical_owner_segment(entry.name):
                    continue
                if entry.is_symlink():
                    offenders.append(("owner", Path(entry.path)))
                elif entry.is_dir():
                    found.append(Path(entry.path))
    except OSError:
        offenders.append(("layout", directory))
    return found


# LLM: special的owner每次写都走原单owner判定，坏配置照旧拒写、修好即自愈。persona存在但不是目录、默认节点是符号链接或lstat
#   出错的进special；有agents_source.json的按原只读投影核对一次：投影出错、或有保护路径在自家home之外（外部来源）的进special，
#   来源在自家home内的按布局就能找到，不进special。有配置的都记入configured（磁盘写法）。默认节点多硬链接只记inode，按需再走
#   原判定确认。
# 函数用途: 判定一个owner是否需要逐次重核，并收集其默认人格节点的硬链接inode与有配置的owner。
def _classify_persona_owner(home: Path, special: list[Path], linked: dict[tuple[int, int], Path],
                            configured: list[Path]) -> None:
    base = str(home)
    names: tuple[str, ...] = _PERSONA_PROTECTION_NAMES
    try:
        persona = os.lstat(os.path.join(base, "persona"))
    # absent: 缺persona目录就没有来源配置，与_protection_configuration的缺失分支相同。
    except FileNotFoundError:
        persona = None
    except OSError:
        special.append(home)
        return
    if persona is not None:
        if not stat.S_ISDIR(persona.st_mode):
            special.append(home)
            return
        names = ("persona/agents_source.json", *names)
    has_config = False
    for name in names:
        try:
            info = os.lstat(os.path.join(base, name))
        # absent: 缺配置即未配置来源；缺默认节点按路径保护，在owner自己的home内，由逐次重核覆盖。
        except FileNotFoundError:
            continue
        except OSError:
            special.append(home)
            return
        if name == "persona/agents_source.json":
            has_config = True
        elif stat.S_ISLNK(info.st_mode):
            special.append(home)
            return
        elif stat.S_ISREG(info.st_mode) and info.st_nlink > 1:
            linked[(info.st_dev, info.st_ino)] = home
    if not has_config:
        return
    configured.append(home)
    try:
        protected = _persona_protection_snapshot(home)
    # 投影出错的owner进special：每次写由原单owner判定重新投影并给出与原全量判定相同的拒写，这里不放行任何写入。
    except AgentsSourceProtectionError:
        special.append(home)
        return
    if any(_relative_folded(item.path, home) is None for item in protected):
        special.append(home)


def _canonical_host_path(path: Path, root: Path | None, memo: _PersonaOwnerMemo | None = None) -> Path:
    """resolve 后仍可能保留 firmlink、volfs 等目录别名。按最深的同一目录替换前缀，保留尚未创建的后缀。"""
    if root is None or (sys.platform != "darwin" and memo is None):
        return path
    owners = root / "owners"
    if memo is not None:
        if _relative_folded(path, memo.owners) is not None or _relative_folded(memo.owners, path) is not None:
            return path
    elif owners.is_relative_to(path):
        return path
    aliases = memo.aliases if memo is not None else None
    cursor = path
    while cursor is not None:
        ancestor = cursor
        cursor = ancestor.parent if ancestor.name else None
        try:
            info = os.stat(ancestor)
        # absent: 不存在或无权查看的路径段不可能是本进程可用的数据根别名，继续看上一级。
        except (FileNotFoundError, NotADirectoryError, PermissionError):
            continue
        if not stat.S_ISDIR(info.st_mode):
            continue
        identity = info.st_dev, info.st_ino
        if aliases is None:
            # volfs 可以从任意 owner 家目录甚至更深处进入。只对最近的现存目录核验一次 FD，
            # 用同一目录的磁盘写法接着向上找，保留文件名及尚未创建的部分。
            location = _verified_dir_location(ancestor)
            if location is not None and location[0] == identity:
                disk = Path(os.fsdecode(location[1]))
                if disk != ancestor and _admitted_directory_identity(disk) == identity:
                    path = disk.joinpath(*path.parts[len(ancestor.parts):])
                    ancestor = disk
                    cursor = disk.parent if disk.name else None
                if ancestor.is_relative_to(owners):
                    return path
            # 替换上级目录再移回数据根不会改 owners 印记。只核这条祖先链，冷读也不枚举 owner。
            aliases = _host_directory_aliases(owners)
        canonical = aliases.get(identity)
        if canonical is not None:
            if memo is None and canonical == owners:
                canonical = owners.resolve(strict=False)
            return canonical.joinpath(*path.parts[len(ancestor.parts):])
    return path


# LLM: 与原全量枚举一样先看local/main，再看目标所在owner（目标是某owner的人格节点时先给出专用工具提示，同原判定），然后是备忘里的
#   特殊owner、布局上层下的第一个owner和同inode的owner。大小写折叠去重，备忘记有磁盘写法的owner一律换成磁盘写法，记录归属按它核对。
# 函数用途: 返回本次写入需要逐个走原单owner判定的owner home。
def _persona_relevant_homes(candidate: Path, memo: _PersonaOwnerMemo) -> tuple[Path, ...]:
    parts = _relative_folded(candidate, memo.owners_location)
    if parts is not None and memo.owners_location != memo.owners:
        candidate = memo.owners.joinpath(*candidate.parts[len(memo.owners_location.parts):])
    main = memo.owners / "local/main"
    homes = [main] if main.is_dir() else []
    owner = _persona_candidate_home(candidate, parts)
    homes.append(owner)
    homes.extend(memo.special)
    if parts is None and _relative_folded(memo.owners, candidate) is not None:
        homes.append(_persona_first_home(memo.owners, ()))
    elif parts is not None and owner is None:
        homes.append(_persona_first_home(candidate, parts))
    if memo.linked:
        homes.append(_persona_linked_home(candidate, memo.linked))
    unique: dict[tuple[str, ...], Path] = {}
    for home in homes:
        if home is not None:
            key = tuple(part.casefold() for part in home.parts)
            unique.setdefault(key, memo.canonical.get(key, home))
    return tuple(unique.values())


# LLM: 与owner_home_containing同一布局，但local/users本身是容器不是owner；只认规范段名且确为真实目录的owner，同原枚举。
# 函数用途: 返回目标路径所在的owner home，不在任何owner里返回None。
def _persona_candidate_home(candidate: Path, parts: tuple[str, ...] | None) -> Path | None:
    if parts is None or len(parts) < 2:
        return None
    if parts[0] == "local":
        depth = 3 if parts[1] == "users" else 2
    elif parts[0] == "providers" and len(parts) >= 4 and parts[2] in {"users", "groups"} and _canonical_owner_segment(parts[1]):
        depth = 4
    else:
        return None
    if len(parts) < depth or not _canonical_owner_segment(parts[depth - 1]):
        return None
    home = _prefix_of(candidate, parts, depth)
    if depth == 2 and parts[1] == "main":
        return home if home.is_dir() else None
    try:
        info = os.lstat(home)
    # absent: owner目录不存在时原全量枚举里也没有它，目标不属于任何owner。
    except (FileNotFoundError, NotADirectoryError):
        return None
    return home if stat.S_ISDIR(info.st_mode) else None


# LLM: 目标是数据根、owners或布局容器本身时，原判定因其下任一owner的人格节点而拒写；这里只找第一个owner，scandir读到即停。
# 函数用途: 返回布局容器下的第一个owner home，没有返回None。
def _persona_first_home(directory: Path, parts: tuple[str, ...]) -> Path | None:
    if parts == ():
        return _persona_first_home(directory / "local", ("local",)) or _persona_first_home(directory / "providers", ("providers",))
    if parts == ("local",):
        main = directory / "main"
        if main.is_dir():
            return main
        return _persona_first_child(directory, {"main", "users"}) or _persona_first_child(directory / "users", set())
    if parts == ("local", "users"):
        return _persona_first_child(directory, set())
    if parts == ("providers",):
        try:
            entries = os.scandir(directory)
        # absent: providers层不存在就没有平台owner。
        except (FileNotFoundError, NotADirectoryError):
            return None
        with entries:
            for entry in entries:
                if _canonical_owner_segment(entry.name) and entry.is_dir(follow_symlinks=False):
                    home = _persona_first_home(Path(entry.path), ("providers", entry.name.casefold()))
                    if home is not None:
                        return home
        return None
    if parts[0] == "providers" and _canonical_owner_segment(parts[1]) and len(parts) == 2:
        return _persona_first_child(directory / "users", set()) or _persona_first_child(directory / "groups", set())
    if parts[0] == "providers" and _canonical_owner_segment(parts[1]) and len(parts) == 3 and parts[2] in {"users", "groups"}:
        return _persona_first_child(directory, set())
    return None


# LLM: 规范段名、非符号链接的真实目录才算owner，与原枚举一致；读到第一个就停。
# 函数用途: 返回一层布局下的第一个owner目录。
def _persona_first_child(directory: Path, skip: set[str]) -> Path | None:
    try:
        entries = os.scandir(directory)
    # absent: 这一层不存在就没有owner。
    except (FileNotFoundError, NotADirectoryError):
        return None
    with entries:
        for entry in entries:
            if entry.name not in skip and _canonical_owner_segment(entry.name) and entry.is_dir(follow_symlinks=False):
                return Path(entry.path)
    return None


# LLM: 只在备忘里有多硬链接的默认节点时调用：目标是同inode的普通文件才返回那个owner，再由原单owner判定确认。
# 函数用途: 返回与目标同inode的默认人格节点所属owner。
def _persona_linked_home(candidate: Path, linked: dict[tuple[int, int], Path]) -> Path | None:
    try:
        info = os.stat(candidate)
    # absent: 不存在的目标不会是任何已有人格节点的硬链接。
    except (FileNotFoundError, NotADirectoryError):
        return None
    if stat.S_ISREG(info.st_mode) and info.st_nlink > 1:
        return linked.get((info.st_dev, info.st_ino))
    return None


# 来源配置、治理策略和本地账号提交后保持 owners 访问时间，只推进修改时间。
# 按布局识别根，owner 或平台名本身也可能叫 owners。
def persona_sources_changed(owner_home: Path) -> None:
    home = Path(owner_home)
    for owners in home.parents:
        if owners.name == "owners" and owner_home_containing(home, owners.parent) == home:
            os.utime(owners, ns=(os.stat(owners).st_atime_ns, time.time_ns()))
            return


_owner_host_link_memos: dict[Path, tuple[tuple[object, ...], dict[tuple[int, int], tuple[Path, ...]]]] = {}


# LLM: 宿主文件与目标同inode时两者链接数相同，所以只需记下各owner配置与运行状态声明文件里链接数>=2的那些，同一inode按原枚举
#   顺序保留全部声明路径；用时排除目标自己并按当前身份复核（宿主原子替换后旧inode不再算宿主文件）。与人格备忘同一失效信号
#   （owners与各层布局容器的印记、offenders与owner集合），只在遇到多链接目标时才建立（owner 12-18「不要有O(N)那些」）。
# 函数用途: 返回各owner宿主配置与运行状态文件中有多个链接者的inode表。
def _owner_host_links(agent_home_root: Path) -> dict[tuple[int, int], tuple[Path, ...]]:
    memo = _current_persona_owner_memo(agent_home_root)
    state_key = (memo.stamp, memo.offenders, memo.home_groups)
    cached = _owner_host_link_memos.get(agent_home_root)
    if cached is not None and cached[0] == state_key:
        return cached[1]
    links: dict[tuple[int, int], list[Path]] = {}
    declared = (*HOST_CONFIG_OWNER_PARTS, *_owner_state_file_parts())
    for home in _existing_owner_homes(agent_home_root):
        for item in (path for parts in declared for path in _files_at(home.joinpath(*parts))):
            try:
                info = item.stat()
            # absent: 列出后被宿主原子替换或删除的文件，已不是这个名字下的宿主文件。
            except FileNotFoundError:
                continue
            if info.st_nlink > 1:
                links.setdefault((info.st_dev, info.st_ino), []).append(item)
    table = {key: tuple(paths) for key, paths in links.items()}
    _owner_host_link_memos[agent_home_root] = (state_key, table)
    return table


# LLM: 已有严格FD；最多512KiB+1判断超限，不无界读，不静默裁剪，返回只读保护投影的原字节。
# 函数用途: 有界读回来源控制记录。
def _protection_read_config(descriptor: int) -> bytes:
    size = os.fstat(descriptor).st_size
    if size > AGENTS_PROTECTION_CONFIG_MAX_BYTES:
        raise AgentsSourceProtectionError("PATH_AGENTS_SOURCE_PROTECTION_INVALID: oversized config")
    raw = b""
    while len(raw) <= AGENTS_PROTECTION_CONFIG_MAX_BYTES:
        chunk = os.read(descriptor, min(max(size - len(raw), 4095), AGENTS_PROTECTION_CONFIG_MAX_BYTES - len(raw)) + 1)
        if not chunk:
            return raw
        raw += chunk
    raise AgentsSourceProtectionError("PATH_AGENTS_SOURCE_PROTECTION_INVALID: oversized config")


# LLM: 缺配置只能在persona目录自身非链接且文件确实不存在时成立；其它异常由上层失败关闭。
# 函数用途: 安全取得配置保护投影，缺失返回None。
def _protection_configuration(config: Path, home: Path) -> dict | None:
    try:
        control_info = config.parent.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISDIR(control_info.st_mode):
        raise AgentsSourceProtectionError("PATH_AGENTS_SOURCE_PROTECTION_INVALID: persona directory")
    try:
        config.lstat()
    except FileNotFoundError:
        return None
    raw, _ = _protection_file(config, read_config=True)
    record = json.loads(raw.decode("utf-8"), object_pairs_hook=_protection_json_object)
    _protection_validate_record(record, home)
    return record


# LLM: 只验证拒写投影，不能供应业务配置/CAS或授权；字段及精确类型不因拆分放宽。
# 函数用途: 核对来源配置的owner、schema、代次和定位类型。
def _protection_validate_record(record: dict, home: Path) -> None:
    if type(record) is not dict or set(record) != _AGENTS_PROTECTION_KEYS:
        raise ValueError("fields")
    if type(record["owner"]) is not str or record["owner"] != _protection_owner_id(home):
        raise ValueError("owner")
    if type(record["schema_version"]) is not int or record["schema_version"] != 1:
        raise ValueError("schema")
    if type(record["revision"]) is not int or record["revision"] <= 0:
        raise ValueError("revision")
    if type(record["updated_by"]) is not str or not record["updated_by"].strip():
        raise ValueError("actor")
    if type(record["updated_at"]) is not float or not math.isfinite(record["updated_at"]) or record["updated_at"] <= 0:
        raise ValueError("time")
    if type(record["kind"]) is not str or record["kind"] not in {"owner_default", "local_path", "url"}:
        raise ValueError("kind")
    identity = record["identity"]
    if record["kind"] != "url" and (type(identity) is not str or len(identity) != sha256().digest_size * 2
                                     or any(char not in "0123456789abcdef" for char in identity)):
        raise ValueError("identity")


# LLM: 网络来源不额外保护本地正文，但坏URL或非空本地identity不能被当合法保护投影。
# 函数用途: 严格核验URL配置所需的拒写元数据。
def _protection_url(record: dict) -> None:
    if type(record["value"]) is not str or record["value"].strip() != record["value"]:
        raise ValueError("url")
    url = urlsplit(record["value"])
    if url.scheme != "https" or not url.hostname or url.username or url.password or url.fragment or record["identity"] != "":
        raise ValueError("url")


# LLM: 缺文件仅不能证明inode别名；原路径及祖先保护已由调用方独立比较，不因此解除它们。
# 函数用途: 判断两定位是否是同一个实际文件。
def _protection_same_inode(candidate: Path, target: Path) -> bool:
    try:
        return os.path.samestat(candidate.stat(), target.stat())
    except OSError:
        return False


# LLM: 单owner只读保护投影每次重新加载；坏配置拒绝基础写，不缓存许可或推进epoch。
# 函数用途: 给一份owner来源返回拒写结果，普通业务文件返回None。
def _persona_home_write_decision(path: Path, home: Path) -> PathAccessDecision | None:
    try:
        protected = persona_protected_paths(home)
        is_protected = persona_path_is_protected(path, protected)
    except (AgentsSourceProtectionError, OSError, RuntimeError):
        return PathAccessDecision(False, "PATH_AGENTS_SOURCE_PROTECTION_INVALID",
                                  "AGENTS来源保护无法安全核验；本次未写入，请由宿主修复来源配置或文件身份。", str(home))
    if not is_protected:
        return None
    return PathAccessDecision(False, "PERSONA_WRITE_REQUIRES_TOOL",
                              "人格、persona控制域及已配置AGENTS来源不能用基础文件或命令修改；"
                              "USER请使用 update_persona target=user（无需用户确认），AGENTS请使用 /agents 显式预览确认，"
                              "SOUL请使用 update_persona target=soul 用户确认链。", str(home))


def business_aggregate_paths(owner_home: Path) -> tuple[Path, ...]:
    """仅规范owner宿主聚合布局；不屏蔽data/workspace或工程里的同名memory。"""
    # data/tool_operation_results 是 runtime.db 外置的工具结果正文（S2-5），与 runtime.db 同属聚合，只经业务读方还原。
    parts = (("memory",), ("memory.md",), ("memory-hot.md",), ("memory_archive",),
             ("sessions",), ("conversations",), ("compact",), ("workspace", "runtime"),
             ("data", "telemetry"), ("logs",), ("audit",),
             ("artifacts", "business"), ("data", "business"), ("data", "tool_operation_results"))
    return (*(owner_home.joinpath(*item) for item in parts),
            *(owner_home / ("runtime.db" + suffix) for suffix in ("", *SQLITE_SIDECAR_SUFFIXES)))


def business_aggregate_paths_from_boundary(boundary: object) -> tuple[Path, ...]:
    """只接宿主冻结且与原canonical owner一致的标记；模型参数不参与。"""
    if not isinstance(boundary, dict):
        return ()
    owner = _aggregate_lexical_root(boundary.get("canonical_owner_home_root"))
    selected = _aggregate_lexical_root(boundary.get("business_aggregate_owner_root"))
    return business_aggregate_paths(owner) if owner is not None and selected == owner else ()


def _aggregate_lexical_root(value: object) -> Path | None:
    """根来自宿主canonical owner的固定布局；不逐工具realpath数十个相同派生地址。"""
    if not isinstance(value, (str, Path)) or not str(value):
        return None
    root = Path(value)
    return root if root.is_absolute() and ".." not in root.parts else None


def _foreground_task_record(path: Path, root: Path) -> bool:
    home = owner_home_containing(path, root)
    task = task_root_containing(path, home) if home is not None else None
    return task is not None and _declared_root_containing(path, task, HOST_STATE_TASK_PARTS) is not None


def retained_host_exclusive_paths(paths, root, *, config=None, foreground_admin_full_access=False):
    """只移除本次声明的配置来源；业务聚合与自定义隐藏根保留。"""
    if foreground_admin_full_access is not True or root is None:
        return tuple(paths)
    declared = set(host_exclusive_paths(root, None))
    if config is not None:
        # 自定义隐藏根即使与配置重叠也保持更窄的显式边界。
        custom = {Path(value).expanduser().resolve(strict=False) for value in getattr(config, 'host_exclusive_path_roots', ()) or ()}
        declared.update(set(configured_host_source_paths(config)) - custom)
        declared.difference_update(custom)
    return tuple(path for path in paths if Path(path).resolve(strict=False) not in declared)


def _component_except(names: tuple[str, ...]) -> str:
    # POSIX ERE 无前瞻：逐前缀允许有限禁名之外的全部组件。
    prefixes = {name[:size] for name in names for size in range(len(name) + 1)}
    branches = []
    for prefix in sorted(prefixes):
        following = ''.join(sorted({name[len(prefix)] for name in names if name.startswith(prefix) and len(name) > len(prefix)}))
        if prefix and prefix not in names:
            branches.append(re.escape(prefix))
        branches.append(re.escape(prefix) + (f"[^{following}/][^/]*" if following else "[^/]+"))
    return '(' + '|'.join(branches) + ')'


def _macos_non_main_owner_prefix(root: Path) -> str:
    return re.escape(str(root.resolve(strict=False) / 'owners')) + '/(local/users/[^/]+|local/' + _component_except(('main', 'users')) + '|providers/[^/]+/(users|groups)/[^/]+)'


def _foreground_other_owner_patterns(prefix: str) -> tuple[str, ...]:
    managed = '|'.join(re.escape('/'.join(item)) for item in HOST_MANAGED_OWNER_STORE_PARTS)
    return (*(_macos_readonly_chunk(prefix, [atom]) for atom in _macos_readonly_atoms()),
            f"^{prefix}/({managed})(/|$)")


def _canonical_owner_segment(name: str) -> bool:
    # 与OwnerIdentity的safe_path_segment原样映射相同；本模块也发布为无宿主依赖SDK，保持纯路径判断。
    # 点/横线/下划线边缘在canonical编码中会消失，故产品辅助目录不属于owner，未知合法编号仍受保护。
    return bool(name) and name == name.strip('.-_/') and all(char.isalnum() or char in {'_', '-', '.'} for char in name)
