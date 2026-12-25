# LLM: 通知机器人和 agent 机器人是两个飞书应用，同一个人的 open_id 不同；找人只产出 union_id，不跨应用使用 open_id。
#   手机号、邮箱、open_id、union_id 不进日志和错误文字；对外只用 label。
# 模块用途: 判断当前用户能不能用通知机器人，并把姓名、手机号、邮箱、当前聊天里的成员换成可以发消息的人。
from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass, field, replace

from ..common.person_ref import PersonRef, read_person_ref
from ..contracts.owner_access import is_permission_admin
from ..conversation.history_page import read_conversation_history_page
from ..conversation.host_actor import requesting_actor
from ..delivery.registry import NOTIFY_CHANNEL
from ..user_space.admin_channel_identity import (
    AdminIdentityStoreError,
    find_admin_channel_identity,
    list_admin_channel_identities,
)
from ..user_space.identity_store import lookup_provider_identity
from .feishu_directory import Person, find_by_name
from .feishu_mentions import normalize_mentions
from .feishu_provider_facts import FeishuProviderFactError, _message, _provider

PERSON_NOT_FOUND = "FEISHU_NOTIFY_PERSON_NOT_FOUND"
# 公司通讯录按姓名没有给出唯一的人时，各种情况对应的错误码；原因文字由通讯录给出，同名时里面列着每个人的部门。
_DIRECTORY_CODES = {"ambiguous": PERSON_NOT_FOUND, "none": PERSON_NOT_FOUND, "no_permission": "FEISHU_APP_PERMISSION_REQUIRED",
                    "syncing": "FEISHU_DIRECTORY_SYNCING", "unavailable": "FEISHU_PROVIDER_UNAVAILABLE"}


@dataclass(frozen=True)
class PersonProblem:
    """一个找不到或不能通知的人；ref 是原样的那一项，可能是手机号，只用来对应，给人看用 label。"""

    ref: str = field(repr=False)
    reason_code: str
    reason: str
    label: str = ""


@dataclass(frozen=True)
class PeopleResolution:
    people: tuple[Person, ...] = ()
    problems: tuple[PersonProblem, ...] = ()


def notify_access(agent: object) -> tuple[bool, str]:
    """当前用户能不能让 agent 用通知机器人找别人；不能时给出原因。"""
    code, reason = notify_refusal(agent)
    return not code, reason


# LLM: 授权只看结构化身份：本机管理员、已绑定的管理员飞书身份、名单里的 open_id。群聊看提出请求的人，不看群。
#   名单与通道一起在 Gateway 启动时读取；原因文字给管理员看，不带任何编号。
# 函数用途: 不能用通知机器人时返回错误码和原因，能用时两项都为空。
def notify_refusal(agent) -> tuple[str, str]:
    if not agent.delivery_service.registry.capabilities_for(NOTIFY_CHANNEL).proactive:
        return "FEISHU_NOTIFY_NOT_CONFIGURED", (
            "还没有配置通知机器人。请管理员在 Gateway 实际使用的 agent_config.yaml 中填写通知应用的 "
            "feishu_notify_app_id 和 feishu_notify_app_secret，然后重启 Gateway。")
    allowed = set(agent.config.feishu_notify_allowed_users)
    if "all" in allowed:
        return "", ""
    if agent.home_paths.owner_kind == "group" and requesting_actor(agent) is None:
        return "FEISHU_NOTIFY_NOT_ALLOWED", "群里要由具体的人提出请求，这次运行没有发起人，不能用通知机器人"
    try:
        if _is_allowed(agent, allowed):
            return "", ""
    except AdminIdentityStoreError as exc:
        return "FEISHU_NOTIFY_NOT_ALLOWED", f"核对不了管理员身份，不能用通知机器人：{exc}"
    return "FEISHU_NOTIFY_NOT_ALLOWED", (
        "管理员没有允许这位用户通过通知机器人通知别人。要开放的话，请管理员把他的飞书 open_id 加进配置"
        " feishu_notify_allowed_users（或填 all）并重启 Gateway")


