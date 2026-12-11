# LLM: 能力卡来自原注册及逐轮 Skill 快照；目录和动态候选仅指导显式读取，不修改检索范围、快照或授权。
# 模块用途: 提供公开能力名卡、按需读取软指引及有界任务建议，不展开包内资源、固定任务引用或自动执行方法。
from __future__ import annotations

"""统一能力路由模块。

这里把 skill 和 tool 都抽象成 Capability Card。
后续无论是父代理给子代理下发 skill，还是下发 tool，都可以走同一套路由协议。
"""

import json
import math
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from ..common.value_parsing import dedupe_strings
from ..tooling.models import ToolModelSpec
from ..tooling.write_boundary import WRITE_TOOL_NAMES
from .config import CapabilityConfig
from .method_carry import using_method_cards
from .package_snapshot import CapabilityPackageSnapshot, package_read_parameters
from .skill_snapshot import PACKAGE_PIN_ERROR_MESSAGES, SkillSnapshot, SkillSnapshotEntry
from .skills import SkillCard

_PLAYWRIGHT_CAPABILITIES = [
    "playwright",
    "browser_automation",
    "frontend_e2e",
    "ui_testing",
    "screenshot",
]
_PLAYWRIGHT_WHEN_TO_USE = [
    "需要真实浏览器打开页面、点击按钮、截图或验证前端流程时使用",
    "需要真实浏览器验证页面渲染、表单、导航、状态变化或端到端流程并保留证据时使用",
]
_PLAYWRIGHT_NOT_WHEN_TO_USE = [
    "只需要读取静态文件或做纯文本检查时不必启动浏览器",
    "没有父级授权 command/path scope 的子代理不能自行执行 shell",
]
_PLAYWRIGHT_KEYWORDS = [
    "playwright",
    "browser",
    "chrome",
    "chromium",
    "e2e",
    "ui",
    "frontend",
    "screenshot",
    "click",
    "form",
    "浏览器",
    "前端",
    "端到端",
    "截图",
    "按钮",
    "页面",
    "表单",
    "交互",
    "渲染",
    "导航",
]

# 技能元数据最多占用上下文窗口的比例（%），防止技能说明挤占对话。
_SKILL_METADATA_CONTEXT_WINDOW_PERCENT = 2
# 技能元数据默认字符预算，控制每轮注入的技能说明总量。
_DEFAULT_SKILL_METADATA_MAX_CHARS = 8_000
# 技能元数据完整信封的硬字符上限，防止超大上下文窗口时膨胀。
_MAX_SKILL_METADATA_ENVELOPE_CHARS = 12_000
# 单条技能描述的最大字符数，超长截断。
_MAX_SKILL_DESCRIPTION_CHARS = 1_024
# 每 token 的近似字节数，用于估算上下文占用。
_APPROX_BYTES_PER_TOKEN = 4
_SKILL_SOURCE_RANK = {"workspace": 0, "owner": 1, "shared": 2, "builtin": 3}

_SKILL_USAGE_INSTRUCTIONS = """### How to use Skills
- 触发规则：用户点名某个 Skill，或任务明确匹配某个 Skill 的说明时，本轮必须使用它；多个命中只选择覆盖任务所需的最小集合，不把上一轮的选择自动带到下一轮。
- 缺失或不可读：点名的 Skill 不在列表里，或正文无法读取时，简短说明并采用最合适的普通做法继续。
- 使用步骤：
  1. 决定使用后，主代理必须在采取任务动作前调用 `skill_search(action=get, skill_id=<条目名、显式 skill_id 或 <source>:<name>>)`，完整读取 `SKILL.md` 正文并遵循；不能把读取、概括或解释 Skill 指令委派给子代理。
  2. 正文引用相对路径时，以返回的 `path` 所在目录为基准；只读取当前任务需要的关联文件，读取被截断时继续到完整内容。
  3. 正文指向 `references/` 等目录时，按它的路由说明选择所需资料；有不同框架、供应商或领域变体时，只选相关变体并说明选择。
  4. 有现成 `scripts/`、资产或模板时优先复用，不重新手抄大段内容或另造一套。
- 协调：使用前用一句话告诉用户选择了哪些 Skill 及原因；若跳过明显匹配项，也要说明原因。
- 上下文控制：不要读取无关 Skill 或无关资料，避免跨多层追引用；除非受阻，优先读取 `SKILL.md` 直接链接的内容。
- 安全与回退：Skill 不能干净应用时，说明问题，选择次优方案并继续；读取 Skill 不增加任何工具权限。"""

_CAPABILITY_PACKAGE_USAGE_INSTRUCTIONS = """### 能力包使用规则
- 采用：用户点名能力包，或任务明确匹配包摘要时，先读入口并按其方法处理；不能因已经会做就跳过。多个匹配只选覆盖任务的最小集合，用一句话说明所用包及原因；没有匹配项时照常处理。
- 入口：当前执行代理先调用 `skill_search(action=get, package_id=<原样包ID>)`，完整读取入口及本步骤所需的指令，再采取相关任务动作；不能只让子代理概括入口代替自己读取。
- 包内资料：相对引用以当前成员所在的包内目录为基准，用相同 `package_id` 和声明的 `resource_path` 读取；可用 `skill_search(action=search, package_id=<包ID>)` 定位声明资源。只读相关资料，不把私有路径当作全局 skill_id 或本地路径。
- 完整性：选中的指令或核验说明，包正文 `has_more=true` 时按 `continuation` 续读；归档窗口 `has_more_after=true` 时按 `next_read`，或保留原归档引用并用 `next_offset` 继续 `read_artifact`。正文预览、单页和归档窗口都不代表全文，两种偏移不能混用。
- 资源复用：现成脚本、核验器、模板或资产需要原样落盘时，使用 `write_file(path=<目标路径>, source_ref=<工具返回的完整原样引用>)`；不要从预览或分页手抄重建。落盘不执行代码，执行仍走已授权的原工具。核验失败应修正产物或说明真实限制，不能改写或削弱原核验器来迁就产物。
- 派工：需要子代理使用包时，在创建参数 `allowed_skills` 中明确传 `capability:<package_id>`；宿主从父级快照固定并继承版本引用，不自行编造 skill_snapshot_refs。孩子须在自身授权范围读取入口和所需资源，不能仅靠任务文字获得包权限。
- 边界：目录匹配和正文读取不增加工具、路径或网络权限。不可读时如实说明并继续可做部分；原任务失效包不能自动换用同名新版，也不能把缺失的核验说成通过。"""

_SKILL_METADATA_HEADER = ["# Available Skills", "下列是本轮可用 Skill 的 name + description + stable skill_id。普通问答没有匹配项时无需调用。"]
_SELECTED_SKILL_HEADER = ["# Selected Skills", "以下仅是本工作片展示的 Skill 名卡；使用前仍须 skill_search(action=get) 读取正文。"]
_SELECTED_METHOD_HEADER = ["# Selected Skills", "以下仅是本工作片展示的方法名卡；使用前仍须按卡片入口显式读取正文。"]
_PACKAGE_METADATA_HEADER = ["# 能力包", "下列只展示包摘要；用 skill_search(action=get, package_id=包ID) 读取入口，再在该包内选择资源。"]
_IN_USE_PACKAGE_GUIDANCE = "接着做同类的事，继续照在用包的方法和你走到的那一步；不相关的事照常处理。"


@dataclass
class CapabilityCard:
    """统一能力卡片。

    `kind` 当前主要是 `skill` 或 `tool`，但刻意保留成普通字符串。
    后续如果要加入 resource、mcp、remote_agent，也不用改 schema。"""

    id: str
    kind: str
    name: str
    description: str
    capabilities: list[str] = field(default_factory=list)
    when_to_use: list[str] = field(default_factory=list)
    not_when_to_use: list[str] = field(default_factory=list)
    keywords: list[str] = field(default_factory=list)
    risk_level: str = "low"
    side_effects: list[str] = field(default_factory=list)
    source: str = ""
    path: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)

    # LLM: Skill 与能力包只渲染各自公开引用；包内文件不会通过能力卡自动进入上下文。
    # 函数用途: 渲染可发现短卡和对应读取方式，不读取正文或增加权限。
    def render_compact(self, *, max_chars: int = 0) -> str:
        """渲染短卡片。

        `max_chars=0` 表示不限制。这里先用字符数估算，未来接 tokenizer 后
        再替换成精确 token 控制。"""

        lines = [
            f"- {self.kind}:{self.name} [{self.risk_level}]",
            f"  说明：{self.description}",
        ]
        if self.capabilities:
            lines.append(f"  能力：{', '.join(self.capabilities)}")
        if self.when_to_use:
            lines.append(f"  何时使用：{'; '.join(self.when_to_use[:3])}")
        if self.not_when_to_use:
            lines.append(f"  不适用：{'; '.join(self.not_when_to_use[:2])}")
        if self.side_effects:
            lines.append(f"  副作用：{', '.join(self.side_effects)}")
        if self.kind == "skill" and self.metadata.get("stable_id"):
            lines.append(
                f"  正文：调用 skill_search，action=get，skill_id={self.metadata['stable_id']}"
            )
        elif self.kind == "capability_package":
            lines.append(f"  正文：调用 skill_search，action=get，package_id={self.metadata['package_id']}")
        text = "\n".join(lines)
        if max_chars and len(text) > max_chars:
            return text[:max_chars] + "\n  ... 已截断"
        return text


