# LLM: 宿主材料采集与纯渲染分开；主会话沟通和self_map沿原开关作软指导，不解析正文或授新权限；请求/容量同源，渲染不读盘刷新。
# 模块用途: 冻结主子代理提示材料并生成模型输入；普通主会话可追加沟通指导，能力清单仍由模型读取事实后说明。
from __future__ import annotations

"""主智能体使用的 prompt 拼装器。

这个模块的职责很纯粹：
把系统人格、相关记忆、动态规则、工具目录、候选工具详情、用户任务和工具执行记录
按固定顺序拼成模型真正看到的上下文。

顺序设计不是随便排的：
- 前面先放人格和长期规则，保证回答风格稳定
- 中间放记忆和工具信息，帮助模型理解'这次该怎么做'
- 没有工具记录时，最后放用户任务，让模型聚焦当前问题
- 已经有工具记录时，最后放工具记录和继续指令，让模型从最新工具结果往下走
"""

import hashlib
import logging
import re
import threading
from collections import Counter, OrderedDict
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ..capability.persona_repository import PersonaRepository, PersonaRepositoryError
from ..common import agent_time, step_looks
from ..common.config_paths import PACKAGE_ROOT
from ..common.nofollow_fs import NoFollowPathError, open_user_binary
from ..common.step_looks import step_real_path
from ..common.text_spans import replace_spans
from ..path_access_policy import PathAccessPolicy
from ..settings import AgentConfig
from ..settings.defaults import context_window_or_default
from ..user_space.approval_mode import is_permission_admin
from .cache_layout import CacheStructuredPrompt, prompt_cache_layout
from .memory_context import MemoryContextOptions, memory_context_text
from .runtime_injection import (
    InjectionValue,
    freeze_runtime_injections,
    runtime_injection_sections,
    runtime_injection_texts,
)
from .thread_persona import (
    RenderedPersonaSections,
    ThreadPersonaScope,
    _hot_persona_epoch_state,
    freeze_thread_persona,
)

if TYPE_CHECKING:
    # 循环导入根修: builder 被 prompting_parts/__init__ 顶层加载,而 memory_store/__init__
    # → retention_apply → conversation 链又回 prompting_parts。MemoryRecord 只在类型注解用
    # (__future__ annotations 延迟求值),运行时无需解析 → TYPE_CHECKING 下 import 打破回环。
    from ..memory_store import MemoryRecord

_BUILTIN_PROMPT_PREFIX = "builtin:"
_LEGACY_DEFAULT_PROMPT = "prompts/default.md"
_BUILTIN_PROMPT_TEXT_CACHE: dict[str, str] = {}
_BUILTIN_PROMPT_CACHE_LOCK = threading.Lock()
# 内置提示词文本缓存最大条目数上限
_BUILTIN_PROMPT_CACHE_MAX_ENTRIES = 64
_PROMPT_FILE_REFUSED = ("这个提示文件没有读取：它不在这位用户自己的目录里。"
                        "请告诉用户，把文件放进自己的工作区再添加，或者直接把内容发过来。")
_HTML_COMMENT_RE = re.compile(r"<!--.*?-->", flags=re.DOTALL)
_MULTI_NEWLINE_RE = re.compile(r"\n{3,}")
_SKILL_CATALOG_DEGRADED = "# Available Skills\n- catalog_state: degraded (skill_search 仍可按需检索与读取)"
# 选择模式下 Skill 索引位置的固定发现说明；选中名卡另进动态推荐段。
_SKILL_DISCOVERY_NOTE = ("# Skill Discovery\n当前授权 Skill 可用 skill_search(action=search) 按需求检索；"
                         "使用前用 action=get 和返回的稳定 skill_id 读取正文。")
# 沟通节奏只交给主模型判断；不创建计时器、额外采样或机器完成门，也不要求逐工具重复说明。
_ASSISTANT_PROGRESS_GUIDANCE = (
    "执行中沟通：复杂执行任务开始时，用一两句说明第一步；有新发现、调整方向或重要编辑、验证前，"
    "简短说明已确认的发现和下一步，并在同一响应中发出下一步工具调用。"
    "不为汇报额外请求模型，不机械地每个工具前说一句，不重复空话。"
    "说明只能基于真实上下文，不把工具名、计时心跳或内部思考当作过程说明。"
    "仍有可推进的工作时，说明后在同一轮继续调用相应工具，不把进度句当作最终交付。"
    "普通短问答或单次小读取不强制过程说明；用户要求安静或少说时尊重其要求。"
)
# Level0仅此一处注入；普通与Compact共用原开关，不拼库存或以目录代替授权。长度用离线估算器守卫，不冒充供应商精确token。
SELF_MAP_GUIDANCE = (
    "自身self_map()总览→section/item。tools/skills数量核counts/完整性，名卡/推荐/展开/本页非总量，未知说未核实。"
    "items列名称用途，数量非清单，回执非用户已见；unknown/partial非0/没有。循next_read、准确path不重拼cwd；目录非授权/执行/外部或完成证据。"
    "self_map(section=...)：settings压缩比例/闲置设置→compact_policy/user_config；"
    "schedules监控定时/同通道顺延/多通道双线告警→schedule；"
    "remote_peers远端别名单向告警复测→remote_agent_push；"
    "assets技能/包/脚本/数据源→skill_search；schema→tool_search。"
)


# LLM: 字段只属于本次build；Skill名卡和self_map实际可用资格只影响展示，不修改共享状态或替代执行授权。
# 类用途: 把工具段落、Skill名卡及本次实际可用的自我目录入口传给prompt，None保留原布局。
@dataclass
class ToolSections:
    """Bundle for PromptBuilder.build tool-related parameters."""

    tool_catalog_section: str = ""
    tool_recommendations_section: str = ""
    tool_context: list[str] | None = None
    execution_facts_section: str = ""
    # native tool_use 下工具往返由原生 messages 携带，prompt 不再折入 tool_context 文本
    # （避免文本+原生双份重复）。text 协议默认 False，行为不变。
    native_tool_use: bool = False
    self_map_available: bool = False
    # 召回信封省略提示指向的查看工具（memory_search / remember / 空串只报条数）；默认保持旧提示。
    memory_inspect_tool: str = "memory_search"
    selected_skill_ids: tuple[str, ...] | None = None
    required_skill_ids: tuple[str, ...] = ()
    in_use_method_ids: tuple[str, ...] = ()


# LLM: 请求携带宿主已提交的线程人格断点及一次性可信贡献器；成功准备后贡献物化进inject，候选副本不回读宿主。
# 类用途: 汇总本次提示输入与可选线程冻结事实，无线程时仍每次现读人格。
@dataclass
class PromptBuildRequest:
    """bundle for PromptBuilder.build inputs."""

    user_prompt: str
    memories: list[MemoryRecord]
    inject: list[InjectionValue] | None = None
    prompt_files: list[str] | None = None
    tools: ToolSections | None = None
    system_prompt_override: str | None = None
    context_scope: str = "default"
    workspace_context_override: str | None = None
    # 回合触发类型（agent_core/runtime/turn_trigger.TurnTrigger）；生命周期唤醒时当前回合以“# Host Event”开头。
    turn_trigger: object | None = None
    thread_persona: ThreadPersonaScope | None = None
    # 成功准备后清空；要采集新的宿主快照须使用新的请求或显式重新安装贡献器。
    contributors: tuple[PromptContributor, ...] = ()
    clock_context_override: str | None = None
    # RF-W5：本 run 冻结的稳定段；给出时 prepare_render_input 直接沿用，不再逐轮重读提示文件、方法目录或配置。
    stable_sections: StablePromptSections | None = None


# LLM: RF-W5（20-TUI P1-6）：原生缓存固定前缀（system/owner/dynamic/tool_catalog）逐 run 只算一次；同一 run 内后续轮次
#   及由同一准备输入派生的 Compact 摘要面/容量候选共用同一对象，字节一致。run 中途改动的提示文件、方法目录或配置由下一个
#   run 采纳（与 Skill 快照、工具目录的逐 run 冻结一致）。dynamic_parts 只供逐组件摘要诊断，不参与渲染。
# 类用途: 冻结一次 run 的稳定提示段及其组件来源。
@dataclass(frozen=True)
class StablePromptSections:
    system_prompt: str
    owner_scope: str
    dynamic: str
    tool_catalog: str
    deployment_context: str = ""
    dynamic_parts: tuple[tuple[str, str], ...] = ()
    # 线程缓存段冻结后 Skill/方法索引与工具目录的行变化说明；不属于固定前缀，只进动态尾巴（prompt.catalog_updates）。
    catalog_updates: str = ""


PromptContributor = Callable[[PromptBuildRequest], tuple[InjectionValue, ...]]


# LLM: 内部过渡参数包，用于在旧式平铺调用参数与PromptBuildRequest之间无损桥接，不对外暴露。
# 类用途: 承载PromptBuilder.build平铺调用参数并转换为统一构建请求。
@dataclass(frozen=True)
class _PromptBuildFields:
    user_prompt: str
    memories: list[MemoryRecord] | None
    inject: list[InjectionValue] | None
    prompt_files: list[str] | None
    tools: ToolSections | None
    system_prompt_override: str | None
    context_scope: str
    workspace_context_override: str | None
    clock_context_override: str | None = None