# LLM: 本机管理员在终端和飞书里是同一个人，所以两边都算 admin，也认他绑定的飞书 open_id；他在群里说话时认绑定的身份。
#   名单里的编号都是飞书 open_id，其他聊天软件的普通用户只有 all 能放行。每轮都会判断，能直接定下来的就不读绑定文件。
# 函数用途: 判断提出请求的人在不在允许名单里。
def _is_allowed(agent, allowed: set[str]) -> bool:
    home, config = agent.home_paths, agent.config
    if is_permission_admin(home):
        return "admin" in allowed or any(
            row.channel == "feishu" and row.user_id in allowed for row in list_admin_channel_identities(home.root))
    person = requesting_actor(agent).actor_id if home.owner_kind == "group" else config.my_agent_owner_id
    if home.owner_provider == "feishu" and person in allowed:
        return True
    return ("admin" in allowed and config.admin_channel_identity_enabled
            and find_admin_channel_identity(home.root, home.owner_provider, person) is not None)


# LLM: 每一项都有答案：要么是人，要么是原因；同一个人写了两种方式只算一次。任何查询失败都不会变成少一个人。
# 函数用途: 把姓名、手机号、邮箱、当前聊天的成员引用换成人。
def resolve_people(agent: object, refs: tuple[str, ...]) -> PeopleResolution:
    """把姓名、手机号、邮箱、当前聊天的成员引用换成人；一个都不漏报。"""
    entries = [read_person_ref(ref, position) for position, ref in enumerate(dict.fromkeys(refs), 1)]
    answers = {**_find_contacts(agent, [entry for entry in entries if entry.kind in ("phone", "mail")]),
               **_find_members(agent, [entry for entry in entries if entry.kind in ("mention", "open_id")]),
               **_find_names(agent, [entry for entry in entries if entry.kind == "name"])}
    people, problems = {}, []
    for entry in entries:
        answer = answers.get(entry.ref, _problem(entry,
            PERSON_NOT_FOUND, "看不出要找谁。每项只写一个人的姓名、手机号或邮箱，不要把几样写在一起"))
        if isinstance(answer, PersonProblem):
            problems.append(answer)
        elif answer.union_id in people:
            known = people[answer.union_id]
            people[answer.union_id] = replace(known, label=f"{known.label} / {answer.label}")
        else:
            people[answer.union_id] = answer
    labels = [person.label for person in people.values()]
    return PeopleResolution(tuple(
        # 两个人称呼相同（例如手机尾号一样）时加上顺序，结果才对得上。
        replace(person, label=f"{person.label}（第 {position} 位）") if labels.count(person.label) > 1 else person
        for position, person in enumerate(people.values(), 1)), tuple(problems))


def _person(entry: PersonRef, union_id: str, label: str = "") -> Person:
    return Person(union_id, label or entry.label, entry.kind)


def _problem(entry: PersonRef, code: str, reason: str) -> PersonProblem:
    return PersonProblem(entry.ref, code, reason, entry.label)


# 函数用途: 用通知机器人按手机号、邮箱找人，一次查完。
def _find_contacts(agent, entries) -> dict[str, Person | PersonProblem]:
    if not entries:
        return {}
    adapter = agent.delivery_service.registry.adapter_for(NOTIFY_CHANNEL)
    try:
        lookup = adapter.lookup_union_ids([entry.value for entry in entries if entry.kind == "mail"],
                                          [entry.value for entry in entries if entry.kind == "phone"])
    except FeishuProviderFactError as error:
        failure = _lookup_failure(error, "通知机器人", "contact:user.id:readonly")
        return {entry.ref: _problem(entry, *failure) for entry in entries}
    return {entry.ref: _person(entry, lookup.found[entry.value]) if entry.value in lookup.found else _problem(entry,
        PERSON_NOT_FOUND, "查不到这个手机号或邮箱对应的人，请核对；号码没错的话，请管理员确认他在通知机器人的可用范围内")
        for entry in entries}


# LLM: 先认当前群里正好叫这个名字的一个人，再查公司通讯录；同名时不替用户挑，列出部门让他选。
# 函数用途: 按姓名找人。
def _find_names(agent, entries) -> dict[str, Person | PersonProblem]:
    if not entries:
        return {}
    here = _chat_members(agent)
    members = _company_people(agent, [(entry, here[entry.value], entry.value) for entry in entries if entry.value in here])
    # 群成员换不成公司通用编号时（例如没开权限），通讯录照样能找到他。
    return {entry.ref: members[entry.ref] if isinstance(members.get(entry.ref), Person) else _from_directory(agent, entry)
            for entry in entries}


