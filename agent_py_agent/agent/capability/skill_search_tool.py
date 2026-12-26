# LLM: skill_search 模型工具(skill 树第一期,千级 search-first 冷路):prompt
#   常驻只有类目索引,具体技能由模型按需检索——千级 skill 的索引成本从 prompt
#   层(几十 K token)移到工具调用(单次 ~5ms,score_card 含中文 n-gram)。契约:
#   ①公开检索不改授权/选择，仅附带匿名内容之外的使用计数；②search 返回卡片和稳定 id，get 经同一 turn snapshot 读取正文;
#   ③category 过滤可选;④包内成员只在显式 package_id 下检索/读取，不进入全局 Skill。
#   包正文读取由原 task pin 保存精确引用；大结果沿原归档保留可见来源和预览，不执行脚本。
#   next_read/next_search 只投影同代显式调用参数；包命名空间仅指已声明成员，不从正文推断业务路径归属。
#   search 显式携带 resource_path 时在快照读取前报参数错，不静默丢条件或改成 get。
#   错选择器仍失败，只在当前可见包精确命中时建议重试，不自动读取或晋升。
#   get 的未声明成员沿原参数错误与同代入口建议纠正，不误报快照失效；取消、中断和真实读取失败保持原边界。
#   包已在当前快照解析、仅显式 expected_* 不符时也是参数错误：只列字段名，不给同名新代建议，须重新检索。
#   主任务旧 pin 已停用/换代时按快照里的结构化 pin 诊断回 CAPABILITY_PACKAGE_TASK_PIN_UNAVAILABLE（告诉用户），
#   不再套用子代理口径的“由父代理重新授权”；没有 pin 诊断的缺包仍走原快照错误。
#   正文读取及 pin 共用 package_read；本工具仍沿原 ToolExecutor 准入，宿主加载不伪造工具回执。
#   能力包结果带 made_by_me（她自己学来做的包，learnpack_domain 同一判断；同领域只能并进这种包），只对本机管理员算，读不到安装表
#   就都当 false，不影响检索。
#   主会话成功 get 在返回前经 method_carry 原子记账，附带故障不能改变回执；失败/search 不记。
#   修改时同步检查 skill_tree、包发现、会话沿用和原生归档后精确复制测试。
# 模块用途: 模型的"技能书架检索台":说一句需求,给出最相关的几个技能和它们的
#   稳定引用和按需正文,书架上千本也不用把目录全背进对话里。
"""在当前授权快照中检索方法摘要、展示可见父子绑定并按原入口读取正文。"""
from __future__ import annotations

import hashlib
import json
from dataclasses import replace
from typing import TYPE_CHECKING

from ..assets import valid_skill_reference
from ..common.cancellation import raise_if_cancelled
from ..settings.defaults import default_agent_config
from ..tooling.models import (
    BaseTool,
    ConcurrencyPolicy,
    EffectResolverPolicy,
    ResourceScopePolicy,
    ToolHandlerOutcome,
    ToolModelHints,
    ToolModelSpec,
    ToolParameterCondition,
    ToolRuntimePolicy,
)
from .decision_candidates import asset_cards_for_agent, method_descriptors_for_agent
from .learnpack_domain import self_made_package_ids
from .method_carry import record_method_read
from .package_read import (
    continuation_mismatches,
    package_continuation,
    read_package_page,
)
from .package_resources import package_resource_reference
from .package_snapshot import package_read_parameters
from .router import CapabilityRouter, tokenize
from .skill_snapshot import PACKAGE_PIN_ERROR_MESSAGES, SkillSnapshotError

if TYPE_CHECKING:
    from ..core import SimpleAgent