@dataclass
class CapabilitySearchHit:
    """能力检索命中结果。"""

    card: CapabilityCard
    score: float
    reasons: list[str]


# LLM: 原快照及静态注册仍是能力目录；名卡和包候选只用于本次上下文，候选不能重新加入宿主未选包或改变读取权限。
# 类用途: 为模型检索可用能力，渲染预算索引、选中短卡和包级动态建议，不读取私有资源。
class CapabilityRouter:
    """统一能力路由器。

    它不负责执行工具，也不负责展开 skill 正文。
    它只回答一个问题：当前能力缺口最可能需要哪些 skill/tool card？"""

    def __init__(
        self,
        *,
        config: CapabilityConfig | None = None,
        skill_snapshot: SkillSnapshot | None = None,
        skill_snapshot_provider: Callable[[], SkillSnapshot] | None = None,
        tool_specs: list[ToolModelSpec] | None = None,
        extra_cards: list[CapabilityCard] | None = None,
    ):
        self.config = config or CapabilityConfig()
        self._cards: dict[str, CapabilityCard] = {}
        self._skill_snapshot = skill_snapshot
        self._skill_snapshot_provider = skill_snapshot_provider
        for spec in tool_specs or []:
            self.register(from_tool_model_spec(spec))
        for card in default_capability_cards():
            self.register(card)
        for card in extra_cards or []:
            self.register(card)

    def register(self, card: CapabilityCard) -> None:
        """注册或覆盖一张能力卡。"""

        self._cards[card.id] = card

    def cards(self, *, kinds: set[str] | None = None) -> list[CapabilityCard]:
        """返回当前能力卡。"""

        cards = self._current_cards(kinds)
        if kinds is None:
            return cards
        return [card for card in cards if card.kind in kinds]

    # LLM: 原快照保留授权边界；宿主绑定的脚本/流程只读元数据，不展平包内成员，不授执行权。
    # 函数用途: 汇集本轮公开可见的工具、Skill 与能力包卡片。
    def _current_cards(self, kinds: set[str] | None = None) -> list[CapabilityCard]:
        snapshot = self._snapshot()
        static = list(self._cards.values())
        if snapshot is None:
            return static
        non_skills = [card for card in static if card.kind not in {"skill", "capability_package"}]
        skills = [from_skill_snapshot_entry(entry) for entry in snapshot.enabled_entries()]
        packages = [from_capability_package(package) for package in snapshot.packages]
        from .decision_candidates import asset_cards_for_agent
        agent = getattr(self._skill_snapshot_provider, '__self__', None)
        assets = (asset_cards_for_agent(agent)
                  if (kinds is None or set(kinds) & {'script', 'workflow'})
                  and getattr(getattr(agent, 'home_paths', None), 'owner_id', None) == snapshot.owner_id else [])
        return [*non_skills, *skills, *packages, *assets]

    def _snapshot(self) -> SkillSnapshot | None:
        if self._skill_snapshot_provider is not None:
            return self._skill_snapshot_provider()
        return self._skill_snapshot

    # LLM: skill 树的类目索引(千级地基):prompt 常驻成本=每类一行,与 skill
    #   总数解耦——千个 skill 也只占类目数行。聚合描述取该类第一张卡的描述
    #   截断(类目自身无描述文件时的合理默认)。
    # 函数用途: 给模型一张"技能书架的目录页":有哪些类、各几本、大概讲什么。
    def render_category_index(self) -> str:
        skills = self.cards(kinds={"skill"})
        if not skills:
            return ""
        by_category: dict[str, list[CapabilityCard]] = {}
        for card in skills:
            category = str(card.metadata.get("category") or "general")
            by_category.setdefault(category, []).append(card)
        # 类目级索引,与 skill 总数解耦:60 个 skill 也只有类目行数,千级 skill 不爆 context
        # ——这是"千级地基"的硬约束(test_category_index_decoupled_from_skill_count)。具体
        # skill 不在此常驻,靠检索命中按需注入完整卡(_skill_context_chunks 的 Matched Skills);
        # 可发现性另由内置 skill 镜像到 home(builtin_seed)+ home 索引补上。标题融入精简人格
        # 引导:让模型动手前先想"有没有现成 skill 该用",再 skill_search,别凭直觉硬上。
        lines = [
            "# Skill Categories（动手前先想一想:接下来这步,有没有哪个 skill 正好用得上?有就用 "
            "skill_search 检索、照它正文的方法做,别图省事凭直觉硬上,辜负用户的托付）"
        ]
        for category in sorted(by_category):
            cards = by_category[category]
            sample = cards[0].description[:40]
            lines.append(
                f"- {category}（{len(cards)} 个）：{sample}…"
                if len(cards) > 1
                else f"- {category}：{sample}"
            )
        return "\n".join(lines)

    # LLM: 在用身份只与当前授权卡相交，按冻结的首次使用顺序优先显示；required 复用原必显，不扩权。
    #   纯Skill选择保持冻结标题字节；脚本/流程才用方法标题，预算也按同一标题计费。
    # 函数用途: 渲染Skill及选中脚本/流程短卡；共用原预算，不改变快照或授权，也不读取或执行正文。
    def render_skill_metadata_index(
        self, *, context_window_tokens: int | None = None,
        selected_skill_ids: tuple[str, ...] | None = None,
        required_skill_ids: tuple[str, ...] = (),
        in_use_method_ids: tuple[str, ...] = (),
        query: str = "",
    ) -> str:
        """Render 会话运行时 model-visible Skill metadata within a 2% budget.

        The model sees each included skill's name, short description, and stable
        id, then loads the body explicitly with ``skill_search``.  No skill is
        auto-selected or granted by this renderer.
        """

        agent = getattr(self._skill_snapshot_provider, '__self__', None)
        params = getattr(agent, '_current_run_params', None)
        if selected_skill_ids is None:
            return self._render_public_method_index(context_window_tokens=context_window_tokens,
                required_skill_ids=required_skill_ids, in_use_method_ids=in_use_method_ids, query=query)
        query = query or str(getattr(params, 'user_prompt', '') or '')
        skills = sorted(
            [card for card in self.cards(kinds={"skill", "script", "workflow"}) if card.kind == "skill"
             or card.metadata.get("stable_id") in (*(selected_skill_ids or ()), *required_skill_ids, *in_use_method_ids)],
            key=lambda card: (
                -score_card(query, card)[0] if query else 0,
                _SKILL_SOURCE_RANK.get(str(card.source or ""), 99),
                card.name,
                str(card.metadata.get("stable_id") or ""),
            ),
        )
        budget = _skill_metadata_budget(context_window_tokens)
        total_budget = budget
        unavailable_text = _render_unavailable_package_references(self._snapshot())
        budget = _SkillMetadataBudget(max(0, budget.limit - budget.cost(unavailable_text + "\n\n" if unavailable_text else "")), budget.token_based)
        attrs = getattr(params, 'task_attributes', None) or {}
        packages = sorted(self.cards(kinds={"capability_package"}), key=lambda card: _package_priority(card, query, attrs))
        if selected_skill_ids is None:
            skills = [card for card in skills if card.metadata.get("recommended",True) or card.metadata.get("stable_id") in {*required_skill_ids,*in_use_method_ids}]
        skills = using_method_cards(skills, in_use_method_ids)
        packages = using_method_cards(packages, in_use_method_ids)
        required_skill_ids = (*required_skill_ids, *in_use_method_ids)
        minimum_text = _minimum_metadata_index(skills, packages, total_budget, selected_skill_ids, required_skill_ids, unavailable_text)
        package_limit = max(1, budget.limit // 2) if skills else budget.limit
        if skills and packages:
            skill_fixed = _selected_metadata_header(skills) if selected_skill_ids is not None else [*_SKILL_METADATA_HEADER, _SKILL_USAGE_INSTRUCTIONS]
            package_fixed = [*_PACKAGE_METADATA_HEADER, _CAPABILITY_PACKAGE_USAGE_INSTRUCTIONS]
            if any(card.metadata.get("conversation_in_use") for card in packages):
                package_fixed.append(_IN_USE_PACKAGE_GUIDANCE)
            skill_floor = _metadata_floor(skills, budget, skill_fixed, required_skill_ids)
            package_floor = _metadata_floor(packages, budget, package_fixed, required_skill_ids)
            separator_cost = budget.cost("\n\n")
            # 两个完整外壳放得下时才重分配；极小合成预算仍沿原有兜底，不挤掉必要身份。
            if skill_floor + package_floor + separator_cost <= budget.limit:
                package_limit = min(max(package_limit, package_floor), budget.limit - skill_floor - separator_cost)
        package_budget = _SkillMetadataBudget(package_limit, budget.token_based)
        package_text, package_cost = _render_package_metadata(packages, package_budget, selected_skill_ids, required_skill_ids)
        package_text = "\n\n".join(text for text in (unavailable_text, package_text) if text)
        budget = _SkillMetadataBudget(max(0, budget.limit - package_cost - (budget.cost("\n\n") if package_cost else 0)), budget.token_based)
        skill_text = ""
        if skills and selected_skill_ids is not None:
            skill_text = _render_selected_skill_metadata(skills, budget, selected_skill_ids, required_skill_ids)
        elif skills:
            skill_text = _render_public_skill_metadata(skills, budget, required_skill_ids)
        text = "\n\n".join(part for part in (package_text, skill_text) if part)
        # 完整拼接是最后观察点：分区token向上取整的几字节边界也不能把真实预算误判成合成兜底。
        if total_budget.cost(minimum_text) <= total_budget.limit < total_budget.cost(text):
            text = minimum_text
        return _enforce_skill_catalog_envelope(text, skills, packages, unavailable_text, selected_skill_ids, required_skill_ids)

    # LLM: 公开技能与方法树只依赖库存；包沿原独立排序和用法，选中模式仍由原路径负责。
    #   无资产时预留固定包分区，不借用本轮包的空余量，字符限额也按同一静态分区裁剪。
    # 函数用途: 生成固定公开目录，无资产时沿用原技能行与2%预算而不受包在用标记挤压。
    def _render_public_method_index(self, *, context_window_tokens=None, required_skill_ids=(),
                                   in_use_method_ids=(), query=""):
        from .method_tree import (
            build_method_tree,
            is_opaque_undescribed_lesson_skill,
            render_method_catalog,
        )

        ranks = {"workspace": 0, "owner": 1, "shared": 2, "builtin": 3}
        skills = sorted([card for card in self.cards(kinds={"skill"})
                         if card.metadata.get("recommended", True) and card.metadata.get("hidden") is not True],
                        key=lambda card: (ranks.get(card.source, len(ranks)), card.name.casefold(),
                                          str(card.metadata.get("stable_id") or "")))
        agent = getattr(self._skill_snapshot_provider, '__self__', None)
        params = getattr(agent, '_current_run_params', None)
        package_query = query or str(getattr(params, 'user_prompt', '') or '')
        attrs = getattr(params, 'task_attributes', None) or {}
        packages = self.cards(kinds={"capability_package"})
        baseline_packages = sorted(packages, key=lambda card: _package_priority(card, "", {}))
        budget = _skill_metadata_budget(context_window_tokens)
        total_budget = budget
        unavailable = _render_unavailable_package_references(self._snapshot())
        budget = _SkillMetadataBudget(max(0, budget.limit - budget.cost(unavailable + "\n\n" if unavailable else "")), budget.token_based)
        package_budget, skill_budget = _public_metadata_partition(skills, baseline_packages, budget, required_skill_ids)
        pinned_skill_ids = tuple(dict.fromkeys(
            str(item).strip() for item in (*required_skill_ids, *in_use_method_ids) if str(item).strip()
        ))
        pinned_set = frozenset(pinned_skill_ids)
        descriptors = _public_method_descriptors(self, skills)
        tree = build_method_tree(descriptors)
        has_methods = any(node["kind"] in {"workflow", "script"} for node in tree["nodes"].values()) or bool(tree["monitors"])
        visible_skills = skills if has_methods else [
            card for card in skills
            if str(card.metadata.get("stable_id") or "").strip() in pinned_set
            or str(card.name or "").strip() in pinned_set
            or not is_opaque_undescribed_lesson_skill(card.name, card.description)
        ]
        if has_methods:
            skill_text = render_method_catalog(descriptors, skill_usage_instructions=_SKILL_USAGE_INSTRUCTIONS,
                skill_header=_SKILL_METADATA_HEADER, bytes_per_token=_APPROX_BYTES_PER_TOKEN,
                pinned_skill_ids=pinned_skill_ids)["text"]
        else:
            skill_text = _render_public_skill_metadata(visible_skills, skill_budget, required_skill_ids) if visible_skills else ""
        packages = using_method_cards(sorted(packages, key=lambda card: _package_priority(card, package_query, attrs)), in_use_method_ids)
        package_text, _ = _render_package_metadata(packages, package_budget, None, (*required_skill_ids, *in_use_method_ids))
        if not has_methods:
            char_budget = _SkillMetadataBudget(max(0, _MAX_SKILL_METADATA_ENVELOPE_CHARS
                - (len(unavailable) + 2 if unavailable else 0)), False)
            package_chars, skill_chars = _public_metadata_partition(visible_skills, baseline_packages, char_budget, required_skill_ids)
            if len(package_text) > package_chars.limit:
                package_text, _ = _render_package_metadata(packages, package_chars, None, (*required_skill_ids, *in_use_method_ids))
            if len(skill_text) > skill_chars.limit:
                skill_text = _render_public_skill_metadata(visible_skills, skill_chars, required_skill_ids) if visible_skills else ""
        package_text = "\n\n".join(part for part in (unavailable, package_text) if part)
        text = "\n\n".join(part for part in (package_text, skill_text) if part)
        if has_methods:
            return text
        # 无固定方法仍沿原完整信封；在用包保留原必显，但不能顺带提升在用Skill。
        required = (*required_skill_ids, *(card.metadata["stable_id"] for card in packages
                                          if card.metadata.get("conversation_in_use")))
        minimum = _minimum_metadata_index(skills, packages, total_budget, None, required, unavailable)
        if total_budget.cost(minimum) <= total_budget.limit < total_budget.cost(text):
            text = minimum
        return _enforce_skill_catalog_envelope(text, skills, packages, unavailable, None, required)

    def search(
        self,
        query: str,
        *,
        limit: int | None = None,
        kinds: set[str] | None = None,
        extra_cards: tuple[CapabilityCard, ...] = (),
    ) -> list[CapabilitySearchHit]:
        """检索候选能力。

        `limit=None` 时使用配置里的 `capability_candidate_limit`。
        `limit=0` 表示不限制。"""

        # 注意：路由器构造时 self.config 是 AgentConfig，上面没有 capability_candidate_limit；watch_service 之后才换成
        # CapabilityConfig 快照。生产调用都显式传 limit，新调用方也必须显式传，不能依赖 limit=None。
        effective_limit = self.config.capability_candidate_limit if limit is None else limit
        cards = {card.id: card for card in [*self.cards(kinds=kinds), *extra_cards] if kinds is None or card.kind in kinds}
        hits = rank_cards(query, cards.values())
        from .business_capabilities import (
            BusinessCapabilityRequest,
            business_context_for_host,
            resolve_business_capabilities,
        )

        host = getattr(self._skill_snapshot_provider, '__self__', None)
        context = business_context_for_host(host)
        if context is not None:
            resolved = resolve_business_capabilities(context=context,
                request=BusinessCapabilityRequest(query, effective_limit, tuple(hits)), host=host)
            return list(resolved.hits)
        if effective_limit == 0:
            return hits
        return hits[:effective_limit]

    def render_candidates(
        self,
        query: str,
        *,
        limit: int | None = None,
        kinds: set[str] | None = None,
    ) -> str:
        """把候选能力渲染成给代理看的短说明。"""

        hits = self.search(query, limit=limit, kinds=kinds)
        if not hits:
            return "# Candidate Capabilities\n当前没有明显匹配的 skill/tool card。"
        blocks: list[str] = []
        for hit in hits:
            reason_text = "；".join(hit.reasons) or "与当前能力缺口相关"
            blocks.append(f"{hit.card.render_compact()}\n  推荐理由：{reason_text}")
        return "# Candidate Capabilities\n" + "\n\n".join(blocks)

    # LLM: 仅复用 scoped search 的元数据评分；先按宿主选中集合过滤再限数，完整读取参数随卡保留，不预读、不 pin、不授予权限。
    #   推荐门槛（learnpack 第 6 步）：没有宿主一次选择时只推荐 has_strong_match 的包（声明的名称、能力或关键词整个出现在提问里），
    #   只撞上描述常用词的不推荐；宿主选中的包照旧（选择本身已判断过相关）。改门槛要同步 test_pack_recommendation_threshold。
    # 函数用途: 在现有元数据预算内展示本轮相关包摘要；宿主负责开关与工具权限，空结果保持原提示字节。
    def render_package_recommendations(
        self, query: str, *, limit: int | None = None,
        context_window_tokens: int | None = None,
        selected_skill_ids: tuple[str, ...] | None = None,
    ) -> str:
        # 自动推荐只消费有界语义查询；runner 信封可能很长，不能让可选发现阻断模型启动。
        # 主动 search 与业务请求仍沿原严格输入校验，不在这些公共入口静默裁剪。
        from .business_capabilities import BUSINESS_CAPABILITY_QUERY_MAX_CHARS

        query = query[:BUSINESS_CAPABILITY_QUERY_MAX_CHARS]
        hits = self.search(query, limit=0, kinds={"capability_package"})
        if selected_skill_ids is not None:
            cards = [hit.card for hit in hits if hit.card.id in selected_skill_ids]
        else:
            cards = [hit.card for hit in hits if has_strong_match(query, hit.card)]
        # 注意：路由器构造时 self.config 是 AgentConfig，上面没有 capability_candidate_limit；watch_service 之后才换成
        # CapabilityConfig 快照。生产调用都显式传 limit，新调用方也必须显式传，不能依赖 limit=None。
        effective_limit = self.config.capability_candidate_limit if limit is None else limit
        if effective_limit:
            cards = cards[:effective_limit]
        if not cards:
            return ""
        header = ("# 本轮能力包候选\n以下仅是本轮相关的方法建议，不增加授权；"
                  "匹配任务时先将 next_read 原样交给 skill_search 读取入口。")
        budget = _skill_metadata_budget(context_window_tokens)
        remaining = _SkillMetadataBudget(max(0, budget.limit - _line_cost(budget, header)), budget.token_based)
        rendered, _, _ = _render_skill_metadata_lines(cards, remaining, line_renderer=_package_recommendation_line)
        return header + "\n" + "\n".join(rendered) if rendered else ""


def from_skill_card(card: SkillCard) -> CapabilityCard:
    """把 Skill Card 映射成统一能力卡。"""

    return CapabilityCard(
        id=f"skill:{card.name}",
        kind="skill",
        name=card.name,
        description=card.description,
        capabilities=card.capabilities,
        when_to_use=[card.when_to_use] if card.when_to_use else [],
        keywords=[*card.tags, *card.capabilities, *card.tools_required],
        risk_level=card.risk_level,
        source=card.source,
        path=str(card.path),
        metadata={
            "stable_id": f"{card.scope}:{card.name}",
            "scope": card.scope,
            "category": card.category,
            "platforms": card.platforms,
            "tools_required": card.tools_required,
        },
    )


# LLM: 绑定与可见性来自冻结entry；卡片身份和来源仍由授权条目覆盖，不预读正文。
# 函数用途: 保留Skill原短卡，并把冻结refs传给公开方法树。
def from_skill_snapshot_entry(entry: SkillSnapshotEntry) -> CapabilityCard:
    card = from_skill_card(entry.to_card())
    card.id = f"skill:{entry.stable_id}"
    card.path = ""
    card.metadata = {**getattr(entry, "asset_metadata", {}), **card.metadata}
    card.metadata["refs"] = getattr(entry, "refs", {})
    card.metadata["source"] = entry.source
    card.metadata["stable_id"] = entry.stable_id
    card.metadata["content_sha256"] = entry.content_sha256
    card.metadata["recommended"] = entry.recommended
    return card


# LLM: 卡片只含公开声明；scope兼容直接字段与metadata，绑定activation代次；不附带私有成员或宿主路径。
# 函数用途: 将能力包摘要加入统一软召回，同时保持独立于全局 Skill 的类别。
def from_capability_package(package: CapabilityPackageSnapshot) -> CapabilityCard:
    return CapabilityCard(
        id=package.stable_id, kind="capability_package", name=package.package_id,
        description=package.description, keywords=list(package.keywords),
        when_to_use=[package.summary], source=package.source,
        metadata={**package.to_ref(), "version": package.version,
                  'activation_id':str(getattr(package, 'activation_id', '') or ''),
                  'application_scope':getattr(package, 'application_scope', None) or (getattr(package, 'metadata', None) or {}).get('application_scope')},
    )


def from_tool_model_spec(spec: ToolModelSpec) -> CapabilityCard:
    """把当前模型工具契约映射成统一能力卡。"""

    side_effects, risk_level = classify_tool_model_risk(spec)
    return CapabilityCard(
        id=f"tool:{spec.name}",
        kind="tool",
        name=spec.name,
        description=spec.description,
        capabilities=[spec.category, spec.name],
        when_to_use=spec.use_cases,
        not_when_to_use=spec.avoid_when,
        keywords=spec.keywords,
        risk_level=risk_level,
        side_effects=side_effects,
        source="builtin_tool_registry",
        metadata={
            "parameters": spec.parameter_descriptions,
            "examples": spec.examples,
        },
    )


def default_capability_cards() -> list[CapabilityCard]:
    return [_playwright_capability_card()]


def _playwright_capability_card() -> CapabilityCard:
    return CapabilityCard(
        id="builtin:playwright-browser-testing",
        kind="tool",
        name="controlled_exec",
        description=(
            "Playwright browser automation ability for frontend E2E, screenshots, "
            "click/form checks, and UI smoke tests inside authorized workspaces."
        ),
        capabilities=list(_PLAYWRIGHT_CAPABILITIES),
        when_to_use=list(_PLAYWRIGHT_WHEN_TO_USE),
        not_when_to_use=list(_PLAYWRIGHT_NOT_WHEN_TO_USE),
        keywords=list(_PLAYWRIGHT_KEYWORDS),
        risk_level="medium",
        side_effects=["local_process", "browser_automation", "filesystem_read"],
        source="builtin_capability_card",
        metadata={"package": "playwright", "execution_tool": "controlled_exec"},
    )


# LLM: Capability cards must classify every canonical filesystem mutation tool
# through WRITE_TOOL_NAMES; a newly exposed editor cannot fall back to read-only risk.
# 函数用途: 给工具卡补基础风险分类，确保所有文件写工具都按高风险写入能力展示。
def classify_tool_model_risk(spec: ToolModelSpec) -> tuple[list[str], str]:
    """给现有工具补一层基础风险分类。

    这不是最终安全策略，只是 Tool Card 的初始风险信号。
    后续可以在 tool card 里继续扩展更细的权限和确认机制。"""

    name = spec.name
    if name in WRITE_TOOL_NAMES:
        return ["filesystem_write"], "high"
    if name == "web_fetch":
        return ["network_read", "network_request"], "medium"
    if name == "web_search":
        return ["network_read"], "medium"
    if spec.category == "filesystem":
        return ["filesystem_read"], "low"
    return [], "low"


# LLM: 本轮能力包候选的推荐门槛（learnpack 第 6 步）：卡片声明的名称、能力或关键词要整个出现在提问里才算强命中（忽略大小写；
#   纯 ASCII 的词两头不能紧挨英文字母，免得 "r" 撞上 "report"）。只撞上描述、适用场景里的词，或提问切出来的片段撞上关键词的
#   一部分（如"工作目录"里的"工作"撞上"相关工作"）都不算。只给 render_package_recommendations 用；score_card 的分数和 search
#   排序不变，skill_search 主动搜照旧能按描述搜到。纯函数。
# 函数用途: 判断提问里有没有出现能力卡声明的名称、能力或关键词。
def has_strong_match(query: str, card: CapabilityCard) -> bool:
    positive, _ = _positive_negative(query)
    if score_card(query, card)[0] <= 0:
        return False
    declared = any(_declared_term_in(term.strip().lower(), positive.lower()) for term in (card.name, *card.capabilities, *card.keywords))
    overlap = set(tokenize(positive)) & set(tokenize(' '.join([card.description, *card.when_to_use, *card.keywords])))
    concepts = {token for token in overlap if not any(token != other and token in other for other in overlap)}
    return declared or len(concepts) >= 2


# LLM: 应用范围各维AND、维内取交集，只重排已授权包；精确scalar范围继续支持，不按scope扩大权限。
# 函数用途: 按本轮偏好、多维应用范围和查询相关性排序包目录。
def _package_priority(card, query, attrs):
    scope = card.metadata.get('application_scope')
    applies = isinstance(scope, dict) and bool(scope) and _scope_matches(scope, attrs)
    if isinstance(scope, (str, list, tuple)):
        requested = attrs.get('application_scope')
        applies = bool(requested) and (requested == scope if isinstance(scope, str) else requested in scope)
    preferred = attrs.get('preferred_pack_ids') or ()
    return (not (card.name in preferred or card.id in preferred), not applies,
            -score_card(query, card)[0] if query else 0, card.name)


# LLM: 四维归一/交集/AND不变，空列表表示不限制；缺维/坏类型不匹配，未知维仍精确相等。
# 函数用途: 核对工作台、领域、工作区标签的别名和每个已声明范围。
def _scope_matches(scope, attrs):
    aliases = {'workbenches':('workbench_id','workbench','workbenches'),
               'domains':('domain','domains'), 'workspace_tags':('workspace_tags','workspace_tag','tags'),
               'channels':('channel','channels')}
    for key, expected in scope.items():
        if key not in aliases:
            if attrs.get(key) != expected:
                return False
            continue
        required = _scope_values(expected)
        if isinstance(expected, list) and not expected:
            continue
        if required.intersection({'*', 'all'}):
            continue
        actual = {value for alias in aliases[key] for value in _scope_values(attrs.get(alias))}
        if not required.intersection(actual):
            return False
    return True


# LLM: 字符串或字符串序列/set按strip+casefold归一；不从自然语言或对象猜取值，不授予范围。
# 函数用途: 将标量或列表规范成范围值集合，坏形状当不匹配。
def _scope_values(value):
    if isinstance(value, str):
        return {value.strip().casefold()} if value.strip() else set()
    return {item.strip().casefold() for item in value if item.strip()} if isinstance(value, (list, tuple, set, frozenset)) and all(isinstance(item, str) for item in value) else set()


# LLM: 否定短语仅影响软排序，不按自然语言裁定执行或权限；保留分句后的正面需求。
# 函数用途: 从中英文能力说明或提问分离肯定段和否定段。
def _positive_negative(text):
    negatives = re.findall(r'(?:不用于|不适用于|别做|不要|not\s+for\s+)([^，。；,;\n]+)', text, re.I)
    positive = re.sub(r'(?:不用于|不适用于|别做|不要|not\s+for\s+)[^，。；,;\n]+', ' ', text, flags=re.I)
    return positive, negatives


# LLM: 空词不算；纯 ASCII 的词要求两头不紧挨英文字母，其余（含中文）按子串。纯函数。
# 函数用途: 判断一个声明的词是否整个出现在（已转小写的）提问里。
def _declared_term_in(term: str, lowered_query: str) -> bool:
    if not term:
        return False
    if term.isascii():
        return re.search(rf"(?<![a-z]){re.escape(term)}(?![a-z])", lowered_query) is not None
    return term in lowered_query


# LLM: 负面说明从正向haystack剔除；query否定和不适用命中扣分只影响软推荐，绝非权限判断。
# 函数用途: 给有效查询打可解释分数，避免问候在说明和关键词中制造伪命中。
def score_card(query: str, card: CapabilityCard, *, weights: dict[str, float] | None = None) -> tuple[float, list[str]]:
    """用可解释的关键词规则给能力卡打分；weights 是一次检索内各查询片段的稀有度权重（见 rank_cards）。"""

    positive, query_negatives = _positive_negative(query)
    description, card_negatives = _positive_negative(card.description)
    tokens = tokenize(positive)
    if card.name.lower() in _ZH_REQUEST_STOPWORDS and _declared_term_in(card.name.lower(), query.lower()):
        tokens = dedupe_strings([card.name.lower(), *tokens])
    if not tokens:
        return 0.0, []
    haystacks = {
        "name": card.name.lower(),
        "kind": card.kind.lower(),
        "description": description.lower(),
        "capabilities": " ".join(card.capabilities).lower(),
        "keywords": " ".join(card.keywords).lower(),
        "when_to_use": " ".join(card.when_to_use).lower(),
        "not_when_to_use": " ".join(card.not_when_to_use).lower(),
    }
    haystacks = {key:_synonym_text(value) for key,value in haystacks.items()}
    score = 0.0
    reasons: list[str] = []
    for token in tokens:
        token_score = 0.0
        if token in haystacks["name"]:
            token_score += 6.0
            reasons.append(f"命中名称'{token}'")
        if token in haystacks["capabilities"]:
            token_score += 5.0
            reasons.append(f"命中能力'{token}'")
        if token in haystacks["keywords"]:
            token_score += 4.0
            reasons.append(f"命中关键词'{token}'")
        if token in haystacks["kind"]:
            token_score += 2.0
            reasons.append(f"命中类型'{token}'")
        if token in haystacks["description"] or token in haystacks["when_to_use"]:
            token_score += 1.5
            reasons.append(f"命中描述'{token}'")
        score += token_score * (weights.get(token, 1.0) if weights else 1.0)
    exclusions = [*card_negatives, *(part for text in card.not_when_to_use for part in (_positive_negative(text)[1] or [text]))]
    if any(_negative_match(tokens, text, positive) for text in exclusions if text.strip()):
        score = -max(score, 1.0)
        reasons.append('命中不适用场景')
    affirmative = ' '.join(haystacks[key] for key in ('name','description','capabilities','keywords','when_to_use'))
    if any(_negative_match(tokenize(affirmative), text, affirmative) for text in query_negatives):
        score = -max(score, 1.0)
        reasons.append('用户明确排除此能力')
    return score, dedupe_strings(reasons)


# LLM: 只在一次检索的候选集里算：片段出现在越多资产里权重越低（IDF）。中文按 2～4 字片段切，"数据汇总"会拆出
#   "数据""汇总"等处处都有的片段，不加权时这些常见片段的分数叠起来，会把名字里有少见词"周报"的资产压下去（MiniMax s61）。
# 函数用途: 返回查询各片段的权重；候选不足两个或查询没有片段时不加权。
def _token_weights(query: str, cards: list[CapabilityCard]) -> dict[str, float] | None:
    tokens = tokenize(_positive_negative(query)[0])
    if len(cards) < 2 or not tokens:
        return None
    texts = [_synonym_text(" ".join([card.name, card.kind, card.description, *card.capabilities, *card.keywords,
                                     *card.when_to_use]).lower()) for card in cards]
    return {token: math.log(1 + len(texts) / (1 + sum(token in text for text in texts))) for token in tokens}


# LLM: skill_search（router.search）与脚本、工作流、监控工具的 search 共用这一套打分，只留正分，分数高的在前。
# 函数用途: 按查询给一组能力卡打分排序。
def rank_cards(query: str, cards) -> list[CapabilitySearchHit]:
    cards = list(cards)
    weights = _token_weights(query, cards)
    hits: list[CapabilitySearchHit] = []
    for card in cards:
        score, reasons = score_card(query, card, weights=weights)
        if score > 0:
            hits.append(CapabilitySearchHit(card=card, score=score, reasons=reasons[:4]))
    hits.sort(key=lambda item: (-item.score, item.card.kind, item.card.name))
    return hits


# LLM: 否定场景需覆盖大部分限定词，不能因为长条件只撞到“浏览器”就排除正常浏览器任务。
# 函数用途: 区分准确的不适用需求与条件说明里的偶然词重叠。
def _negative_match(tokens, text, positive):
    excluded = set(tokenize(text))
    overlap = excluded & set(tokens)
    return text.strip().lower() in positive.lower() or (len(overlap) >= 2 and len(overlap) >= .7 * len(excluded))


@dataclass(frozen=True)
class _SkillMetadataBudget:
    limit: int
    token_based: bool

    def cost(self, text: str) -> int:
        if self.token_based:
            return (
                len(text.encode("utf-8")) + _APPROX_BYTES_PER_TOKEN - 1
            ) // _APPROX_BYTES_PER_TOKEN
        return len(text)


# LLM: 12k硬信封按当前Skill/方法标题同口径复核；必要时按字符预算重渲染，不切断身份。
# 函数用途: 为公开、选择及能力包混合目录共用一个最终字符限额入口。
def _enforce_skill_catalog_envelope(text, skills, packages, unavailable_text, selected_skill_ids, required_skill_ids):
    if len(text) <= _MAX_SKILL_METADATA_ENVELOPE_CHARS:
        return text
    total_char_budget = _SkillMetadataBudget(_MAX_SKILL_METADATA_ENVELOPE_CHARS, False)
    minimum_char_text = _minimum_metadata_index(skills, packages, total_char_budget, selected_skill_ids, required_skill_ids, unavailable_text)
    char_budget = _SkillMetadataBudget(
        max(0, _MAX_SKILL_METADATA_ENVELOPE_CHARS - (len(unavailable_text) + 2 if unavailable_text else 0)), False,
    )
    pkg_limit = max(1, char_budget.limit // 2) if skills else char_budget.limit
    if skills and packages:
        skill_fixed = _selected_metadata_header(skills) if selected_skill_ids is not None else [*_SKILL_METADATA_HEADER, _SKILL_USAGE_INSTRUCTIONS]
        package_fixed = [*_PACKAGE_METADATA_HEADER, _CAPABILITY_PACKAGE_USAGE_INSTRUCTIONS]
        if any(card.metadata.get("conversation_in_use") for card in packages):
            package_fixed.append(_IN_USE_PACKAGE_GUIDANCE)
        skill_floor = _metadata_floor(skills, char_budget, skill_fixed, required_skill_ids)
        package_floor = _metadata_floor(packages, char_budget, package_fixed, required_skill_ids)
        if skill_floor + package_floor + 2 <= char_budget.limit:
            pkg_limit = min(max(pkg_limit, package_floor), char_budget.limit - skill_floor - 2)
    pkg_text, pkg_cost = _render_package_metadata(packages, _SkillMetadataBudget(pkg_limit, False), selected_skill_ids, required_skill_ids)
    pkg_text = "\n\n".join(item for item in (unavailable_text, pkg_text) if item)
    remaining = _SkillMetadataBudget(max(0, char_budget.limit - pkg_cost - (2 if pkg_cost else 0)), False)
    skill_text = ""
    if skills and selected_skill_ids is not None:
        skill_text = _render_selected_skill_metadata(skills, remaining, selected_skill_ids, required_skill_ids)
    elif skills:
        skill_text = _render_public_skill_metadata(skills, remaining, required_skill_ids)
    text = "\n\n".join(part for part in (pkg_text, skill_text) if part)
    if len(minimum_char_text) <= _MAX_SKILL_METADATA_ENVELOPE_CHARS < len(text):
        text = minimum_char_text
    return text


# LLM: 完整外壳计入原字符/token预算；放不下外壳和最低引用的合成小预算沿旧兜底，必要身份永不截断。
#   目录放得下时仍保持原字节；在用项保留普通目录格式，不读取线程或新增身份。
# 函数用途: 装配普通 Skill 目录、预算说明与使用规则，供公开能力索引复用。
def _render_public_skill_metadata(skills: list, budget: _SkillMetadataBudget, required: tuple[str, ...] = ()) -> str:
    omitted_notice = f"- 2% Skill metadata 预算不足，另有 {len(skills)} 个 Skill 未显示；仍可用 skill_search(action=search) 按需求检索。"
    short_notice = "- 部分 description 已为适配 2% Skill metadata 预算而缩短；stable id 与 Skill 正文未改变。"
    fixed = [*_SKILL_METADATA_HEADER, _SKILL_USAGE_INSTRUCTIONS]
    line_budget, bounded = _metadata_line_budget(skills, budget, fixed, [omitted_notice, short_notice], required)
    rendered, omitted, descriptions_shortened = _render_public_skill_lines(skills, line_budget, required)
    notice = ""
    if omitted:
        notice = f"- 2% Skill metadata 预算不足，另有 {omitted} 个 Skill 未显示；仍可用 skill_search(action=search) 按需求检索。"
    elif descriptions_shortened:
        notice = short_notice
    return _metadata_text(skills, budget, _SKILL_METADATA_HEADER, rendered, [_SKILL_USAGE_INSTRUCTIONS], notice, bounded, required)


# LLM: 在用卡已由 using_method_cards 排在最前；先按"至少放得下名字和编号"的下限渲染在用卡，再用剩余预算渲染其余卡，
#   没有在用卡时等同原来一次渲染全部（字节不变）。省略数只计其余卡，在用卡不会被省略。
# 函数用途: 普通目录下保证本会话在用的 skill 一定显示，其余照原裁剪规则。
def _render_public_skill_lines(skills: list, budget: _SkillMetadataBudget, required: tuple[str, ...] = ()) -> tuple[list[str], int, bool]:
    in_use = [card for card in skills if card.metadata.get("conversation_in_use") or card.metadata.get("stable_id") in required]
    if not in_use:
        return _render_skill_metadata_lines(skills, budget)
    others = [card for card in skills if card not in in_use]
    minimum = sum(_line_cost(budget, _skill_line(card, "")) for card in in_use)
    first, _, first_short = _render_skill_metadata_lines(in_use, _SkillMetadataBudget(max(budget.limit, minimum), budget.token_based))
    used = sum(_line_cost(budget, line) for line in first)
    rest, omitted, rest_short = _render_skill_metadata_lines(others, _SkillMetadataBudget(max(0, budget.limit - used), budget.token_based))
    return [*first, *rest], omitted, first_short or rest_short


# LLM: 纯Skill与混合方法的标题分别保持原合同，不读取正文；调用方须先与授权卡相交。
# 函数用途: 选择准确读取指引供渲染和预算共用。
def _selected_metadata_header(cards):
    return _SELECTED_METHOD_HEADER if any(card.kind in {'script', 'workflow'} for card in cards) else _SELECTED_SKILL_HEADER


# LLM: ID仅匹配原stable_id；选中原生方法使用准确标题；required仍须授权，预算不足只省略可选项。
# 函数用途: 在当前名卡中渲染宿主选择和必要引用，准确报告省略数，完整检索目录保持原样。
def _render_selected_skill_metadata(skills, budget, selected_skill_ids, required_skill_ids) -> str:
    selected = set(selected_skill_ids)
    required = set(required_skill_ids)
    mandatory = [card for card in skills if card.metadata.get("stable_id") in required]
    optional = [card for card in skills if card.metadata.get("stable_id") in selected - required]
    header = _selected_metadata_header([*mandatory, *optional])
    notice = f"- 另有 {len(skills)} 个授权 Skill 未展示；仍可用 skill_search(action=search) 按需求检索。"
    original_budget = budget
    budget, bounded = _metadata_line_budget([*mandatory, *optional], budget, header, [notice], required_skill_ids)
    minimum = sum(_line_cost(budget, _skill_line(card, "")) for card in mandatory)
    required_lines, _, _ = _render_skill_metadata_lines(
        mandatory, _SkillMetadataBudget(max(budget.limit, minimum), budget.token_based),
    )
    remaining = max(0, budget.limit - sum(_line_cost(budget, line) for line in required_lines))
    selected_lines, _, _ = _render_skill_metadata_lines(optional, _SkillMetadataBudget(remaining, budget.token_based))
    shown = [*required_lines, *selected_lines]
    if not shown:
        return ""
    omitted = len(skills) - len(shown)
    notice = ""
    if omitted:
        notice = f"- 另有 {omitted} 个授权 Skill 未展示；仍可用 skill_search(action=search) 按需求检索。"
    return _metadata_text([*mandatory, *optional], original_budget, header, shown, [], notice, bounded, required_skill_ids)


def _skill_metadata_budget(context_window_tokens: int | None) -> _SkillMetadataBudget:
    try:
        window = int(context_window_tokens or 0)
    except (TypeError, ValueError):
        window = 0
    if window > 0:
        return _SkillMetadataBudget(
            max(1, window * _SKILL_METADATA_CONTEXT_WINDOW_PERCENT // 100),
            True,
        )
    return _SkillMetadataBudget(_DEFAULT_SKILL_METADATA_MAX_CHARS, False)


# LLM: 分区只由库存与固定预算决定；预留包在用指导的外壳，不让prompt或实际包费用改变Skill分区。
# 函数用途: 为公开Skill回退和包目录划定独立预算，空包集合不占Skill额度。
def _public_metadata_partition(skills, packages, budget, required):
    if not packages:
        return _SkillMetadataBudget(0, budget.token_based), budget
    package_limit = max(1, budget.limit // 2) if skills else budget.limit
    if skills:
        skill_floor = _metadata_floor(skills, budget, [*_SKILL_METADATA_HEADER, _SKILL_USAGE_INSTRUCTIONS], required)
        package_floor = _metadata_floor(packages, budget,
            [*_PACKAGE_METADATA_HEADER, _CAPABILITY_PACKAGE_USAGE_INSTRUCTIONS, _IN_USE_PACKAGE_GUIDANCE], ())
        separator = budget.cost("\n\n")
        if skill_floor + package_floor + separator <= budget.limit:
            package_limit = min(max(package_limit, package_floor), budget.limit - skill_floor - separator)
    return (_SkillMetadataBudget(package_limit, budget.token_based),
            _SkillMetadataBudget(max(0, budget.limit - package_limit - budget.cost("\n\n")), budget.token_based))


# LLM: 包用package_id，Skill用skill_id；脚本/流程保留其真实ref和next_read，不能伪作Skill或增加授权。
# 函数用途: 在同一预算行内展示准确方法入口，不读取或执行资产。
def _skill_line(card: CapabilityCard, description: str) -> str:
    stable_id = str(card.metadata.get("stable_id") or "").strip()
    locator = (f"package_id: {card.metadata['package_id']}" if card.kind == "capability_package"
               else f"skill_id: {stable_id}")
    name = card.name + ("（本会话在用）" if card.metadata.get("conversation_in_use") else "")
    if card.kind in {"script", "workflow"}:
        locator = json.dumps({'ref':stable_id, 'next_read':card.metadata.get('next_read', {})}, ensure_ascii=False)
        name = f"[{card.kind}] {name}"
    if description:
        return f"- {name}: {description} ({locator})"
    return f"- {name}: ({locator})"


# LLM: next_read 只从原包引用生成且始终完整；摘要可裁剪，读取代次不能裁剪，私有成员不进入此投影。
# 函数用途: 生成可直接显式调用 skill_search 的包摘要卡，不用 skill_id 冒充包选择器。
def _package_recommendation_line(card: CapabilityCard, description: str) -> str:
    return "- " + json.dumps({"package_id": card.metadata["package_id"], "description": description,
                              "next_read": package_read_parameters(card.metadata)}, ensure_ascii=False)


# LLM: 包摘要复用原必显与裁剪算法；只有授权在用包才补续接软指导，不据任务文字自动加载或赋权。
# 函数用途: 在共享预算内生成独立包名卡并说明采用、完整读取和原资源复用；私有成员仍不进入全局索引。
def _render_package_metadata(packages, budget, selected, required) -> tuple[str, int]:
    if not packages:
        return "", 0
    required_ids = set(required)
    mandatory = [card for card in packages if card.metadata["stable_id"] in required_ids]
    optional = [card for card in packages if card not in mandatory
                and (selected is None or card.metadata["stable_id"] in selected)]
    original_budget = budget
    tail = [_CAPABILITY_PACKAGE_USAGE_INSTRUCTIONS]
    if any(card.metadata.get("conversation_in_use") for card in packages):
        tail.append(_IN_USE_PACKAGE_GUIDANCE)
    notice = f"- 另有 {len(packages)} 个能力包未展示；可用 skill_search(action=search) 检索包摘要。"
    budget, bounded = _metadata_line_budget([*mandatory, *optional], budget, [*_PACKAGE_METADATA_HEADER, *tail], [notice], required)
    minimum = sum(_line_cost(budget, _skill_line(card, "")) for card in mandatory)
    first, _, _ = _render_skill_metadata_lines(mandatory, _SkillMetadataBudget(max(budget.limit, minimum), budget.token_based))
    used = sum(_line_cost(budget, line) for line in first)
    remaining, _, _ = _render_skill_metadata_lines(optional, _SkillMetadataBudget(max(0, budget.limit - used), budget.token_based))
    shown = [*first, *remaining]
    omitted = len(packages) - len(shown)
    notice = ""
    if omitted:
        notice = f"- 另有 {omitted} 个能力包未展示；可用 skill_search(action=search) 检索包摘要。"
    text = _metadata_text([*mandatory, *optional], original_budget, _PACKAGE_METADATA_HEADER, shown, tail, notice, bounded, required)
    return text, original_budget.cost(text)


# LLM: 仅渲染主任务已规范的两种包 pin 诊断；不读取错误原文、宿主路径或正文，最多八条并限制总字符。
# 函数用途: 告知模型哪些原任务能力不能继续读取，保留正常工具和任务收口，不暗示自动换版。
def _render_unavailable_package_references(snapshot: SkillSnapshot | None) -> str:
    if snapshot is None:
        return ""
    errors = sorted({(error.path, error.code) for error in snapshot.errors
                     if error.source == "capability_package" and error.code in PACKAGE_PIN_ERROR_MESSAGES
                     and error.path.startswith("capability:")})
    if not errors:
        return ""
    lines = ["# 当前任务不可用的能力包", "原任务版本引用保留；下列包的正文和资源不可读取，也不能自动换用同名新版本。其它可用能力及正常回复不受影响。"]
    shown = 0
    for reference, code in errors[:8]:
        line = "- " + json.dumps({"reference": reference, "code": code,
                                 "message": PACKAGE_PIN_ERROR_MESSAGES[code]}, ensure_ascii=False)
        if sum(len(item) + 1 for item in lines) + len(line) > 1800:
            break
        lines.append(line)
        shown += 1
    if shown < len(errors):
        lines.append(f"- 另有 {len(errors) - shown} 个原任务包引用不可用；这些包同样不能读取。")
    return "\n".join(lines)


def _bounded_skill_description(card: CapabilityCard) -> str:
    description = str(card.description or "")
    if len(description) <= _MAX_SKILL_DESCRIPTION_CHARS:
        return description
    return description[: _MAX_SKILL_DESCRIPTION_CHARS - 3] + "..."


def _line_cost(budget: _SkillMetadataBudget, line: str) -> int:
    return budget.cost(line + "\n")


# LLM: 必要身份保持原次序；没有必要项时取最短可选身份，不能因头部开销省略最后一张可放下的卡。
# 函数用途: 得到公开/选中/包目录共用的完整最小行集合，不截断任何读取选择器。
def _minimum_metadata_lines(cards, budget, required=()) -> list[str]:
    mandatory = [card for card in cards if card.metadata.get("conversation_in_use") or card.metadata.get("stable_id") in required]
    if mandatory:
        return [_skill_line(card, "") for card in mandatory]
    lines = [_skill_line(card, "") for card in cards]
    return [min(lines, key=budget.cost)] if lines else []


# LLM: 门槛测量完整字符串而非分项向上取整，避免把恰好够外壳加引用的真实预算误判成合成兜底。
# 函数用途: 计算完整目录底线，供混合目录分配与小预算兼容判定共用。
def _metadata_floor(cards, budget, fixed, required=()) -> int:
    return budget.cost("\n".join([*fixed, *_minimum_metadata_lines(cards, budget, required)]))


# LLM: 最小目录仍按授权交集，纯Skill保留旧标题；方法标题及完整引用计入同一信封，不扩大选择。
# 函数用途: 为混合目录提供真实全局底线，兜住恰好可容纳时的分区舍入误差。
def _minimum_metadata_index(skills, packages, budget, selected, required, unavailable) -> str:
    skill_cards = [card for card in skills if selected is None or card.metadata.get("stable_id") in (*selected, *required)]
    package_cards = [card for card in packages if selected is None or card.metadata.get("stable_id") in (*selected, *required)]
    sections = [unavailable] if unavailable else []
    if packages:
        tail = [_CAPABILITY_PACKAGE_USAGE_INSTRUCTIONS]
        if any(card.metadata.get("conversation_in_use") for card in packages):
            tail.append(_IN_USE_PACKAGE_GUIDANCE)
        pkg_lines = _minimum_metadata_lines(package_cards, budget, required)
        pkg_omitted = max(0, len(packages) - len(pkg_lines))
        pkg_notice = [f"- 另有 {pkg_omitted} 个能力包未展示；可用 skill_search(action=search) 检索包摘要。"] if pkg_omitted else []
        sections.append("\n".join([*_PACKAGE_METADATA_HEADER, *pkg_lines, *pkg_notice, *tail]))
    if skill_cards:
        header = _SKILL_METADATA_HEADER if selected is None else _selected_metadata_header(skill_cards)
        tail = [_SKILL_USAGE_INSTRUCTIONS] if selected is None else []
        sk_lines = _minimum_metadata_lines(skill_cards, budget, required)
        sk_omitted = max(0, len(skills) - len(sk_lines))
        if sk_omitted:
            sk_notice = [
                f"- 2% Skill metadata 预算不足，另有 {sk_omitted} 个 Skill 未显示；仍可用 skill_search(action=search) 按需求检索。"
                if selected is None
                else f"- 另有 {sk_omitted} 个授权 Skill 未展示；仍可用 skill_search(action=search) 按需求检索。"
            ]
        else:
            sk_notice = []
        sections.append("\n".join([*header, *sk_lines, *sk_notice, *tail]))
    return "\n\n".join(sections)


# LLM: 两种选择标题共用同一省略语义，最小/局部回退一致，不拆身份。
# 函数用途: 按目录头部类型生成对应的省略提示与检索恢复入口。
def _omitted_notice(header, omitted: int, fallback: str = "") -> str:
    if omitted <= 0:
        return ""
    if header == _SKILL_METADATA_HEADER:
        return f"- 2% Skill metadata 预算不足，另有 {omitted} 个 Skill 未显示；仍可用 skill_search(action=search) 按需求检索。"
    if header in (_SELECTED_SKILL_HEADER, _SELECTED_METHOD_HEADER):
        return f"- 另有 {omitted} 个授权 Skill 未展示；仍可用 skill_search(action=search) 按需求检索。"
    if header == _PACKAGE_METADATA_HEADER:
        return f"- 另有 {omitted} 个能力包未展示；可用 skill_search(action=search) 检索包摘要。"
    return fallback


# LLM: 最终按完整装配测量；紧贴底线时只退到完整必要引用，不拆字符串身份，不让分项token舍入越界。
# 函数用途: 装配目录与可选提示并复核同一预算，极小合成预算保留旧提示和必要身份兜底。
def _metadata_text(cards, budget, header, shown, tail, notice, bounded, required=()) -> str:
    lines = [*header, *shown]
    omitted = max(0, len(cards) - len(shown))
    if notice and (not bounded or omitted > 0 or budget.cost("\n".join([*lines, notice, *tail])) <= budget.limit):
        lines.append(notice)
    text = "\n".join([*lines, *tail])
    if bounded and budget.cost(text) > budget.limit:
        min_lines = _minimum_metadata_lines(cards, budget, required)
        fallback_notice = _omitted_notice(header, max(0, len(cards) - len(min_lines)), notice)
        fallback_lines = [*header, *min_lines, *([fallback_notice] if fallback_notice else [])]
        text = "\n".join([*fallback_lines, *tail])
    return text


# LLM: 外壳可容纳时只把扣除头部、规则及最长提示后的余量交给行渲染；极小合成预算保留旧兜底。
#   紧贴底线时优先完整身份，无法容纳的可选提示由装配方省略，不截断身份或使用规则。
# 函数用途: 返回真实行预算和是否启用完整外壳约束，不更改宿主选择或读取权限。
def _metadata_line_budget(cards, budget, fixed, notices, required=()) -> tuple[_SkillMetadataBudget, bool]:
    floor = _metadata_floor(cards, budget, fixed, required)
    if budget.limit < floor:
        return budget, False
    overhead = sum(_line_cost(budget, line) for line in fixed)
    minimum = sum(_line_cost(budget, line) for line in _minimum_metadata_lines(cards, budget, required))
    notice_cost = max((_line_cost(budget, line) for line in notices), default=0)
    return _SkillMetadataBudget(max(minimum, budget.limit - overhead - notice_cost), budget.token_based), True


# LLM: 预算算法只裁剪说明；默认公开名卡格式保持，包候选复用完整 locator/next_read 渲染，放不下时省略整卡。
# 函数用途: 在原字符或 token 预算内分配描述空间，不产生半个身份或截断的读取参数。
def _render_skill_metadata_lines(
    skills: list[CapabilityCard],
    budget: _SkillMetadataBudget,
    *, line_renderer: Callable[[CapabilityCard, str], str] = _skill_line,
) -> tuple[list[str], int, bool]:
    descriptions = [_bounded_skill_description(card) for card in skills]
    full_lines = [line_renderer(card, description) for card, description in zip(skills, descriptions)]
    if sum(_line_cost(budget, line) for line in full_lines) <= budget.limit:
        return full_lines, 0, False

    minimum_lines = [line_renderer(card, "") for card in skills]
    minimum_cost = sum(_line_cost(budget, line) for line in minimum_lines)
    if minimum_cost > budget.limit:
        included: list[str] = []
        used = 0
        for line in minimum_lines:
            cost = _line_cost(budget, line)
            if used + cost <= budget.limit:
                included.append(line)
                used += cost
        return included, len(skills) - len(included), True

    allocations = [0 for _ in skills]
    current_costs = [_line_cost(budget, line) for line in minimum_lines]
    remaining = budget.limit - sum(current_costs)
    while True:
        changed = False
        for index, (card, description) in enumerate(zip(skills, descriptions)):
            if allocations[index] >= len(description):
                continue
            next_chars = allocations[index] + 1
            next_line = line_renderer(card, description[:next_chars])
            next_cost = _line_cost(budget, next_line)
            delta = max(0, next_cost - current_costs[index])
            if delta <= remaining:
                allocations[index] = next_chars
                current_costs[index] = next_cost
                remaining -= delta
                changed = True
        if not changed:
            break
    lines = [
        line_renderer(card, description[:chars])
        for card, description, chars in zip(skills, descriptions, allocations)
    ]
    shortened = any(
        chars < len(description) for chars, description in zip(allocations, descriptions)
    )
    return lines, 0, shortened


# 英文停用词:score_card 是子串匹配,短停用词会命中长单词内部("is"∈"d_is_covery"、
# "in"∈ 所有"-ing"词),污染英文/拉丁系检索(跨语言支持)。只滤纯拉丁停用词——中文走
# n-gram、token 都是 CJK,不在表内,中文检索完全不受影响。
_EN_STOPWORDS = frozenset(
    {
        "the",
        "is",
        "are",
        "was",
        "were",
        "a",
        "an",
        "of",
        "to",
        "in",
        "on",
        "at",
        "and",
        "or",
        "this",
        "that",
        "these",
        "those",
        "it",
        "its",
        "for",
        "with",
        "my",
        "our",
        "your",
        "their",
        "me",
        "you",
        "i",
        "we",
        "he",
        "she",
        "they",
        "help",
        "please",
        "be",
        "do",
        "does",
        "did",
        "how",
        "what",
        "can",
        "could",
        "will",
        "would",
        "should",
        "let",
        "lets",
        "im",
        "ive",
        "some",
        "as",
        "by",
        "from",
        "want",
        "need",
        "get",
    }
)


# 中文请求/寒暄二元词没有任务信息；名称精确命中在score_card单独保留，避免吞掉同名方法。
_ZH_REQUEST_STOPWORDS = frozenset({"你好", "只回", "回复", "收到", "请问", "帮我", "一下", "可以", "什么", "怎么"})


# LLM: 小型中英文别名仅扩充软检索文本，不将别名当权限、资产身份或精确名称。
# 函数用途: 将常见同义查询统一到相同的召回词。
def _synonym_text(text):
    result = text.lower()
    for terms in (('源代码','源码'), ('警报','告警'), ('归纳','汇总','统计')):
        if any(term in result for term in terms):
            result += ' ' + ' '.join(terms)
    return result


# LLM: 仅移除无领域信息的中文二元词并扩充同义词；其它Unicode脚本和中文2-4gram仍走原粗检索路径。
# 函数用途: 为能力软检索提供降噪token，不影响精确名称或正文读取选择器。
def tokenize(text: str) -> list[str]:
    """把查询切成适合粗检索的 token。"""

    lowered = _synonym_text(text)
    # [^\W\u4e00-\u9fff]+ = \u4efb\u610f\u811a\u672c\u8bcd\u5b57\u7b26(\u9664 CJK)\u2192 \u97e9/\u4fc4/\u963f/\u5370\u5730/\u91cd\u97f3\u62c9\u4e01\u4e0d\u518d\u96f6 token(\u5ba1\u8ba1 #7);CJK \u4ecd\u5355\u5217\u8d70 n-gram
    tokens = re.findall(r"[^\W\u4e00-\u9fff]+|[\u4e00-\u9fff]+", lowered)
    expanded: list[str] = []
    for token in tokens:
        if token in _EN_STOPWORDS:
            continue  # \u6ee4\u82f1\u6587\u505c\u7528\u8bcd,\u907f\u514d\u5b50\u4e32\u6c61\u67d3(CJK token \u4e0d\u5728\u8868\u5185,\u4e2d\u6587\u4e0d\u53d7\u5f71\u54cd)
        expanded.append(token)
        if re.fullmatch(r"[\u4e00-\u9fff]+", token):
            expanded.extend(_chinese_ngrams(token))
    return dedupe_strings([token for token in expanded if token not in _ZH_REQUEST_STOPWORDS])


def _chinese_ngrams(token: str) -> list[str]:
    """提取中文字符的 n-gram（2-4 gram）。"""

    ngrams: list[str] = []
    for size in (2, 3, 4):
        for idx in range(0, max(len(token) - size + 1, 0)):
            ngrams.append(token[idx : idx + size])
    return ngrams


# LLM: 有宿主绑定时只沿当前Owner的描述符列口；无宿主的静态卡仅作值投影，不猜磁盘根。
# 函数用途: 为公开目录准备完整库存，保留隐藏组合资料用于徽标重定向。
def _public_method_descriptors(router, skills):
    from ..assets import skill_asset_id

    snapshot = router._snapshot()
    agent = getattr(router._skill_snapshot_provider, '__self__', None)
    home = getattr(agent, 'home_paths', None)
    if snapshot is not None and home is not None and getattr(home, 'owner_id', None) == snapshot.owner_id:
        from .decision_candidates import method_descriptors_for_agent

        visible_ids = {card.metadata.get("stable_id") for card in skills}
        return [row for row in method_descriptors_for_agent(agent, skill_snapshot=snapshot)
                if row.get("kind") != "skill" or row["metadata"].get("stable_id") in visible_ids]
    else:
        descriptors = []
        for card in router.cards(kinds={'script', 'workflow', 'monitor'}):
            metadata = dict(card.metadata)
            descriptors.append({'kind': card.kind, 'id': metadata.get('asset_id') or card.id.rsplit(':', 1)[-1],
                'name': card.name, 'summary': card.description, 'source_scope': card.source,
                'enabled': metadata.get('enabled', True), 'refs': metadata.get('refs', {}), 'metadata': metadata,
                'tags': metadata.get('tags', [])})
    for card in skills:
        metadata = dict(card.metadata)
        descriptors.append({'kind': 'skill', 'id': metadata.get('asset_id') or skill_asset_id(card.name),
            'name': card.name, 'summary': card.description, 'source_scope': card.source, 'metadata': metadata,
            'refs': metadata.get('refs', {}), 'tags': metadata.get('tags', [])})
    return descriptors