# 函数用途: 当前群里不重名的成员：姓名 -> open_id；不在群里时为空。
def _chat_members(agent) -> dict[str, str]:
    actor = requesting_actor(agent)
    if actor is None or actor.channel != "feishu" or agent.home_paths.owner_kind != "group":
        return {}
    try:
        names = agent.delivery_service.registry.adapter_for("feishu").group_member_snapshot(_chat_id(actor))["member_display_names"]
    except FeishuProviderFactError:  # keep: the company directory is asked next, it knows everybody who is in this group
        return {}
    counts = Counter(names.values())
    return {name: open_id for open_id, name in names.items() if counts[name] == 1}


# LLM: 通讯录给的原因写明了有哪些人、该怎么办，直接交给用户。
# 函数用途: 在公司通讯录里按姓名找一个人，找不到、同名、没权限、还在同步都说清楚。
def _from_directory(agent, entry: PersonRef) -> Person | PersonProblem:
    lookup = find_by_name(agent, entry.value)
    if lookup.status == "found":
        return _person(entry, lookup.people[0].union_id, lookup.people[0].label)
    return _problem(entry, _DIRECTORY_CODES[lookup.status], lookup.reason)


# LLM: @ 占位符只在本次请求的消息里有意义，先读原消息换成 open_id。
# 函数用途: 找出当前聊天里被 @ 的人和 channel_messages 给出的发送人。
def _find_members(agent, entries) -> dict[str, Person | PersonProblem]:
    mentioned = _mentioned_people(agent, [entry for entry in entries if entry.kind == "mention"])
    answers = {ref: answer for ref, answer in mentioned.items() if isinstance(answer, PersonProblem)}
    return {**answers, **_company_people(agent, [
        (entry, *mentioned.get(entry.ref, (entry.value, ""))) for entry in entries if entry.ref not in answers])}


# LLM: open_id 只交给发出它的 agent 机器人，由它换成 union_id；每项是 (名单里的一项, open_id, 已知的姓名)。
# 函数用途: 把 agent 机器人认识的人换成通知机器人能找到的人。
def _company_people(agent, wanted) -> dict[str, Person | PersonProblem]:
    if not wanted:
        return {}
    answers = {}
    adapter = agent.delivery_service.registry.adapter_for("feishu")
    for position, (entry, open_id, name) in enumerate(wanted):
        try:
            union_id = adapter.union_id_of(open_id)
        except FeishuProviderFactError as error:
            if error.reason_code == "FEISHU_PROVIDER_READ_REJECTED":
                answers[entry.ref] = _problem(entry, PERSON_NOT_FOUND,
                    f"agent 机器人查不到这个人（飞书答复码 {error.provider_code}），请给姓名、手机号或邮箱")
                continue
            # 凭证、权限和网络的问题对每个人都一样，不再逐个去试。
            failure = _lookup_failure(error, "agent 机器人", "contact:contact.base:readonly")
            return {**answers, **{rest.ref: _problem(rest, *failure) for rest, _open_id, _name in wanted[position:]}}
        answers[entry.ref] = _person(entry, union_id, name or _known_name(agent, open_id))
    return answers


# 函数用途: 从已有的飞书身份索引取这个人的名字，没有就留空。
def _known_name(agent, open_id: str) -> str:
    record = lookup_provider_identity(agent.home_paths, provider="feishu", provider_subject_id=open_id)
    return record.display_name if record is not None else ""


# LLM: 同一个占位符在每条消息里都从头编号，指的人不同；所以只认本次请求的消息，指到不同的人时不猜。
# 函数用途: 把 @ 占位符换成 (open_id, 姓名)，换不了的给出原因。
def _mentioned_people(agent, entries) -> dict[str, tuple[str, str] | PersonProblem]:
    if not entries:
        return {}
    actor = requesting_actor(agent)
    if actor is None or actor.channel != "feishu":
        return {entry.ref: _problem(entry, PERSON_NOT_FOUND, "只有飞书聊天里才能用 @ 指人，请给姓名、手机号或邮箱") for entry in entries}
    try:
        seen = _turn_mentions(agent, actor, {entry.value for entry in entries})
    except FeishuProviderFactError as error:
        failure = _lookup_failure(error, "agent 机器人", "im:message:readonly 和 im:message.group_msg")
        return {entry.ref: _problem(entry, *failure) for entry in entries}
    answers = {}
    for entry in entries:
        people = seen[entry.value]
        if len(people) == 1:
            answers[entry.ref] = next(iter(people.items()))
        else:
            answers[entry.ref] = _problem(entry, PERSON_NOT_FOUND,
                "这几条消息里的同一个 @ 指的不是同一个人，请给姓名、手机号或邮箱" if people
                else "这次的消息里没有这个 @，请在本条消息里重新 @ 他，或给姓名、手机号、邮箱")
    return answers