# LLM: 保持冻结模型schema；全局cursor仅兼容运行期续页，不新增模型字段；resource_path仍只接受显式get。
# 函数用途: 声明统一方法检索入口和参数边界，不据正文路径、query 或错选择器扩权。
def build_skill_search_model_spec() -> ToolModelSpec:
    return ToolModelSpec(
        name="skill_search",
        description=(
            "按全名查当前可用技能用 get(skill_id=全名)。只问有无时只回有或没有，不列其他项。"
            "按用途用 search 搜授权技能、script 和 capability_package，未命中看 categories。"
            "按 next_read 读取，原生技能核对 kind=skill，交付时核对本人范围的技能 ID。沿用 next_search 或 continuation 续页。"
            "复制资源把完整 source_ref 交给 write_file，不猜路径。"
        ),
        input_schema={
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["search", "get"], "description": '默认 search，有 skill_id 默认 get。读能力包须显式传 action="get"。'},
                "query": {"type": "string", "description": "全局搜索必填需求，包内可省略"},
                "skill_id": {"type": "string", "description": "get 用技能全名或原 ID，与 package_id 互斥"},
                "category": {"type": "string", "description": "技能类目"},
                "limit": {"type": "integer", "minimum": 1, "maximum": 20, "description": "默认 5 条"},
                "package_id": {"type": "string", "description": "包内搜索或显式 get 用包 ID"},
                "resource_path": {"type": "string", "description": "仅包内 get 用声明的相对路径，省略读入口"},
                "offset": {"type": "integer", "minimum": 0, "description": "包内结果或正文字符偏移"},
                "max_chars": {"type": "integer", "minimum": 1, "description": "包正文每页字符数"},
                "expected_package_sha256": {"type": "string", "description": "沿用包摘要"},
                "expected_activation_id": {"type": "string", "description": "沿用激活代次"},
            },
            "additionalProperties": False,
        },
        hints=ToolModelHints(
            category="capability",
            use_cases=(
                "任务需要特定领域的方法论时先检索",
                "不确定系统有没有现成做法时，用一句话描述需求来检索",
            ),
            avoid_when=("普通问答且没有匹配的 Skill 或能力包时不必检索",),
            keywords=("技能", "skill", "方法", "工具链", "怎么做", "检索技能"),
            examples=(
                '{"tool":"skill_search","action":"search","query":"把一份英文资料翻译成中文文档"}',
                '{"tool":"skill_search","action":"get","skill_id":"builtin:pdf-translate-toolchain"}',
                '{"tool":"skill_search","action":"get","package_id":"example-package"}',
                '{"tool":"skill_search","action":"search","package_id":"example-package","query":"review"}',
                '{"tool":"skill_search","action":"get","package_id":"example-package","resource_path":"methods/review.md"}',
            ),
        ),
    )