# LLM: 所有字段均为已采集的值；注入片段按原位置冻结，不解析正文识别来源，不另存合并副本。
# 空字符串是显式空材料；纯渲染不得再读取配置、文件、时钟或 Router，修改布局须同步请求投影测试。
# 类用途: 冻结完整提示及易变部署事实，让宿主只替换自己拥有的片段，真实发送与容量检查共用格式化器。
@dataclass(frozen=True)
class PromptRenderInput:
    system_prompt: str
    memory_text: str
    owner_scope: str
    dynamic: str
    workspace_context: str
    injection_fragments: tuple[InjectionValue, ...]
    tool_catalog: str
    recommendations: str
    execution_facts: str
    user_prompt: str
    task_and_transcript: str
    native_tool_use: bool
    # 只决定当前回合开头用“# User Task”还是“# Host Event”；None 保持原格式与字节。
    turn_trigger: object | None = None
    persona_updates: str = ""
    deployment_context: str = ""
    prompt_runtime_snapshots_enabled: bool = True
    clock_context: str = ""
    # RF-W5：稳定前缀各组件的 (名称, sha256 前 16 位)，只供缓存诊断；不进入任何渲染正文。
    stable_components: tuple[tuple[str, str], ...] = ()
    # 线程缓存段冻结之后的目录行变化说明；只在原生动态尾巴渲染，空串不产生分段。
    catalog_updates: str = ""

    # LLM: 冻结调用方容器，片段包括空串和内嵌换行；不得按正文去重或猜测历史来源。
    # 函数用途: 避免准备完成后修改原注入列表影响当前请求，只有新候选可以显式替换片段。
    def __post_init__(self) -> None:
        object.__setattr__(self, "injection_fragments", freeze_runtime_injections(self.injection_fragments))

    # LLM: 只从唯一片段元组派生原 join 字节；不读状态、不做缓存或有副作用的准备。
    # 函数用途: 向文本与原生 renderer 提供原有合并文本，保留分段前的模型输入格式。
    @property
    def injected(self) -> str:
        return "\n".join(runtime_injection_texts(self.injection_fragments))


# LLM: builder 可供并发请求复用；准备阶段只采集本次材料，纯格式化共享 render_prepared_prompt，不在实例挂临时状态。
# 类用途: 读取原配置和授权名卡后冻结提示材料；Skill 正文仍通过工具按需读取。
class PromptBuilder:
    """负责构造每一轮发给模型的完整 prompt。"""

    # LLM: 构造阶段仅绑定配置、工作区根、owner路径与快照引用，不发起文件写入或外部请求。
    # 函数用途: 初始化提示词构建器并规范化有效工作区根列表。
    def __init__(
        self,
        config: AgentConfig,
        root: Path,
        home_paths: Any | None = None,
        workspace_root: Path | None = None,
        persona_repository: PersonaRepository | None = None,
    ):
        self.config = config
        self.root = root
        self.home_paths = home_paths
        self.persona_repository = persona_repository
        self._persona_projection = None
        if (
            self.persona_repository is None
            and home_paths is not None
            and any(
                getattr(home_paths, attr, None)
                for attr in ("owner_agents_md", "owner_soul_md", "owner_user_md")
            )
        ):
            self.persona_repository = PersonaRepository.from_home_paths(home_paths)
        # root 仍只负责解析 prompt 文件；workspace_root 是模型相对路径和写入落点的唯一事实。
        self.workspace_root = workspace_root or root
        self._prewarm_builtin_prompt_cache()

    def _prewarm_builtin_prompt_cache(self) -> None:
        try:
            default_builtin = _builtin_prompt_root() / _LEGACY_DEFAULT_PROMPT
            if default_builtin.is_file():
                text = default_builtin.read_text(encoding="utf-8").replace("\r\n", "\n").replace("\r", "\n")
                with _BUILTIN_PROMPT_CACHE_LOCK:
                    key = f"{_BUILTIN_PROMPT_PREFIX}{_LEGACY_DEFAULT_PROMPT}"
                    if len(_BUILTIN_PROMPT_TEXT_CACHE) >= _BUILTIN_PROMPT_CACHE_MAX_ENTRIES and key not in _BUILTIN_PROMPT_TEXT_CACHE:
                        _BUILTIN_PROMPT_TEXT_CACHE.pop(next(iter(_BUILTIN_PROMPT_TEXT_CACHE)))
                    _BUILTIN_PROMPT_TEXT_CACHE[key] = text
        except OSError:
            pass

    # LLM: 按解析后的真实路径与原始字节 SHA-256 去重；保留首次顺序、来源标签及必需资源缺失错误。
    # 函数用途: 同一提示文件在配置、相对/绝对路径、symlink 与 builtin 别名中只注入一次。
    def read_prompt_files(self, extra_files: list[str] | None = None, *, include_config: bool = True, scope: str = "default") -> list[str]:
        """读取动态 prompt 文件并拼接内容。

        scope="isolated" 时跳过项目级 prompt 文件，只读取 caller 显式传入的 extra_files。"""

        from hashlib import sha256

        chunks: list[str] = []
        skip_project_files = _is_isolated_scope(scope)
        configured = [] if (not include_config or skip_project_files) else self.config.prompt_files
        asked = extra_files or []
        seen: set[tuple[str, str]] = set()
        for index, name in enumerate([*configured, *asked]):
            path, source, required = _resolve_prompt_file(self.root, str(name))
            is_builtin = source.startswith(_BUILTIN_PROMPT_PREFIX)
            by_asker = index >= len(configured) and not is_builtin
            if by_asker and not self._asker_may_read(path):
                chunks.append(f"# Prompt File: {name}\n{_PROMPT_FILE_REFUSED}")
                continue
            text: str | None = None
            raw: bytes | None = None
            try:
                if path.is_file():
                    raw = _asked_file_bytes(path) if by_asker else path.read_bytes()
                    text = raw.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n")
                    if is_builtin:
                        with _BUILTIN_PROMPT_CACHE_LOCK:
                            if len(_BUILTIN_PROMPT_TEXT_CACHE) >= _BUILTIN_PROMPT_CACHE_MAX_ENTRIES and source not in _BUILTIN_PROMPT_TEXT_CACHE:
                                _BUILTIN_PROMPT_TEXT_CACHE.pop(next(iter(_BUILTIN_PROMPT_TEXT_CACHE)))
                            _BUILTIN_PROMPT_TEXT_CACHE[source] = text
            except OSError:
                text = None
                raw = None

            if text is None and is_builtin:
                with _BUILTIN_PROMPT_CACHE_LOCK:
                    text = _BUILTIN_PROMPT_TEXT_CACHE.get(source)

            if text is None:
                if required:
                    raise FileNotFoundError(f"内置 prompt 资源不存在: {source} ({path})")
                continue

            digest = sha256(raw if raw is not None else text.encode("utf-8")).hexdigest()
            identity = (str(step_real_path(path)), digest)
            if identity in seen:
                continue
            seen.add(identity)
            chunks.append(f"# Prompt File: {source}\n" + text)
        return chunks

    # LLM: 请求里点名的提示文件，按点名的人自己的读取范围裁决，与读文件工具同一条墙；管理员本来就能读整机，配置里写的由管理员决定，都照旧。
    # 函数用途: 发起请求的人能不能读这个提示文件。
    def _asker_may_read(self, path: Path) -> bool:
        home = self.home_paths
        if home is None or is_permission_admin(home):
            return True
        wall = PathAccessPolicy.from_values(owner_scope_root=home.owner_home_dir, agent_home_root=home.root)
        return wall.check(path).allowed

    # LLM: 原调用方仍走同一准备顺序；真正格式化只在 render_prepared_prompt，容量投影不得复制此布局。
    # 函数用途: 按原配置读取动态材料并生成完整提示，保留 Skill 选择、缓存分段及文本输出字节。
    def build(
        self,
        user_prompt: str = "",
        memories: list[MemoryRecord] | None = None,
        *,
        request: PromptBuildRequest | None = None,
        inject: list[InjectionValue] | None = None,
        prompt_files: list[str] | None = None,
        tools: ToolSections | None = None,
        system_prompt_override: str | None = None,
        context_scope: str = "default",
        workspace_context_override: str | None = None,
        clock_context_override: str | None = None,
    ) -> str:
        """拼出完整 prompt。

        当前 prompt 把工具信息拆成两层：
        - `tool_catalog_section`：常驻的工具目录，告诉模型'你手里有什么工具'
        - `tool_recommendations_section`：按当前任务筛出来的少量候选详情，告诉模型'这次大概率该用谁'"""

        request = _prompt_build_request(
            request,
            _PromptBuildFields(
                user_prompt,
                memories,
                inject,
                prompt_files,
                tools,
                system_prompt_override,
                context_scope,
                workspace_context_override,
                clock_context_override,
            ),
        )
        return render_prepared_prompt(self.prepare_render_input(request))

    # LLM: canonical system 包括 override 共用可关闭的查询复查软指导；保持文件、persona、Skill、时钟原采集顺序，
    #   self_map只追加固定入口指引，必须开关与本次实际可用资格同时成立，不读取目录；动态库存不进system。
    #   注入列表复制为元组，部署路径只采集到动态事实；纯投影只消费返回值，回合触发类型原样冻结。
    #   主会话沟通只在既有非隔离范围按配置追加固定软指导，保留override且不改变子代理/辅助表达职责或执行终态。
    #   宿主贡献器成功准备后物化回当前请求并清空；原无贡献器请求不改，复制后的容量候选只消费冻结片段。
    # 函数用途: 冻结材料与当前部署位置；task_local不采集Owner目录教程/开发说明，仍保留归属边界与工作区事实。
    def prepare_render_input(self, request: PromptBuildRequest) -> PromptRenderInput:
        _tools = request.tools or ToolSections()
        task_local = _is_task_local_context(request.context_scope)
        memory_text = _memory_text([] if task_local else request.memories,
                                   MemoryContextOptions(_tools.memory_inspect_tool,
                                                        str(getattr(self.config, "timezone", "") or "")))
        persona, updates = _prepared_persona(self, request, task_local)
        stable = request.stable_sections
        if stable is None:
            stable = self._stable_sections(request, persona)
        elif request.thread_persona and stable.dynamic_parts:
            # 上一步冻结的提示段可能已经撤权。仅换掉人格部分，正文与组件摘要必须同时更新。
            parts = tuple((key, "\n".join(persona) if key == "dynamic.persona" else text)
                          for key, text in stable.dynamic_parts)
            if parts != stable.dynamic_parts:
                stable = replace(stable, dynamic_parts=parts, dynamic="\n".join(text for _, text in parts if text))
        system_prompt, owner_scope, dynamic = stable.system_prompt, stable.owner_scope, stable.dynamic
        deployment_context = stable.deployment_context
        injection_fragments = request.inject if request.inject is not None else ()
        contributors = request.contributors
        if contributors:
            injection_fragments = freeze_runtime_injections(injection_fragments)
            for contributor in contributors:
                injection_fragments += freeze_runtime_injections(contributor(request))
        snapshots_enabled = bool(getattr(self.config, "prompt_runtime_snapshots_enabled", True))
        workspace_context = (
            _workspace_context_text(self)
            if request.workspace_context_override is None
            else request.workspace_context_override
        )
        owner_scope, workspace_context = _bounded_owner_workspace_sections(
            owner_scope,
            workspace_context,
        )
        clock_context = ""
        if "current_local_time:" not in workspace_context:
            if request.clock_context_override is not None:
                clock_context = request.clock_context_override
            elif request.workspace_context_override is None:
                clock_context = _clock_context_text(self)
        default_recommendations = "# Recommended Tools\n（当前无候选工具详情）"
        recommendations = _tools.tool_recommendations_section or default_recommendations
        selected_skills = _selected_skill_context(self, request, task_local)
        if selected_skills:
            recommendations += "\n\n" + selected_skills
        prepared = PromptRenderInput(
            system_prompt=system_prompt, memory_text=memory_text, owner_scope=owner_scope,
            dynamic=dynamic, workspace_context=workspace_context, injection_fragments=injection_fragments,
            tool_catalog=stable.tool_catalog,
            recommendations=recommendations, execution_facts=_tools.execution_facts_section,
            user_prompt=request.user_prompt, native_tool_use=_tools.native_tool_use,
            task_and_transcript=(
                "" if _tools.native_tool_use else _task_and_transcript_section(
                    self.config, request.user_prompt, _transcript_tool_context(_tools),
                    turn_trigger=request.turn_trigger,
                )
            ),
            turn_trigger=request.turn_trigger,
            persona_updates=updates,
            deployment_context=deployment_context,
            prompt_runtime_snapshots_enabled=snapshots_enabled,
            clock_context=clock_context,
            stable_components=_stable_component_digests(stable, owner_scope),
            catalog_updates=stable.catalog_updates if _tools.native_tool_use else "",
        )
        if contributors:
            request.inject = list(prepared.injection_fragments)
            request.contributors = ()
        return prepared

    # LLM: RF-W5：从原 prepare_render_input 原样拆出的稳定段计算（system 软指导、owner 规则/家目录教程/开发说明、
    #   部署事实、动态提示文件+人格+Skill/方法索引、工具目录），供 run 开头冻结一次；task_local 规则不变。
    # 函数用途: 计算一次 run 可复用的稳定提示段。
    def prepare_stable_sections(self, request: PromptBuildRequest) -> StablePromptSections:
        task_local = _is_task_local_context(request.context_scope)
        persona, _updates = _prepared_persona(self, request, task_local)
        return self._stable_sections(request, persona)

    def _stable_sections(self, request: PromptBuildRequest, persona: list[str]) -> StablePromptSections:
        _tools = request.tools or ToolSections()
        from ..tooling.query_evidence import query_zero_result_guidance
        system_prompt = request.system_prompt_override or self.config.system_prompt
        if getattr(self.config, "enable_self_map", True) and _tools.self_map_available:
            system_prompt += "\n\n" + SELF_MAP_GUIDANCE
        if query_guidance := query_zero_result_guidance(self.config):
            system_prompt += "\n\n" + query_guidance
        if not _is_isolated_scope(request.context_scope) and self.config.assistant_progress_updates_enabled:
            system_prompt += "\n\n" + _ASSISTANT_PROGRESS_GUIDANCE
        task_local = _is_task_local_context(request.context_scope)
        owner_scope = _owner_scope_text(self)
        if not task_local and (home_guide := _home_directory_guide(self)):
            owner_scope += "\n\n" + home_guide
        self_development = "" if task_local else _self_development_guide(self)
        if self_development:
            owner_scope += "\n\n" + self_development
        deployment_context = _deployment_context() if self_development else ""
        dynamic_parts = _dynamic_prompt_parts(self, request, persona)
        return StablePromptSections(
            system_prompt=system_prompt, owner_scope=owner_scope,
            dynamic="\n".join(chunk for _name, chunks in dynamic_parts for chunk in chunks),
            tool_catalog=_tools.tool_catalog_section or "# Tools\n（当前未启用工具）",
            deployment_context=deployment_context,
            dynamic_parts=tuple((name, "\n".join(chunks)) for name, chunks in dynamic_parts),
        )

    # LLM: 仅当home_context_enabled启用且存在owner路径或人格仓库时只读加载人格片段，忽略user_prompt文本内容。
    # 函数用途: 读取当前owner的AGENTS/SOUL/USER等人格与家庭上下文文本块。
    def read_home_context(self, user_prompt: str) -> list[str]:
        if (not self.home_paths and self.persona_repository is None) or not bool(getattr(self.config, "home_context_enabled", True)):
            return []
        del user_prompt
        return _persona_home_context_chunks(self.home_paths, self.persona_repository, builder=self)

    # LLM: 冻结单轮时间与工作区结构化事实，facts_only模式仅保留路径与时间事实，不附通用工作提示。
    # 函数用途: 生成单轮模型调用使用的工作区上下文快照文本。
    def snapshot_workspace_context(self, *, facts_only: bool = False) -> str:
        """Freeze same-day date and workspace facts without per-second wall clock."""

        return _workspace_context_text(self, facts_only=facts_only)

    def snapshot_clock_context(self, *, facts_only: bool = False) -> str:
        """Freeze per-turn wall-clock context outside stable workspace facts."""

        return _clock_context_text(self, facts_only=facts_only)