# 函数用途: 取出话题所在的群或私聊的编号。
def _chat_id(actor) -> str:
    return actor.conversation_id.partition(":thread:")[0]


# LLM: 从最新的记录往回翻，翻到这次请求自己的那条消息为止；它后面可能已经积累了几百条进度，不能只看最后几条。
#   3200 条里还没有，就是很久以前的请求（例如老的定时任务），按找不到处理，请用户重新写明是谁。
# 函数用途: 列出这次请求的用户消息，包括运行中补充的，每条是 (飞书消息编号, 正文)。
def _request_messages(agent, actor) -> list[tuple[str, str]]:
    task_id, path = agent._current_run_params.task_id, agent.conversation_store.storage.message_path(actor.source_thread_id)
    messages, before = [], None
    for _page in range(16):
        page = read_conversation_history_page(path, actor.source_thread_id, before=before, limit=200)
        for row in page.rows:
            added = row.metadata.get("kind") == "active_turn_user_input" and row.metadata.get("task_id") == task_id
            if row.role == "user" and (added or row.metadata.get("gateway_request_id") == actor.entry_request_id):
                messages.append((row.channel_message_id, row.content))
        # 只有请求自己的那条消息带 conversation_request_id 的用户行；再往前都不属于这次请求。
        reached = any(row.role == "user" and row.metadata.get("conversation_request_id") == actor.entry_request_id for row in page.rows)
        if reached or page.errors or not page.before:
            break
        before = page.before
    return messages


# LLM: @ 的对应关系只从飞书原消息读，不猜、不存。
# 函数用途: 读出这次请求的消息里每个占位符指的人：占位符 -> {open_id: 姓名}。
def _turn_mentions(agent, actor, keys: set[str]) -> dict[str, dict[str, str]]:
    seen = {key: {} for key in keys}
    for message_id, content in _request_messages(agent, actor):
        if not message_id or not keys & set(re.findall(r"@_user_\d+", content)):
            continue
        _adapter, token = _provider(agent)
        message = _message(token, _chat_id(actor), message_id)
        mentions = message.get("mentions") or ()
        for mention, person in zip(mentions, normalize_mentions(mentions), strict=True):
            if person["key"] in keys and person["open_id"]:
                seen[person["key"]][person["open_id"]] = str(mention.get("name") or "")
    return seen


# LLM: 只用固定原因码和飞书的数字码写原因，不带飞书的文字、网址或任何编号。
# 函数用途: 说明一次查人为什么没查成，以及该由谁做什么；返回错误码和原因。
def _lookup_failure(error: FeishuProviderFactError, bot: str, scopes: str) -> tuple[str, str]:
    number = f"（飞书答复码 {error.provider_code}）" if error.provider_code is not None else ""
    if error.reason_code == "FEISHU_PROVIDER_SCOPE_REQUIRED":
        return "FEISHU_APP_PERMISSION_REQUIRED", f"{bot}没有开通查人需要的权限 {scopes}{number}，请管理员在飞书开放平台开通并发布新版本"
    return error.reason_code, {
        "FEISHU_PROVIDER_AUTH_UNAVAILABLE": f"拿不到{bot}的飞书访问凭证，请管理员检查它的 App ID、App Secret 和网络",
        "FEISHU_PROVIDER_TRANSPORT_UNAVAILABLE": "连不上飞书，没有查成，请稍后再试",
    }.get(error.reason_code, f"飞书没有给出{bot}要查的结果{number}，请稍后再试，或给手机号、邮箱")


__all__ = [
    "PERSON_NOT_FOUND",
    "PeopleResolution",
    "Person",
    "PersonProblem",
    "notify_access",
    "notify_refusal",
    "resolve_people",
]