# LLM: 同一快照承接公开 Skill 与显式包范围；未声明成员仅给同代建议，成功读取后才固定原引用，真实失效不降为参数错。
# 类用途: 为模型提供方法检索、路径纠错和分页正文读取，引用写入不代表执行或扩权。
class SkillSearchTool(BaseTool):
    model_spec = build_skill_search_model_spec()
    runtime_policy = ToolRuntimePolicy(
        effect_resolver=EffectResolverPolicy("read_only"),
        concurrency_policy=ConcurrencyPolicy("parallel_safe"),
        resource_scopes=ResourceScopePolicy(parameter_names=("skill_id", "query", "package_id", "resource_path"),
            parameter_kinds={"skill_id": "logical", "query": "logical", "package_id": "logical", "resource_path": "logical"}),
        promotes_task_when=(ToolParameterCondition("action", "equals", "get"),
                            ToolParameterCondition("package_id", "nonempty_string")),
    )

    # 类用途: 把 CapabilityRouter 的 skill 检索暴露成模型可调用的只读工具。
    def __init__(self, agent: SimpleAgent):
        self.agent = agent

    # LLM: search 的 resource_path 冲突在读取快照前拒绝，不能丢条件、转换动作或返回未授权成员建议；默认动作保持原合同。
    # 函数用途: 先检查动作与路径参数，再选择公开检索、原 Skill 读取或包内读取，避免成功却查了另一件事。
    def execute_scoped(self, params, context):
        from .method_usage import method_usage_scope
        with method_usage_scope(getattr(self.agent, '_current_run_params', None)):
            return self.execute(params)

    def execute(self, params: dict[str, object]) -> ToolHandlerOutcome:
        action = str(params.get("action") or ("get" if params.get("skill_id") else "search")).strip()
        if action == "search" and "resource_path" in params:
            return _invalid("resource_path 仅允许在 action=get 时使用",
                            hint="检索包资源请用 action=search、package_id 和 query；读取资源请显式使用 action=get 和 package_id。")
        if params.get("package_id"):
            return self._package_action(params, action)
        if params.get("resource_path"):
            return _invalid("resource_path 必须同时指定 package_id", hint="从命中的包复制 next_read，保留 package_id 和资源路径。")
        if action == "get":
            return self._get(params)
        if action != "search":
            return _invalid("action 只接受 search 或 get", hint='先调 skill_search(action="search", query=任务需求)。')
        return self._search(params)

    # LLM: 检索全集仍含可见子项，父关系只从同 owner 的可见纯树取得；不读取代码、不 pin 或授执行权。
    # 函数用途: 返回公开方法卡、绑定父与可原样重用的读取参数，保持既有分页入口。
    def _search(self, params: dict[str, object]) -> ToolHandlerOutcome:
        query = str(params.get("query") or "").strip()
        if not query:
            return _invalid("query 不能为空", hint='用一句话描述实际需求。示例 skill_search({"action":"search","query":"整理会议纪要"})。')
        router = _router_for(self.agent)
        if router is None:
            return _unavailable()
        category = str(params.get("category") or "").strip()
        limit = _safe_limit(params.get("limit"))
        try:
            snapshot = _snapshot_for(self.agent)
            descriptors = method_descriptors_for_agent(self.agent, skill_snapshot=snapshot)
            tree = _binding_tree(descriptors)
            hits = [
                hit
                for hit in router.search(query, limit=0, kinds={"skill", "capability_package", "script", "workflow"},
                                         extra_cards=tuple(asset_cards_for_agent(self.agent, descriptors=descriptors)))
                if not category or str(hit.card.metadata.get("category") or "") == category
            ]
            hits, page = _search_page(hits, params, query, category, limit)
        except SkillSnapshotError as exc:
            return _snapshot_unavailable(exc)
        except _SearchCursorError as exc:
            return _invalid(str(exc), hint='去掉 cursor 和 offset，用原 query 和 category 从第一页重新 search。')
        except ValueError as exc:
            return _invalid(str(exc), hint='按报错修正字段后，再用原 query 调 skill_search(action="search")。')
        if not hits:
            payload = {
                "matches": [],
                "hint": "没有命中的技能;可以换关键词,或按下方类目浏览。",
                "categories": router.render_category_index(),
                **page,
            }
            return ToolHandlerOutcome("skill_search", True, json.dumps(payload, ensure_ascii=False, indent=2))
        mine = _self_made_ids(self.agent) if any(hit.card.kind == "capability_package" for hit in hits) else set()
        matches = [
            ({"kind": "capability_package", "package_id": hit.card.metadata["package_id"],
              "name": hit.card.name, "description": hit.card.description,
              "stable_id": hit.card.metadata["stable_id"], "score": round(hit.score, 1),
              "made_by_me": hit.card.metadata["package_id"] in mine,
              "next_read": package_read_parameters(hit.card.metadata)}
             if hit.card.kind == "capability_package" else _saved_asset_match(hit, tree=tree)
             if hit.card.kind in {"script", "workflow"} else {
                "kind": "skill",
                "name": hit.card.name,
                "skill_id": str(hit.card.metadata.get("stable_id") or ""),
                "source": str(hit.card.metadata.get("scope") or ""),
                "category": str(hit.card.metadata.get("category") or "general"),
                "description": hit.card.description,
                "when_to_use": hit.card.when_to_use[:1],
                "score": round(hit.score, 1),
                "next_read": {"action": "get", "skill_id": str(hit.card.metadata.get("stable_id") or "")},
            })
            for hit in hits
        ]
        payload = {
            "matches": matches,
            **page,
            "hint": "原样使用对应 next_read。脚本用 scripts。技能和能力包用 skill_search，分别传 skill_id 和 package_id。",
        }
        outcome = ToolHandlerOutcome("skill_search", True, json.dumps(payload, ensure_ascii=False, indent=2))
        _record_search_matches(self.agent, matches, snapshot=snapshot)
        return outcome

    # LLM: 解析不到包时先看主任务 pin 诊断（停用/换代则回执让模型告诉用户）；解析到后先比对显式代次，不符只回参数纠错；
    #   再用同一 resolve 判未声明成员并仅给参数纠错；取消/中断传播，真实读取仍共用 reader 和原 pin；每个成功 get 页按实际正文字符记账。
    # 函数用途: 检索或读取包资源，成功 get 才记沿用；路径或版本字段填错不自动换路径、读正文或改任务引用。
    def _package_action(self, params: dict[str, object], action: str) -> ToolHandlerOutcome:
        if action not in {"search", "get"} or params.get("skill_id"):
            return _invalid("包范围只接受 search/get，不能同时传 skill_id", hint="复制包的 next_read 或 next_search，只保留 package_id。")
        try:
            snapshot = _snapshot_for(self.agent)
            if snapshot is None:
                return _unavailable()
            package_id = str(params["package_id"]).strip()
            package = snapshot.resolve_package(package_id)
            if package is None:
                return _missing_package(snapshot, package_id)
            mismatched = continuation_mismatches(package, params)
            if mismatched:
                return _continuation_mismatch(mismatched)
            offset = _nonnegative_int(params, "offset", 0)
            config = getattr(self.agent, "config", None) or default_agent_config()
            if action == "search":
                payload = _package_matches(package, params, offset)
                if payload.get('matches'):
                    from .method_usage import record_candidates
                    record_candidates(self.agent, snapshot,
                        [{'kind': 'capability_package', 'stable_id': package.stable_id}],
                        source='skill_search.package_search')
            else:
                raise_if_cancelled()
                resource_path = str(params.get("resource_path") or "")
                if package.resolve(resource_path) is None:
                    return _invalid(
                        "CAPABILITY_RESOURCE_NOT_AVAILABLE",
                        hint="resource_path 不在当前包的声明清单中；按 next_read 显式读取包入口，再检索并读取所需成员。",
                        next_read=package_read_parameters(package.to_ref()),
                    )
                payload = read_package_page(
                    self.agent, snapshot, package_id, resource_path=resource_path,
                    offset=offset, max_chars=_nonnegative_int(params, "max_chars", max(1, int(config.tool_read_max_chars))),
                )
            payload = {**_package_navigation(package), **payload}
            outcome = _package_read_outcome(payload, max(0, int(config.tool_output_preview_chars)))
            if action == "get":
                record_method_read(self.agent, package, resource_path)
                from .method_usage import record_read
                record_read(self.agent, package, chars=len(payload.get("body") or ""))
                if outcome.ok and package.mcp_runtime == "on_demand" and package.mcp_tool_names:
                    outcome = replace(outcome, result_envelope={**outcome.result_envelope, "capability_package_tools": {
                        "package_id": package.package_id, "activation_id": package.activation_id,
                        "loaded_tool_names": list(package.mcp_tool_names),
                    }})
            return outcome
        except SkillSnapshotError as exc:
            return _snapshot_unavailable(exc)
        except InterruptedError:
            raise
        except (OSError, ValueError) as exc:
            return _invalid(str(exc), hint='用原 query 重新搜索，并按返回的 next_read 或 next_search 读取当前包。')

    # LLM: 普通 Skill 仍沿原 resolve/read_body；绑定只来自同快照可见父的直接子，不替代正文核验或扩大权限。
    #   原正文失败码和成功沿用记账保持不变；隐藏/停用/缺失父不产生绑定。
    # 函数用途: 读取普通 Skill 并返回按 kind/id 排序的直接 bound_methods。
    def _get(self, params: dict[str, object]) -> ToolHandlerOutcome:
        skill_id = str(params.get("skill_id") or "").strip()
        if not skill_id:
            return _invalid("skill_id 不能为空", hint='可先调 self_map({"section":"skills"}) 核对可见技能，再把准确编号填入 skill_id。')
        try:
            snapshot = _snapshot_for(self.agent)
        except SkillSnapshotError as exc:
            return _snapshot_unavailable(exc)
        if snapshot is None:
            return _unavailable()
        entry = snapshot.resolve(skill_id)
        if entry is None:
            package = next((item for item in snapshot.packages if skill_id in {item.package_id, item.stable_id}), None)
            if package is not None:
                return _invalid(
                    "能力包不能通过 skill_id 读取", hint="使用 next_read 重新调用；本次没有读取包正文。",
                    selector_mismatch={"received": "skill_id", "expected": "package_id", "kind": "capability_package"},
                    next_read=package_read_parameters(package.to_ref()),
                )
            try:
                valid_skill_reference(skill_id)
            except ValueError:
                return _invalid("技能名或来源格式无效", hint="请用技能全名或 search 返回的 skill_id，能力包用 package_id。")
            # 未授权和未安装不可区分。只列同一快照中的可见名称，不回显猜测的私有标识或登记读取。
            available = [row.name for row in snapshot.enabled_entries()[:3]]
            payload = {
                "found": False,
                "message": "当前可用技能中没有这个名称。请停止查询，只问有无时只回没有。",
                "available": available,
                "hint": "仅供参考的可用技能，用户只问有无时不列举。" if available else "当前没有可用技能。",
            }
            return ToolHandlerOutcome("skill_search", True, json.dumps(payload, ensure_ascii=False))
        try:
            body = snapshot.read_body(skill_id)
            tree = _binding_tree(method_descriptors_for_agent(self.agent, skill_snapshot=snapshot))
        except SkillSnapshotError as exc:
            payload = {"error": str(exc), "skill_id": skill_id, "details": {"error_code": exc.error_code}}
            return ToolHandlerOutcome(
                "skill_search",
                False,
                json.dumps(payload, ensure_ascii=False),
                error_code="SKILL_SNAPSHOT_UNAVAILABLE",
            )
        payload = {
            "skill_id": entry.stable_id,
            "name": entry.name,
            "source": entry.source,
            "path": entry.path,
            "content_sha256": entry.content_sha256,
            "body": body,
            "bound_methods": _bound_methods(tree, f"skill:{entry.stable_id}"),
        }
        if entry.frozen_path:
            # 自学Skill沿self_map同一生命周期读口只读附登记version/revision；普通Skill字节不变，读不到记null。
            from .skill_learning_versions import frozen_learned_metadata
            try:
                payload["lifecycle"] = frozen_learned_metadata(entry)
            except (OSError, ValueError):
                payload["lifecycle"] = None
        outcome = ToolHandlerOutcome("skill_search", True, json.dumps(payload, ensure_ascii=False, indent=2))
        record_method_read(self.agent, entry)
        from .method_usage import record_read
        record_read(self.agent, entry, chars=len(body))
        return outcome