# 提示词中归属边界与工作区事实共享的字符预算上限。
_OWNER_WORKSPACE_ENVELOPE_MAX_CHARS = 6_000


# LLM: 完整联合信封不超过6000字符；非空workspace先保留事实预算，Owner保留首尾及独立截断标记。
# 函数用途: 共享有界首尾算法保留归属边界，工作区只裁尾部且保留cwd/日期等领先事实。
def _bounded_owner_workspace_sections(
    owner_scope: str,
    workspace_context: str,
) -> tuple[str, str]:
    header_overhead = len("# Owner Scope\n\n\n# Workspace Context\n\n\n")
    budget = max(0, _OWNER_WORKSPACE_ENVELOPE_MAX_CHARS - header_overhead)
    # RF-W5：owner 段在原生缓存固定前缀里，预算只看 workspace 是否非空，绝不随逐轮变化的 workspace 长度伸缩。
    owner_budget = max(0, budget - (max(600, budget // 4) if workspace_context else 0))
    if len(owner_scope) > owner_budget:
        from ..capability.persona_repository import _bounded_prompt_content

        owner_marker = "\n[... owner scope truncated by 6000-char envelope budget ...]\n"
        owner_scope, _ = _bounded_prompt_content(owner_scope, owner_budget, marker=owner_marker)
    ws_budget = max(0, budget - len(owner_scope))
    if len(workspace_context) > ws_budget:
        marker = "\n[... workspace context truncated by 6000-char envelope budget ...]"
        head = max(0, ws_budget - len(marker))
        boundary = workspace_context.rfind("\n", 0, head)
        workspace_context = workspace_context[:boundary + 1 if boundary >= 0 else head] + marker
    return owner_scope, workspace_context


# LLM: 真实 build 和创建前投影必须共用此纯入口；仅格式化已冻结字符串，不能补读宿主、文件或模型状态。
#   回合开头由 turn_trigger 决定；人格变化与部署事实只在原生动态尾巴，文本协议保留完整可读信息。
# 函数用途: 同源渲染固定前缀及易变尾巴，同一冻结输入重复投影不补读宿主。
def _renderable_clock_context(workspace_context: str, clock_context: str) -> str:
    return clock_context if clock_context and "current_local_time:" not in workspace_context else ""


def render_prepared_prompt(prepared: PromptRenderInput) -> str:
    from ..agent_core.runtime.turn_trigger import current_turn_text

    if prepared.native_tool_use:
        # 目录随授权范围变化，协议说明仍在 system。按来源拆分，避免从展示文案反推边界。
        catalog = prompt_cache_layout(prepared.tool_catalog)
        return CacheStructuredPrompt(
            _native_cache_stable_prefix(
                system_prompt=prepared.system_prompt, owner_scope=prepared.owner_scope,
                dynamic=prepared.dynamic, tool_catalog=catalog.stable_prefix if catalog else prepared.tool_catalog,
            ),
            stable_user_prefix=catalog.stable_user_prefix if catalog else "",
            stable_components=prepared.stable_components,
            volatile_sections=_native_cache_volatile_sections(
                memory_text=prepared.memory_text, tool_recommendations=prepared.recommendations,
                workspace_context=prepared.workspace_context, injection_fragments=prepared.injection_fragments,
                execution_facts=prepared.execution_facts,
                prompt_runtime_snapshots_enabled=prepared.prompt_runtime_snapshots_enabled,
                clock_context=prepared.clock_context,
            ) + _volatile_prompt_updates(prepared),
            canonical_user_turn=current_turn_text(prepared.user_prompt, prepared.turn_trigger),
        )
    clock_text = _renderable_clock_context(prepared.workspace_context, prepared.clock_context)
    clock_section = f"# Current Time\n{clock_text}\n\n" if clock_text else ""
    return (
        f"# System\n{prepared.system_prompt}\n\n"
        f"# Related Memory\n{prepared.memory_text}\n\n"
        f"# Owner Scope\n{prepared.owner_scope}\n\n"
        f"# Dynamic Prompt Files\n{prepared.dynamic or '（无）'}\n\n"
        f"# Workspace Context\n{prepared.workspace_context}\n\n"
        f"{clock_section}"
        f"# Runtime Injection\n{prepared.injected or '（无）'}\n\n"
        f"{prepared.tool_catalog}\n\n"
        f"{prepared.recommendations}\n\n"
        f"{prepared.task_and_transcript}\n\n"
        f"{prepared.deployment_context + chr(10) if prepared.deployment_context else ''}"
        f"{prepared.persona_updates + chr(10) if prepared.persona_updates else ''}"
        f"{prepared.execution_facts}\n"
    )


# LLM: 原生固定内容只含稳定指令、owner规则、内置提示/人格/Skill与工具目录；部署路径、时钟和历史都留在尾巴。
# 函数用途: 组装原生模型请求可跨轮复用的固定前缀，供供应商缓存断点使用。
def _native_cache_stable_prefix(
    *,
    system_prompt: str,
    owner_scope: str,
    dynamic: str,
    tool_catalog: str,
) -> str:
    return (
        f"# System\n{system_prompt}\n\n"
        f"# Owner Scope\n{owner_scope}\n\n"
        f"# Dynamic Prompt Files\n{dynamic or '（无）'}\n\n"
        f"{tool_catalog}"
    )


# LLM: 来源来自宿主已知字段，不解析 Markdown；改变一个分段只追加该段，旧 IR 的字节和顺序保持。
# 函数用途: 分开记忆、推荐、工作区、运行注入和执行事实，同时保留原完整正文的拼接顺序与格式。
def _native_cache_volatile_sections(
    *,
    memory_text: str,
    tool_recommendations: str,
    workspace_context: str,
    injection_fragments: tuple[InjectionValue, ...],
    execution_facts: str,
    prompt_runtime_snapshots_enabled: bool,
    clock_context: str = "",
) -> tuple[tuple[str, str], ...]:
    runtime = runtime_injection_sections(injection_fragments) if prompt_runtime_snapshots_enabled else (
        ("prompt.runtime_injection", "# Runtime Injection\n" + ("\n".join(runtime_injection_texts(injection_fragments)) or "（无）")),
    )
    clock_text = _renderable_clock_context(workspace_context, clock_context)
    clock_sections = (("prompt.clock", f"# Current Time\n{clock_text}"),) if clock_text else ()
    return (
        ("prompt.related_memory", f"# Related Memory\n{memory_text}"),
        ("prompt.tool_recommendations", tool_recommendations),
        ("prompt.workspace", f"# Workspace Context\n{workspace_context}"),
        *clock_sections,
        *runtime,
        ("prompt.execution", f"{execution_facts}\n"),
    )


# LLM: 投影必须反映本轮ToolRegistry真实cwd；权限根不是默认落点提示，较宽的owner围栏不得覆盖当前cwd。
# 函数用途: 把冻结的工作区提示更新为本轮真实 cwd，并明确“权限范围不等于默认落点”。
def project_runtime_workspace_context(
    snapshot: str,
    *,
    effective_cwd: str = "",
    allowed_write_roots: list[str] | tuple[str, ...] = (),
    task_output_dir: str = "",
    task_work_dir: str = "",
) -> str:
    """投影本轮真实 cwd/权限根；时间保持冻结，运行归档不改变文件路径。"""

    lines = str(snapshot or "").splitlines()
    root_prefix = "- 当前工具工作目录（仅供执行定位）:"
    relative_line = "- 相对路径默认相对当前工具工作目录。"
    generic_write_line = "- 写文件、读文件、创建 artifacts/deliverables 时优先使用这个真实路径。"

    if effective_cwd:
        projected: list[str] = []
        inserted = False
        roots = list(dict.fromkeys(str(item).strip() for item in allowed_write_roots if str(item).strip()))
        for line in lines:
            if line.startswith(root_prefix):
                projected.append(f"{root_prefix} {effective_cwd}")
                if task_output_dir:
                    projected.append(f"- task_output_dir: {task_output_dir}（最终交付物）")
                if task_work_dir:
                    projected.append(f"- task_work_dir: {task_work_dir}（过程文件）")
                if roots:
                    projected.append(
                        f"- 权限允许写入目录（不代表默认落点）: {', '.join(roots)}"
                    )
                projected.append(relative_line)
                projected.append(
                    "- 文件工具和 shell 使用同一个 cwd；用户指定的普通相对路径直接按 cwd 解析。"
                )
                projected.append(
                    "- 文件整理遵循家目录约定；新工作先自选合适目录，旧工作沿用原目录。"
                    "这只是整理纪律，不是权限限制；目录名不会改变工具参数或任务身份。"
                )
                inserted = True
                continue
            if line in {relative_line, generic_write_line}:
                continue
            projected.append(line)
        if not inserted:
            projected = [
                f"{root_prefix} {effective_cwd}",
                *projected,
            ]
        return "\n".join(projected)

    return "\n".join(lines)


# LLM: 本地来源用规范绝对路径作身份；builtin保持独立来源，兼容旧缺省别名，不改变显式项目覆盖。
# 函数用途: 解析提示来源及必需性，路径别名可去重而不同来源不混同。
def _resolve_prompt_file(root: Path, name: str) -> tuple[Path, str, bool]:
    """解析 prompt 来源；builtin: 始终指向随安装包发布的资源，不依赖服务 cwd。"""
    text = str(name or "").strip()
    if text.startswith(_BUILTIN_PROMPT_PREFIX):
        relative = _safe_builtin_prompt_path(text.removeprefix(_BUILTIN_PROMPT_PREFIX))
        return _builtin_prompt_root() / relative, f"{_BUILTIN_PROMPT_PREFIX}{relative.as_posix()}", True
    path = Path(text).expanduser()
    if path.is_absolute():
        return path, str(path.resolve(strict=False)), False
    workspace_path = root / path
    if text != _LEGACY_DEFAULT_PROMPT:
        return workspace_path, str(workspace_path.resolve(strict=False)), False
    # 老默认名优先使用项目覆盖；用选源时的同一路径作标签，读取后的去重仍单独核对。
    builtin = _builtin_prompt_root() / _LEGACY_DEFAULT_PROMPT
    if workspace_path.is_file():
        resolved = workspace_path.resolve(strict=False)
        if resolved != builtin.resolve(strict=False):
            return workspace_path, str(resolved), False
    return builtin, f"builtin:{_LEGACY_DEFAULT_PROMPT}", True


# 函数用途: 读点名的提示文件；从个人目录逐级打开，判过之后被换成指向别处的链接就读不到。
def _asked_file_bytes(path: Path) -> bytes:
    with open_user_binary(path) as stream:
        return stream.read()


# LLM: 仅允许随包prompts目录下的相对路径，拒绝空路径、绝对路径或父目录逃逸。
# 函数用途: 校验并返回安全的内置提示词相对路径。
def _safe_builtin_prompt_path(value: str) -> Path:
    path = Path(str(value or "").strip())
    if not str(path) or path.is_absolute() or ".." in path.parts:
        raise ValueError(f"无效的内置 prompt 路径: {value}")
    return path


# LLM: 按当前模块相对层级定位agent_py_agent包根目录，不依赖进程当前工作目录。
# 函数用途: 返回内置提示词资源所在的包根目录路径。
def _builtin_prompt_root() -> Path:
    return PACKAGE_ROOT


# LLM: 优先返回已构造的PromptBuildRequest，否则将内部字段包转换为标准请求对象。
# 函数用途: 归一生成PromptBuildRequest实例。
def _prompt_build_request(
    request: PromptBuildRequest | None,
    args: _PromptBuildFields,
) -> PromptBuildRequest:
    return request or PromptBuildRequest(
        args.user_prompt,
        args.memories or [],
        args.inject,
        args.prompt_files,
        args.tools,
        args.system_prompt_override,
        args.context_scope,
        args.workspace_context_override,
        clock_context_override=args.clock_context_override,
    )


# LLM: 委托memory_context_text格式化记忆记录列表，保持记忆渲染契约单一入口；渲染选项与召回预算用同一工具快照。
# 函数用途: 将召回的记忆记录格式化为注入提示词的文本段落。
def _memory_text(memories: list[MemoryRecord], options: MemoryContextOptions | None = None) -> str:
    return memory_context_text(memories, options=options)


# LLM: 本段文案仅作模型行为引导，真实权限由结构化owner/full-access策略裁决，绝不解析自然语言授权路径。
# 函数用途: 用大白话告诉模型默认在哪工作、何时才应离开管理员自己的目录，以及跨用户时要少改动。
def _owner_scope_text(builder: PromptBuilder) -> str:
    """Describe the already-resolved owner boundary without exposing its identifier."""

    owner_kind = str(getattr(getattr(builder, "home_paths", None), "owner_kind", "") or "main")
    if owner_kind == "group":
        return (
            "当前资料边界是这个群的共享空间。这里的长期偏好、历史记忆、任务和成果属于整个群，"
            "群成员可在同一群内共同使用；它们不等于当前发言成员的私人资料。"
            "除非有结构化的写入者证据，否则不要把群组事实说成是当前成员本人曾经写入或说过。"
            "这个群会话绝不能直接访问任何成员的私人空间或其他群的空间；"
            "成员要共享私人内容时，必须把内容复制、上传或通过受控分享进入当前群的共享空间。"
            "可在当前群的 owner home 内处理项目；外部网络不受 WorkspaceOnly 文件边界影响。"
        )
    if owner_kind == "user":
        return (
            "当前资料边界是这个用户的私人空间。这里的长期偏好、历史记忆、任务和成果只属于当前用户；"
            "绝不能读取、引用或推断其他用户或群聊的私有信息。"
            "可在当前用户的 owner home 内自由处理自己的项目；外部网络不受 WorkspaceOnly 文件边界影响。"
        )
    return (
        "当前资料边界是本地管理员自己的 owner home，默认始终在这里工作；不要把启动 TUI 时的进程目录"
        "当成任务目录。只有 Full Access 已由宿主开启，并且用户明确指定外部路径或明确要求排查系统问题时，"
        "才离开自己的 owner home。涉及其他用户目录时也必须有用户明确要求；无需额外反问授权，但默认优先"
        "只读，只修改用户明确要求的范围，并尽量少改。WorkspaceOnly 只限制本机文件范围，不限制外部网络。"
    )


# LLM: 目录及人格文件只作稳定prefix导航；合并同义叮嘱但不搬去动态段，保留原开关、隔离和专用确认边界。
# 函数用途: 引导业务目录取名、续作和人格/记忆入口分工；不迁移旧文件，不绕过专用确认。
def _home_directory_guide(builder: PromptBuilder) -> str:
    if not bool(getattr(builder.config, "home_context_enabled", True)):
        return ""
    home = getattr(builder.home_paths, "owner_home_dir", None)
    if home is None:
        return ""
    template = str(getattr(builder.config, "workspace_task_path_template", "tasks/{date}/{task_slug}"))
    return (
        f"# 家目录与整理约定\n- 你的家（owner home）: {home}\n"
        "- 家是主代理和普通子代理共同的文件工作区；tasks 里的不同目录不是权限隔离区。\n"
        f"- 新文件工作放在 {template}；date 是开始日期。先理解目标，用用户语言概括‘主题或对象＋成果或动作’作 task_slug，"
        "简短可辨认，不截原话开头，不带问候、请求语气、整段要求、代理职责或运行编号；用户指定名称、位置、组织方式优先。文件不散落家根。\n"
        "- 续作先查会话/记忆索引及相关文件找原目录；不因回合、日期变化或完成另建副本，无须判断长短期。不同目标可新建。"
        "创建前只查相关候选：同一件事沿用原目录，重名加范围，不覆盖、不全扫、不为美化搬旧项目；索引保留主题和实际路径，不复制项目。\n"
        "- 按需用 inputs/ 放来源、src/ 或项目结构放代码、output/ 放成品、tmp/ 放可重建中间件，不建空分类。"
        "验证新工具先在当前工作的 tmp/ 准备样本副本，不为增删改案例改原项目；要求保留原件时交付前实际核对。\n"
        "- 上传先看真实工具引用，保留原件与来源；有归属归入对应工作，否则按日期/主题放 inputs/。不搬通道内部存储、不随意清理旧成果。\n"
        "- artifacts/ 收藏用户明确想留的成品，skills/ 放复用技能，workspace/ 尊重已有结构。\n"
        "- SOUL.md/USER.md/AGENTS.md 分别人格、画像、工作约定；memory.md、memory-hot.md、memory/ 属记忆，不拿运行日志代替。"
        "维护走默认提示的专用入口，不直写绕过确认。\n"
        "- runs/、agents/、compact/、data/、logs/ 及权限配置是宿主控制记录，非项目输出；不得编辑以绕过运行时。目录用途只是软纪律，读写仍服从当前权限。"
    )


# LLM: 自身开发约定只给结构化本机管理员（local/main），且本片 access_mode 已由 permission_config 映射为 full-access；
#   self_dev_worktree 必须是已存在的 git 工作树绝对路径（有 .git），任一不满足返回空串、提示词不变。这里只写工作约定，
#   写权限仍由 Full Access 的结构化边界裁决，文字不放宽也不收紧；子代理继承时 access_mode 降为 workspace-write，看不到这段。
#   属于准备层（会 stat 工作树）；具体运行包位置另冻结为部署动态段，资格和开发工作树说明仍留在稳定前缀。
#   “不改其他检出目录”是默认约定，集成者分派并行任务时会明确指定各自的工作树（10-05 sol3 因这句拒绝分派而停工）。
# 函数用途: 稳定说明运行代码只读、位置从动态段取；开发工作树与交接约定不随部署路径变化。
def _self_development_guide(builder: PromptBuilder) -> str:
    config = getattr(builder, "config", None)
    raw = str(getattr(config, "self_dev_worktree", "") or "").strip()
    access = str(getattr(config, "access_mode", "") or "").strip().lower().replace("_", "-")
    if not raw or access != "full-access" or not is_permission_admin(getattr(builder, "home_paths", None)):
        return ""
    worktree = Path(raw).expanduser()
    if not worktree.is_absolute() or not (worktree / ".git").exists():
        return ""
    return (
        "# my-agent 自身代码\n"
        "- 正在运行的代码位置见动态“当前部署”段。部署会整体替换运行包，只用来核对当前行为，不在这里改。\n"
        f"- 开发工作树: {worktree}（独立分支的 git 工作树）。用户要你改 my-agent 自己的功能或修 bug 时在这里改："
        "先读相关模块、合同和测试，改完跑相关测试（不接管道），提交到当前分支，把分支名和提交号告诉用户，"
        "由集成者审核、合并和部署。不推送远端，不切换分支，不改其他检出目录；"
        "集成者在任务里明确指定了别的工作树时，就在那个工作树里做。\n"
        "- 只调参数时用 user_config 工具，不手改配置文件。"
    )


# LLM: 只由通过原管理员/Full Access/工作树资格的准备层调用；实际位置冻结为值，不赋予文件权限。
# 函数用途: 把随部署变化的运行包位置放进动态上下文，保留模型核对当前代码的能力。
def _deployment_context() -> str:
    return f"# 当前部署\n- 正在运行的代码: {_builtin_prompt_root()}。仅作只读参考，不在运行包里改。"


# LLM: 分段来源由宿主字段明确给出，不解析正文；复用RuntimeFacts尾巴机制，准备和预算不另采集部署位置。
# 函数用途: 生成非空的人格差异、线程缓存段目录变化与部署事实动态段，固定系统前缀不携带这些值。
def _volatile_prompt_updates(prepared: PromptRenderInput) -> tuple[tuple[str, str], ...]:
    return tuple((source, text) for source, text in (
        ("prompt.persona_updates", prepared.persona_updates), ("prompt.catalog_updates", prepared.catalog_updates),
        ("prompt.deployment", prepared.deployment_context),
    ) if text)


# LLM: 保留采集顺序（提示文件 → 人格 → Skill/方法索引），按组件分组返回，
#   拼接字节不变；组件名只供摘要诊断。
# 函数用途: 返回动态提示的分组片段。
def _dynamic_prompt_parts(builder: PromptBuilder, request: PromptBuildRequest,
                          persona: list[str]) -> tuple[tuple[str, list[str]], ...]:
    isolated = _is_task_local_context(request.context_scope)
    selected = request.tools.selected_skill_ids if request.tools else None
    if str(request.context_scope or "").strip().lower() == "isolated":
        selected = None
    skill_chunks = [] if isolated else _skill_context_chunks(
        builder, request.user_prompt, selected_skill_ids=selected,
        in_use_method_ids=request.tools.in_use_method_ids if request.tools else ())
    return (
        ("dynamic.prompt_files", list(builder.read_prompt_files(request.prompt_files, include_config=not isolated))),
        ("dynamic.persona", list(persona)),
        ("dynamic.skill_index", list(skill_chunks)),
    )


# 函数用途: 计算稳定前缀各组件的短摘要（sha256 前 16 位），最多 8 项，不含正文。
def _stable_component_digests(stable: StablePromptSections, owner_scope: str) -> tuple[tuple[str, str], ...]:
    import hashlib

    parts = (("system_prompt", stable.system_prompt), ("owner_scope", owner_scope), *stable.dynamic_parts,
             ("tool_catalog", stable.tool_catalog))
    return tuple((name, hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]) for name, text in parts[:8])


# 线程缓存段冻结稳定提示段的进程内最多线程条目数；超出按最久未用淘汰，被淘汰的线程下个回合重新冻结。
_SEGMENT_FREEZE_MAX_ENTRIES = 512
# 缓存段冻结之后 Skill/方法索引与工具目录行变化说明在动态尾部的字符预算；超出只给增删数量。
CATALOG_UPDATES_MAX_CHARS = 4000
# 只有这两个组件随库存与展示（技能/工作流/脚本/监控增删、在用方法、包排序、折叠与短名单）在回合间漂移；
#   其余组件（系统指令、owner 规则、提示文件、人格）变化代表配置或人格的有意修改，照旧立即整体采用。
_SEGMENT_DRIFTING_COMPONENTS = ("dynamic.skill_index", "tool_catalog")


# LLM: 只是进程内冻结记录：同一线程缓存段首个 run 的稳定段，以及本段是否已向模型发过变化说明（用于清掉过期说明）。
# 类用途: 保存线程缓存段的冻结稳定段与说明状态，不持有 Store、凭据或模型输出。
@dataclass
class _SegmentFreeze:
    sections: StablePromptSections
    noted: bool = False


_SEGMENT_FREEZE: OrderedDict[tuple, _SegmentFreeze] = OrderedDict()
_SEGMENT_FREEZE_LOCK = threading.Lock()


# LLM: segment_key 由宿主从已提交线程事实（owner、线程、Compact 代次、模型档案、协议、范围、显式工具目录）组成；
#   None（无线程/非原生）保持逐 run 冻结旧语义。同段内系统指令/owner/提示文件/人格任一变化即整体采用新段并重新冻结；
#   只有 Skill/方法索引与工具目录漂移时沿用冻结段字节，把行级增删放进动态尾巴，固定前缀在 Compact 或换模型后才刷新。
#   Skill/方法索引的渲染方式（选择模式发现说明、故障降级说明、正常索引）改变不是库存漂移，同样立即整体采用：
#   否则同一回合 Compact 拒绝选择后的重试 run 会沿用冻结的选择模式说明，完整索引被挤成超预算计数。
#   部署事实本就只进动态尾巴，始终取本次值。不读盘、不解析正文语义，只做行集合比较。
# 函数用途: 让同一线程缓存段内跨回合的 system 固定前缀逐字节不变，避免库存变化打断供应商前缀缓存。
def freeze_segment_stable_sections(segment_key: tuple | None, fresh: StablePromptSections) -> StablePromptSections:
    if segment_key is None:
        return fresh
    with _SEGMENT_FREEZE_LOCK:
        entry = _SEGMENT_FREEZE.get(segment_key)
        if entry is not None:
            _SEGMENT_FREEZE.move_to_end(segment_key)
        if entry is None or not _same_intentional_components(entry.sections, fresh):
            _SEGMENT_FREEZE[segment_key] = _SegmentFreeze(_shared_sections(fresh))
            _SEGMENT_FREEZE.move_to_end(segment_key)
            while len(_SEGMENT_FREEZE) > _SEGMENT_FREEZE_MAX_ENTRIES:
                _SEGMENT_FREEZE.popitem(last=False)
            return fresh
        frozen = entry.sections
        updates = _catalog_updates(frozen, fresh)
        if not updates and entry.noted:
            updates = _CATALOG_UPDATES_HEADING + "\n当前与冻结段一致，此前列出的变化已不再适用。"
            entry.noted = False
        elif updates:
            entry.noted = True
    return replace(frozen, deployment_context=fresh.deployment_context, catalog_updates=updates)


# 函数用途: 清空进程内线程缓存段冻结记录（测试与受控重置用）。
def reset_segment_stable_sections() -> None:
    with _SEGMENT_FREEZE_LOCK:
        _SEGMENT_FREEZE.clear()


# 函数用途: 判断两份稳定段除漂移组件外是否逐字节相同（系统指令、owner 规则、提示文件、人格及组件名单），
#   且 Skill/方法索引渲染方式相同。
def _same_intentional_components(frozen: StablePromptSections, fresh: StablePromptSections) -> bool:
    def intentional(sections: StablePromptSections) -> tuple:
        return (sections.system_prompt, sections.owner_scope, _skill_index_mode(sections),
                tuple((name, "" if name in _SEGMENT_DRIFTING_COMPONENTS else text)
                      for name, text in sections.dynamic_parts))
    return intentional(frozen) == intentional(fresh)


# LLM: 只按本模块自己渲染的两段固定说明区分：选择模式发现说明、索引故障降级说明，其余（含空索引）都是正常索引；
#   只有同为正常索引时行级差异才算库存漂移。
# 函数用途: 取 Skill/方法索引组件的渲染方式。
def _skill_index_mode(sections: StablePromptSections) -> str:
    text = next((text for name, text in sections.dynamic_parts if name == "dynamic.skill_index"), "")
    if text == _SKILL_DISCOVERY_NOTE:
        return "selection"
    return "degraded" if text == _SKILL_CATALOG_DEGRADED else "index"


# LLM: 多数线程在同一库存版本冻结，正文相同；与最近一次冻结的同名字段逐字比较后复用同一字符串对象，只省内存不改字节。
# 函数用途: 降低多线程冻结记录的重复正文占用。
def _shared_sections(fresh: StablePromptSections) -> StablePromptSections:
    if not _SEGMENT_FREEZE:
        return fresh
    latest = next(reversed(_SEGMENT_FREEZE.values())).sections
    if latest == fresh:
        return latest
    return replace(fresh, **{name: getattr(latest, name) for name in (
        "system_prompt", "owner_scope", "dynamic", "tool_catalog") if getattr(latest, name) == getattr(fresh, name)})


_CATALOG_UPDATES_HEADING = ("# Catalog Updates\n以下为本会话缓存段开头冻结的 Skill/方法索引与工具目录之后的行变化"
                            "（- 已不再成立，+ 新增）；本轮以这些变化为准，固定段在下次压缩或换模型后刷新。")
_CATALOG_UPDATE_LABELS = {"dynamic.skill_index": "Skill/方法索引", "tool_catalog": "工具目录"}


# LLM: 只做行多重集合差：顺序变化（如包按提问重排）不产生说明；空白行忽略。超预算只报每个组件的增删数量。
# 函数用途: 生成冻结段与本次新段在漂移组件上的有界变化说明，无变化返回空串。
def _catalog_updates(frozen: StablePromptSections, fresh: StablePromptSections) -> str:
    def component(sections: StablePromptSections, name: str) -> str:
        if name == "tool_catalog":
            return sections.tool_catalog
        return next((text for part, text in sections.dynamic_parts if part == name), "")

    changes = []
    for name in _SEGMENT_DRIFTING_COMPONENTS:
        old, new = component(frozen, name), component(fresh, name)
        if old != new and (rows := _line_multiset_changes(old, new)):
            changes.append((name, rows))
    if not changes:
        return ""
    detail = _CATALOG_UPDATES_HEADING + "".join(
        f"\n## {_CATALOG_UPDATE_LABELS[name]}\n" + "\n".join(rows) for name, rows in changes)
    if len(detail) <= CATALOG_UPDATES_MAX_CHARS:
        return detail
    counts = [f"- {_CATALOG_UPDATE_LABELS[name]}: 新增 {sum(row.startswith('+ ') for row in rows)} 行，"
              f"删除 {sum(row.startswith('- ') for row in rows)} 行" for name, rows in changes]
    return (_CATALOG_UPDATES_HEADING + "\n" + "\n".join(counts)
            + "\n变化超过尾部预算；需要当前完整清单时用 skill_search 或 tool_search(action=catalog) 查看。")


# 函数用途: 按行多重集合比较，返回先删后增、各自保持原出现顺序的变化行。
def _line_multiset_changes(old: str, new: str) -> list[str]:
    old_lines = [line for line in old.splitlines() if line.strip()]
    new_lines = [line for line in new.splitlines() if line.strip()]
    removed_left = Counter(old_lines) - Counter(new_lines)
    added_left = Counter(new_lines) - Counter(old_lines)
    rows: list[str] = []
    for prefix, lines, left in (("- ", old_lines, removed_left), ("+ ", new_lines, added_left)):
        for line in lines:
            if left[line] > 0:
                left[line] -= 1
                rows.append(prefix + line)
    return rows


# LLM: 对齐 会话运行时 core-skills：主 run 在 2% context 预算内暴露当前逐轮
#   Skill snapshot 的 name+description+stable id，正文仍须模型显式 skill_search
#   get 后才进入上下文。在用名单已逐 run 冻结，不在这里读取线程或按自然语言推断。
# 函数用途: 让模型看见每本可用 Skill 的短卡，匹配后再按 stable id 读取正文；
#   选择模式只输出固定发现说明，选中名卡另进动态推荐段；索引故障显式降级且不回显异常。
def _skill_context_chunks(
    builder: PromptBuilder, user_prompt: str, *, selected_skill_ids: tuple[str, ...] | None = None,
    in_use_method_ids: tuple[str, ...] = (),
) -> list[str]:
    del user_prompt
    router = getattr(builder, "capability_router", None)
    if router is None:
        return []
    if selected_skill_ids is not None:
        return [_SKILL_DISCOVERY_NOTE]
    try:
        config = getattr(builder, "config", None)
        index = router.render_skill_metadata_index(
            context_window_tokens=_skill_index_window(config),
            in_use_method_ids=in_use_method_ids,
        )
        return [index] if index else []
    except Exception:
        return [_SKILL_CATALOG_DEGRADED]


# LLM: 窗口留空时按 128000 兜底（与合并前默认值一致），没有配置对象时返回 0 走字符预算；只算数，不读后端。
# 函数用途: 给 Skill 名卡索引算预算用的上下文窗口。
def _skill_index_window(config: object) -> int:
    return context_window_or_default(config) if config is not None else 0


# LLM: 名卡与原 scoped Router 相交；task_local 仅接受显式投影，isolated/control_plane 不新增，None 保持旧行为。
# 函数用途: 为当前build生成动态Skill名卡；故障保留发现入口，不把不可读取伪装为空库。
def _selected_skill_context(builder: PromptBuilder, request: PromptBuildRequest, isolated: bool) -> str:
    tools = request.tools
    router = getattr(builder, "capability_router", None)
    scope = str(request.context_scope or "").strip().lower()
    if scope in {"isolated", "control_plane"} or (isolated and scope != "task_local"):
        return ""
    if router is None or tools is None or tools.selected_skill_ids is None:
        return ""
    try:
        return router.render_skill_metadata_index(
            context_window_tokens=_skill_index_window(builder.config),
            selected_skill_ids=tools.selected_skill_ids,
            required_skill_ids=tools.required_skill_ids,
            in_use_method_ids=tools.in_use_method_ids,
        )
    except Exception:
        return _SKILL_CATALOG_DEGRADED


# LLM: 路径和时钟沿原已绑定值只读渲染；日期去重不移动稳定规则或改变facts_only隔离，不授额外权限。
# 函数用途: 生成实际工作目录、当前日期范围及必要交付指导，保留原测试锁定短语。
def _workspace_context_text(
    builder: PromptBuilder,
    *,
    facts_only: bool = False,
) -> str:
    root = step_real_path(builder.workspace_root)
    # 按用户配置时区渲染(审计 #21):env AGENT_TIMEZONE > config.timezone > 服务器本地;周起始随 locale。
    now = agent_time.now(getattr(builder.config, "timezone", "") or "")
    today = now.date()
    current_week_start = agent_time.week_start_date(today, getattr(builder.config, "week_start", "monday") or "monday")
    current_week_end = current_week_start + timedelta(days=6)
    last_7_days_start = today - timedelta(days=6)
    facts = [
        f"- 当前工具工作目录（仅供执行定位）: {root}",
        f"- current_local_date: {today.isoformat()}",
        f"- current_local_year: {today.year}",
        f"- current_week_range: {current_week_start.isoformat()}..{current_week_end.isoformat()}",
        f"- last_7_days_range: {last_7_days_start.isoformat()}..{today.isoformat()}",
        "- 相对路径默认相对当前工具工作目录。",
        "- 写文件、读文件、创建 artifacts/deliverables 时优先使用这个真实路径。",
        "- 不要把 /workspace 当作真实路径，除非用户明确给了这个绝对目录。",
    ]
    if facts_only:
        return "\n".join(facts)
    guidance = [
        *facts,
        "- 写报告日期时优先使用 current_local_date；相对时间先换明确日期范围，搜索和报告都使用这个明确范围；"
        "不以历史文件、记忆、网页或训练知识的日期/年份代替本轮日期。",
        "- 最终产物里写 URL、项目地址、论文地址、下载地址或接口地址时，优先使用工具结果里真实出现的链接；"
        "如果链接是你从名称推断出来的，先用网页/HTTP 工具验证可访问，不能靠项目名猜仓库地址。",
        "- 做研究、汇总、对比、翻译、审计这类需要引用来源的工作时，给关键结论和表格行保留 source_ref；"
        "搜索片段只能当线索，最终依据优先来自官方页面、原始论文、仓库页面、接口返回或抓取归档。",
        "- 有明确交付文件的长任务，直接按实际进展逐步更新目标文件；复杂任务沿用稳定计划，草稿按需保留。"
        "不要为了形式单独建立检查点，也不要把内部记录动作反复当作用户进度回复。",
        "- 交付形式服从用户目标：需要保存的成果按需落盘；普通分析、诊断或对比可以直接在对话中回答，"
        "不为形式另写报告。用户明确要求只读、不要修改、不要落盘或只在对话中回答时，"
        "不能创建报告文件，也不能把写报告文件列入 task_progress。实现任务不能用报告代替功能交付。",
        "- 当前工具工作目录、owner/session/thread/request/task 等标识和字段名只用于内部执行；"
        "对用户说明资料归属时，用‘你的私人空间’或‘当前群的共享空间’等普通说法，不复述宿主路径或内部标识。",
        "- 如果用户要求派工或任务材料很多，先读 README/目录/评分标准等最小必要线索；"
        "把正文路径放进子代理任务的 input_refs/context_manifest，交给对应子代理读取分析。",
        "- 除非用户明确要求主代理亲自验收正文，否则不要在派工前把所有长文档、数据表或产物正文都读进 root 上下文。",
    ]
    return "\n".join(guidance)


# LLM: 仅承载每轮秒级 wall-clock，与同日字节稳定的 Workspace Context 拆段，避免每秒击穿 prompt 缓存。
# 函数用途: 按配置时区渲染 ISO8601+tz 与英文星期；facts_only 模式返回空串避免无谓波动。
def _clock_context_text(
    builder: PromptBuilder,
    *,
    facts_only: bool = False,
) -> str:
    if facts_only:
        return ""
    now = agent_time.now(getattr(builder.config, "timezone", "") or "")
    weekdays = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")
    return f"- current_local_time: {now.isoformat(timespec='seconds')} ({weekdays[now.weekday()]})"


# LLM: 原生tool_use模式下工具往返由messages结构化承载，仅非native模式回退附加文本tool_context。
# 函数用途: 返回需要在转录文本中显式拼接的工具上下文列表。
def _transcript_tool_context(tools: ToolSections) -> list[str]:
    # native 下工具往返由原生 messages 携带，prompt 旁路 tool_context 文本（不双份重复）。
    return [] if tools.native_tool_use else (tools.tool_context or [])


# LLM: 工具历史之后的尾部指令是慢/长上下文模型最后看到的执行边界；必须明确说明
# 无工具正文会结束 active turn，但不能解析模型正文、读取 Todo 来替模型裁决完成。
#   当前回合开头由 turn_trigger 的类型决定（生命周期唤醒是“# Host Event”），普通回合字节不变。
# 函数用途: 把用户任务（或宿主事件）、已执行工具记录和“继续还是最终回复”的模型纪律拼成最后一段。
def _task_and_transcript_section(
    config: AgentConfig, user_prompt: str, tool_context: list[str], *, turn_trigger: object | None = None,
) -> str:
    from ..agent_core.runtime.turn_trigger import current_turn_text
    from ..agent_core.tool_context.microcompact import (
        DEFAULT_MICROCOMPACT_KEEP_RECENT_COUNT,
        DEFAULT_MICROCOMPACT_MIN_CHARS,
        microcompact_tool_context,
    )

    # 渲染 prompt 时回收窗口外的旧工具结果正文（保留 read_artifact 锚点），省 context；
    # 不改累积的 tool_context 历史本身。保留条数与回收门槛都是代码常量：这是 compact 内部算法参数，
    # 用户不可能正确设定（0 会关掉回收），2026-09-28 参数减量降为常量。
    tools_history = "\n\n".join(
        microcompact_tool_context(
            tool_context,
            keep_recent=DEFAULT_MICROCOMPACT_KEEP_RECENT_COUNT,
            min_chars=DEFAULT_MICROCOMPACT_MIN_CHARS,
        )
    )
    current = current_turn_text(user_prompt, turn_trigger)
    if not tools_history:
        return "# Tool Transcript\n（无）\n\n" f"{current}"
    return (
        f"{current}\n\n"
        f"# Tool Transcript\n{tools_history}\n\n"
        "# Continue From Tool Transcript\n"
        "从最新的工具结果继续推进，不要重新开始任务。"
        "如果某个工具调用已经成功，不要重复调用同一个工具和同一组参数；"
        "直接使用已有结果进入下一步，或在工作确已完成、没有下一项动作时给出最终答案。"
        "注意：一条不含工具调用的助手正文会立即结束当前 active turn；"
        "只要你仍准备检查、生成、修改、验证或汇总，就必须在这一轮同时调用对应工具，"
        "不能只写‘接下来会继续’之类的进度句后停下。"
    )


# LLM: 判定当前context_scope是否属于task_local或control_plane任务局部上下文。
# 函数用途: 检查给定范围标识是否为任务局部或控制面范围。
def _is_task_local_context(value: object) -> bool:
    return str(value or "").strip().lower() in {"task_local", "control_plane"}


# LLM: 判定当前context_scope是否属于isolated、task_local或control_plane隔离范围，用于裁剪主会话上下文注入。
# 函数用途: 检查给定范围标识是否需要隔离主会话上下文。
def _is_isolated_scope(value: object) -> bool:
    return str(value or "").strip().lower() in {"isolated", "task_local", "control_plane"}


# LLM: PromptBuilder 的 Home 层只读取 Persona；Memory/HOT/lesson 必须由 runtime recall 进入唯一信封。
# 函数用途: 返回当前 owner 的 SOUL、USER、AGENTS 分层上下文。
def _persona_home_context_chunks(
    home_paths: Any,
    persona_repository: PersonaRepository | None = None, *, builder: PromptBuilder | None = None,
) -> list[str]:
    repository = persona_repository
    if repository is None and home_paths is not None:
        try:
            repository = PersonaRepository.from_home_paths(home_paths)
        except PersonaRepositoryError:
            repository = None
    return _persona_context_chunks(repository, builder=builder)


# LLM: 无线程现读与冻结使用同一renderer；消费前按本次metadata复核来源权限，共享整次网络期限。
# 函数用途: 返回现读人格；渲染后撤权只移除AGENTS，不能泄漏正文，也不删除其他人格。
def _persona_context_chunks(repository: PersonaRepository | None, *, builder: PromptBuilder | None = None) -> list[str]:
    from ..capability.agents_source_network import source_request_budget
    if repository is None:
        return []
    with source_request_budget():
        rendered = _owner_persona_projection(builder, repository, None)
        sections = rendered.sections
        if repository.agents_source is None:
            return [value for value in sections.values() if value]
        try:
            repository.agents_source.require_active_permission(rendered.agents_source_metadata)
        except (ValueError, OSError):
            sections = sections | {"agents": "", "diagnostics": ""}
        return [value for value in sections.values() if value]


def _prepared_persona(builder, request, isolated):
    def read():
        return _thread_persona_context(builder, request, isolated)

    repo, scope = builder.persona_repository, request.thread_persona
    if isolated or not isinstance(repo, PersonaRepository) or not isinstance(scope, ThreadPersonaScope):
        return read()
    # 稳定段和它的渲染输入共用同一次冻结。工具或模型返回后第一轮必须重新读。
    key = _thread_persona_context, repo.owner_home, repo, repo.agents_source, scope, builder.config.home_context_enabled
    prepared = step_looks.once(key, read)
    if not prepared[0]:
        # 空的固定段多半是这一次没读成，或者人格正在失效。不留到本步末，下一次照常现读。
        step_looks.forget(key)
    return prepared


# LLM: 有线程且home启用时只走冻结快照；无线程仍逐轮现读，仅存安全渲染值，不存被拦原文。
# 函数用途: 取得稳定人格与本轮行变化，task_local/control_plane 保持原隔离，不读 owner 人格。
def _thread_persona_context(builder: PromptBuilder, request: PromptBuildRequest, isolated: bool) -> tuple[list[str], str]:
    if isolated or (not builder.home_paths and builder.persona_repository is None) or not builder.config.home_context_enabled:
        return [], ""
    scope = request.thread_persona
    repository = builder.persona_repository
    if scope is None or not scope.thread_id or repository is None:
        return builder.read_home_context(request.user_prompt), ""
    # LLM: 先读失效代次再渲染（2905）：清理迁移在两步之间推进代次时，冻结写入会在锁内核对里
    #   被拒，旧渲染不会写回快照；代次读取必须发生在渲染之前，不能事后补读。
    before = _hot_persona_epoch_state(repository.owner_home)
    if before is None:
        return [], ""
    rendered = _owner_persona_projection(builder, repository, before.epoch)
    try:
        return freeze_thread_persona(repository.owner_home, scope, rendered, source_repository=repository.agents_source,
                                     before_render=before)
    except NoFollowPathError as exc:  # keep: 快照被拒时保留原件，只跳过本轮固定段。
        logging.getLogger(__name__).warning("PERSONA_PREFIX_REFUSED 本轮跳过人格快照 %s.json，请核对原件并移除链接：%s",
                                            scope.thread_id, exc)
        return [], ""


def _owner_persona_projection(builder, repository, epoch):
    """Reuse only pure formatting. Always re-read stamps, source permissions and thread barriers."""
    snapshots = repository.snapshot()
    if builder is None or repository is not builder.persona_repository or not isinstance(repository, PersonaRepository):
        return _render_persona_sections(snapshots, epoch)
    # Also stamp the bounded text: a changed rendering limit need not change the raw file hash.
    stamp = (repository.owner_home, epoch, tuple(
        (target, doc.diagnostic, hashlib.sha256(doc.content.encode("utf-8")).digest())
        for target, doc in snapshots.items()
    ))
    cached = builder._persona_projection
    if cached is not None and cached[0] == stamp:
        previous = cached[1]
        return replace(previous, sections=previous.sections.copy(),
                       agents_source_metadata=getattr(snapshots.get("agents"), "agents_source_metadata", None))
    rendered = _render_persona_sections(snapshots, epoch)
    if sum(map(len, rendered.sections.values())) <= 64 * 1024:
        builder._persona_projection = stamp, replace(rendered, sections=rendered.sections.copy(), agents_source_metadata=None)
    else:
        builder._persona_projection = None
    return rendered


# LLM: 展示顺序/清洗/截断与旧提示逐字一致；同次diagnostic.truncated给出不完整target，不解析诊断文案。
# 函数用途: 同源渲染人格及诊断，并携带结构截断集合与渲染时代次，让变化层不把移出窗口误报删除。
def _render_persona_sections(snapshots: dict, persona_epoch: int | None = None) -> RenderedPersonaSections:
    # 长期助手 keeps agent identity and the user profile in explicitly different
    # system-prompt tiers.  Preserve our single Persona repository while making
    # the same semantic boundary unambiguous to the model: SOUL describes the
    # assistant; USER describes the current owner; AGENTS describes their work
    # agreement.  These labels carry no authority and never select an owner.
    labels = {
        "agents": "LONG-TERM WORKING AGREEMENT (how the agent and current user or group work together)",
        "soul": "ASSISTANT PERSONA (who the assistant is and how it speaks)",
        "user": "CURRENT USER OR GROUP PROFILE (stable facts and preferences)",
    }
    chunks = dict.fromkeys((*labels, "diagnostics"), "")
    diagnostics: list[dict[str, object]] = []
    for target, snapshot in snapshots.items():
        content = _strip_injection_comments(snapshot.content)
        if target == "user":
            content = _strip_empty_markdown_sections(content)
        if content.strip():
            chunks[target] = f"# Home Entry: {labels[target]}\n{content}"
        diagnostic = snapshot.diagnostic
        if diagnostic.state not in {"ok", "missing"}:
            diagnostics.append(diagnostic.to_dict())
    if diagnostics:
        chunks["diagnostics"] = (
            "# Persona Load Diagnostics\n"
            + "\n".join(
                f"- {row['target']}: state={row['state']}, truncated={row['truncated']}, "
                f"blocked_lines={row['blocked_lines']}, detail={row['detail'] or '-'}"
                for row in diagnostics
            )
        )
    return RenderedPersonaSections(chunks, frozenset(target for target, snapshot in snapshots.items()
                                                    if snapshot.diagnostic.truncated),
                                   persona_epoch=persona_epoch,
                                   agents_source_metadata=getattr(snapshots.get("agents"), "agents_source_metadata", None),
                                   unavailable_targets=frozenset(
                                       target for target, snapshot in snapshots.items()
                                       if snapshot.diagnostic.state in {"io", "security"}
                                   ))


# LLM: 仅在注入系统提示词前剥离HTML注释并收敛连续空行，不修改磁盘上的原始模板文件。
# 函数用途: 移除人格或记忆模板中的HTML引导注释以节省上下文Token。
def _strip_injection_comments(text: str) -> str:
    """注入系统提示词前剥离 HTML 注释：注释供维护者查看，Read 原文件时仍可见。
    让人格/记忆模板里的引导注释零 token——模板可带丰富填写提示,却不占每轮上下文。"""
    stripped = replace_spans(_HTML_COMMENT_RE, "-->", "", text)
    stripped = _MULTI_NEWLINE_RE.sub("\n\n", stripped)  # 注释删掉后收敛多余空行
    return stripped.strip("\n")


# LLM: 仅在内存中隐藏正文中无有效内容的二级标题模板空段落，不改动源文件。
# 函数用途: 过滤掉Markdown文本里没有实质内容的空二级章节。
def _strip_empty_markdown_sections(text: str) -> str:
    """Hide empty H2 template sections from model context without mutating source files."""

    lines = text.splitlines()
    kept: list[str] = []
    index = 0
    while index < len(lines):
        line = lines[index]
        if not line.startswith("## "):
            kept.append(line)
            index += 1
            continue
        end = index + 1
        while end < len(lines) and not lines[end].startswith("## "):
            end += 1
        section_body = lines[index + 1 : end]
        if any(item.strip() for item in section_body):
            kept.extend(lines[index:end])
        index = end
    return "\n".join(kept).strip("\n")