# LLM: 只记录返回卡片的结构化身份；当前请求/线程提前冻结，批量写入失败仅告警，不影响检索回执。
# 函数用途: 把全部人工搜索命中交给一次owner使用事务，避免逐命中扫描整个目录。
def _record_search_matches(agent, matches, *, snapshot=None):
    from .method_usage import record_candidates
    record_candidates(agent, snapshot or _snapshot_for(agent), matches, source='skill_search.search')


# LLM: 纯树只计算当前描述符；无固定方法时直接空图，不借目录、正文或拓扑环枚举补出资产。
# 函数用途: 为 L1 构建可见绑定图，复用公共纯函数而不重复解析 refs。
def _binding_tree(descriptors: list[dict]) -> dict:
    if not any(row.get("kind") in {"script", "workflow"} for row in descriptors):
        return {"nodes": {}, "children": {}, "parents": {}}
    from .method_tree import build_method_tree

    return build_method_tree(descriptors)


# LLM: Skill 使用冻结 stable_id，脚本/工作流仍使用原安全资产 ID；不从展示名称构造读取权限。
# 函数用途: 将图节点转换为 L1 的准确 kind/id 引用。
def _method_reference(node: dict) -> dict:
    identifier = node.get("metadata", {}).get("stable_id") if node["kind"] == "skill" else node["id"]
    return {"kind": node["kind"], "id": identifier or node["id"]}


# LLM: 只返回直接可见脚本/工作流子项，不把孙项、监控或统计计数混作 bound_methods。
# 函数用途: 生成按 kind/id 稳定排序的 L1 子方法摘要。
def _bound_methods(tree: dict, parent_key: str) -> list[dict]:
    methods = [{**_method_reference(node), "name": node["name"], "summary": node.get("summary", "")}
               for key in tree["children"].get(parent_key, ()) if (node := tree["nodes"].get(key)) is not None
               and node["kind"] in {"script", "workflow"}]
    return sorted(methods, key=lambda row: (row["kind"], row["id"]))


# LLM: 非 Skill 资产只给原工具读取入口；可见父来自同次纯树，监控不作父，未绑定项不伪造 parents。
# 函数用途: 把脚本/工作流命中转换成带准确父引用的只读短卡。
def _saved_asset_match(hit, *, tree=None):
    row = {'kind':hit.card.kind, 'name':hit.card.name, 'stable_id':hit.card.id,
           'description':hit.card.description, 'source':hit.card.source, 'score':round(hit.score, 1),
           'next_read':hit.card.metadata['next_read'], 'version':hit.card.metadata['version']}
    if tree is not None and hit.card.metadata.get("asset_id"):
        key = f"{hit.card.kind}:{hit.card.metadata['asset_id']}"
        parents = [_method_reference(tree["nodes"][parent]) for parent in tree["parents"].get(key, ())]
        if parents:
            row["parents"] = sorted(parents, key=lambda parent: (parent["kind"], parent["id"]))
    return row


class _SearchCursorError(ValueError):
    """翻页位置无法接续原查询。"""


# LLM: 游标绑定候选身份/内容/activation代次与查询；变代明确失败，总数保留total兼容并提供total_count。
# 函数用途: 给冻结的全局结果分页，返回总数、完整性和下一页游标。
def _search_page(hits, params, query, category, limit):
    identities = [(hit.card.id, hit.card.metadata.get('content_sha256', hit.card.metadata.get('version')),
                   str(hit.card.metadata.get('activation_id') or ''), hit.score) for hit in hits]
    digest = hashlib.sha256(json.dumps([query, category, identities], ensure_ascii=False).encode()).hexdigest()[:24]
    offset = _nonnegative_int(params, 'offset', 0)
    if 'cursor' in params:
        parts = str(params['cursor']).split(':')
        if len(parts) != 2 or parts[0] != digest or not parts[1].isdigit():
            raise _SearchCursorError('SKILL_SEARCH_CURSOR_STALE')
        if 'offset' in params and offset != int(parts[1]):
            raise _SearchCursorError('SKILL_SEARCH_CURSOR_CONFLICT')
        offset = int(parts[1])
    selected = hits[offset:offset+limit]
    next_offset = offset+len(selected)
    return selected, {'offset':offset, 'total':len(hits), 'total_count':len(hits), 'has_more':next_offset < len(hits),
                      'next_cursor':f'{digest}:{next_offset}' if next_offset < len(hits) else None}


# LLM: learnpack 只对本机管理员开放，别的 owner 一律空集；读不到安装表或存储也是空集（made_by_me 都为 false），不让检索失败。只读。
# 函数用途: 取当前 owner 装着的包里哪些是她自己做的。
def _self_made_ids(agent) -> set[str]:
    from ..plugin_install_store import PluginInstallStore
    from ..user_space.owner_access import is_complete_local_admin_owner
    from .learnpack_service import learnpack_owner
    from .learnpack_store import LearnpackStore

    home = getattr(agent, "home_paths", None)
    if not is_complete_local_admin_owner(home):
        return set()
    try:
        entries = tuple(PluginInstallStore(learnpack_owner(agent)).snapshot())
        return self_made_package_ids(LearnpackStore(home.owner_home_dir), entries)
    except (OSError, ValueError):
        return set()


# 函数用途: 只取 composition root 装配的唯一路由器；缺失时 fail closed。
def _router_for(agent) -> CapabilityRouter | None:
    router = getattr(agent, "capability_router", None)
    if isinstance(router, CapabilityRouter):
        return router
    return None


def _snapshot_for(agent):
    provider = getattr(agent, "current_skill_snapshot", None)
    if callable(provider):
        return provider()
    return getattr(agent, "_current_skill_snapshot", None)


# LLM: 此说明仅来自已授权包的结构化身份，不解析正文、不枚举成员、不 pin；导航复用原分页参数，source_ref 字段集不变。
# 函数用途: 明确已声明成员属于包命名空间，给出可原样使用的限页搜索；业务文件仍按任务工作区处理。
def _package_navigation(package) -> dict[str, object]:
    return {
        "resource_namespace": {
            "kind": "capability_package", "path_base": "package_root", "declared_members_only": True,
            "filesystem_path": False, "reader_tool": "skill_search", "path_parameter": "resource_path",
        },
        "next_search": {**package_continuation(package, "search", 0), "limit": 5},
        "resource_access_hint": "只有清单中已声明的包内资源使用 package_id + resource_path；它们不是工作区文件。"
            "正文中的业务输入和交付路径不因此变成包成员。先用 next_search 检索声明，再原样使用匹配项 next_read；不要猜安装位置。",
        "resource_copy_hint": "需要原样复制已定位资源时，将该资源完整 source_ref 传给 write_file.source_ref，"
            "另选工作区目标 path；不要手抄或改写脚本。复制不执行资源。",
    }


# LLM: 只投影当前已校验页；正文/匹配预览、包 continuation 与归档窗口分开，导航和完整引用始终保留。
# 函数用途: 复用 live_prompt_output 展示有界内容，完整页仍沿原归档恢复；零预览也不能丢包地址和复制指引。
def _package_read_outcome(payload: dict[str, object], preview_chars: int) -> ToolHandlerOutcome:
    output = json.dumps(payload, ensure_ascii=False, indent=2)
    envelope = {"source_ref": dict(payload["source_ref"])} if "source_ref" in payload else {}
    if len(output) > preview_chars:
        summary = {key: value for key, value in payload.items() if key not in {"body", "matches"}}
        if "body" in payload:
            body = str(payload["body"])
            summary.update(body_preview=body[:preview_chars], body_preview_complete=len(body) <= preview_chars)
        else:
            matches = payload["matches"]
            preview = _package_match_preview(matches, preview_chars)
            summary.update(matches_preview=preview, matches_preview_complete=len(preview) == len(matches))
        summary["body_read_hint"] = (
            "body_preview_complete 或 matches_preview_complete 为 false 时，预览不是当前页全文；"
            "用原归档锚点 read_artifact 取回当前页，并按归档窗口继续读。"
            "has_more/continuation 只表示包的下一正文页或结果页，不代表当前预览完整；两种游标不可混用。"
        )
        envelope["tool_output_policy"] = {
            "live_prompt_output": json.dumps(summary, ensure_ascii=False, separators=(",", ":")),
            "requires_recovery_artifact": True,
        }
    return ToolHandlerOutcome("skill_search", True, output, result_envelope=envelope)


# LLM: 预览只取原页完整卡片前缀，不能截断 source_ref/next_read，也不能改变原页的 offset/continuation。
# 函数用途: 在原字符预算内展示搜索结果，放不下的完整页仍由归档读取，不枚举额外资源。
def _package_match_preview(matches: list[dict[str, object]], limit: int) -> list[dict[str, object]]:
    preview = []
    used = 2
    for item in matches:
        size = len(json.dumps(item, ensure_ascii=False)) + (2 if preview else 0)
        if used + size > limit:
            break
        preview.append(item)
        used += size
    return preview


# LLM: 只匹配声明路径，不扫描正文或创建内部 SkillCard；next_read 保留显式包范围，资源计数不进入全局 Skill。
# 函数用途: 在已选包内分页检索私有资源，同时给出无需猜路径归属的读取参数。
def _package_matches(package, params, offset: int) -> dict[str, object]:
    query = str(params.get("query") or "").strip()
    tokens = tokenize(query)
    members = [member for member in package.members
               if not query or any(token in member.path.lower() for token in tokens)]
    members.sort(key=lambda member: member.path)
    limit = _safe_limit(params.get("limit"))
    selected = members[offset:offset + limit]
    next_offset = offset + len(selected)
    payload = {"package_id": package.package_id,
               "matches": [{"resource_path": item.path, "content_sha256": item.sha256,
                            "executable": item.executable,
                            "source_ref": package_resource_reference(package, item.path),
                            "next_read": package_read_parameters(package.to_ref(), item.path)} for item in selected],
               "offset": offset, "total_matches": len(members), "has_more": next_offset < len(members)}
    if payload["has_more"]:
        payload["continuation"] = {**package_continuation(package, "search", next_offset), "query": query, "limit": limit}
    return payload


# LLM: 偏移和预算是结构化整数，不能用 bool、文本或负值触发隐式强转。
# 函数用途: 检查分页参数并使用明确默认值。
def _nonnegative_int(params, key: str, default: int) -> int:
    value = params.get(key, default)
    if type(value) is not int or value < 0:
        raise ValueError(f"{key} 必须为非负整数")
    return value


# LLM: 结构化建议不把失败改为成功；只有调用方已在受限快照精确命中时才传入选择器信息，不执行建议。
# 函数用途: 返回统一参数错误，可附不会泄漏未知能力的纠错字段。
def _invalid(
    error: str, *, hint: str = "", selector_mismatch: dict[str, str] | None = None,
    next_read: dict[str, object] | None = None,
) -> ToolHandlerOutcome:
    payload: dict[str, object] = {"error": error, "hint": hint}
    if selector_mismatch is not None:
        payload["selector_mismatch"] = selector_mismatch
    if next_read is not None:
        payload["next_read"] = next_read
    return ToolHandlerOutcome(
        "skill_search",
        False,
        json.dumps(payload, ensure_ascii=False),
        error_code="TOOL_INVALID_ARGUMENTS", effect_outcome="not_started", next_action=hint,
    )


# LLM: 只在当前快照解析不到 package_id 时调用；仅凭主任务 pin 投影写进快照的结构化诊断（source=capability_package、
#   path=capability:<id>、码属 PACKAGE_PIN_ERROR_MESSAGES）判定，不读正文、不 pin、不给新代建议；
#   没有诊断时抛原 CAPABILITY_PACKAGE_NOT_AVAILABLE，由调用方的原快照错误路径处理。
# 函数用途: 区分“本任务固定的包已停用或换代”（回执让模型告诉用户、别去重新授权）与普通的包不可见。
def _missing_package(snapshot, package_id: str) -> ToolHandlerOutcome:
    stable_id = f"capability:{package_id}"
    code = next((error.code for error in snapshot.errors
                 if error.source == "capability_package" and error.path == stable_id
                 and error.code in PACKAGE_PIN_ERROR_MESSAGES), "")
    if not code:
        raise SkillSnapshotError("CAPABILITY_PACKAGE_NOT_AVAILABLE")
    payload = {"error": "CAPABILITY_PACKAGE_TASK_PIN_UNAVAILABLE", "package_id": package_id,
               "details": {"error_code": code}, "hint": PACKAGE_PIN_ERROR_MESSAGES[code]}
    return ToolHandlerOutcome(
        "skill_search",
        False,
        json.dumps(payload, ensure_ascii=False),
        error_code="CAPABILITY_PACKAGE_TASK_PIN_UNAVAILABLE",
    )


# LLM: 只在包已由当前受限快照解析成功后调用，故不是授权失效；回执仅列不符字段名，不回显当前摘要/代次、
#   不给同名新代 next_read、不读正文或 pin。真实授权失效由 _snapshot_for/restricted 抛出，仍走 SKILL_SNAPSHOT_UNAVAILABLE。
# 函数用途: 版本字段抄错或沿用旧建议时，返回可修参数的失败，引导模型重新检索当前包并从入口重读。
def _continuation_mismatch(fields: list[str]) -> ToolHandlerOutcome:
    payload = {
        "error": "CAPABILITY_PACKAGE_CONTINUATION_MISMATCH",
        "continuation_mismatch": fields,
        "hint": "这些版本字段与当前轮该包的身份不一致，可能抄错或来自旧版本建议；本次没有读取正文。"
                "旧页码和旧 continuation 作废：不带这些字段用 action=search 重新检索该包，原样使用当前结果中的 next_read 从入口重读。",
    }
    return ToolHandlerOutcome(
        "skill_search",
        False,
        json.dumps(payload, ensure_ascii=False),
        error_code="TOOL_INVALID_ARGUMENTS",
    )


def _unavailable() -> ToolHandlerOutcome:
    return ToolHandlerOutcome(
        "skill_search",
        False,
        json.dumps({"error": "Skill 服务未装配"}, ensure_ascii=False),
        error_code="TOOL_UNAVAILABLE",
    )


# LLM: 对外错误码固定为 SKILL_SNAPSHOT_UNAVAILABLE，恢复建议不变；details.error_code 投影异常上的结构化快照错误码，
#   details.reason 只投影结构化内部原因（区分读中换代与读前已停用），都不能据此放行或自动重试。
#   调用方要区分具体原因时读 details.error_code，不解析 error 文案。改动时联查 test_capability_package_discovery。
# 函数用途: 把快照读取失败转成统一的失败回执，带出结构化错误码和可选内部原因，不返回任何正文。
def _snapshot_unavailable(exc: SkillSnapshotError) -> ToolHandlerOutcome:
    details: dict[str, str] = {"error_code": exc.error_code}
    if exc.reason:
        details["reason"] = exc.reason
    payload: dict[str, object] = {"error": str(exc), "details": details}
    return ToolHandlerOutcome(
        "skill_search",
        False,
        json.dumps(payload, ensure_ascii=False),
        error_code="SKILL_SNAPSHOT_UNAVAILABLE",
    )


# 函数用途: 解析 limit 参数(坏值回退 5,上限 20 防刷屏)。
def _safe_limit(value: object) -> int:
    try:
        limit = int(value or 5)
    except (TypeError, ValueError):
        return 5
    return max(1, min(limit, 20))


__all__ = ["SkillSearchTool", "build_skill_search_model_spec"]
