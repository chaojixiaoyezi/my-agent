# LLM: 通知机器人和 agent 机器人是两个飞书应用，同一个人的 open_id 不同；找人只产出 union_id，不跨应用使用 open_id。
#   手机号、邮箱、open_id、union_id 不进日志和错误文字；对外只用 label。
# 模块用途: 判断当前用户能不能用通知机器人，并把手机号、邮箱、当前聊天里的成员换成可以发消息的人。
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Person:
    """一个可以用通知机器人找到的人；label 是给人看的称呼，例如“张三”或“尾号 1234”。"""

    union_id: str
    label: str
    source: str


@dataclass(frozen=True)
class PersonProblem:
    """一个找不到或不能通知的人，以及原因。"""

    ref: str
    reason_code: str
    reason: str


@dataclass(frozen=True)
class PeopleResolution:
    people: tuple[Person, ...] = ()
    problems: tuple[PersonProblem, ...] = ()


def notify_access(agent: object) -> tuple[bool, str]:
    """当前用户能不能让 agent 用通知机器人找别人；不能时给出原因。"""
    raise NotImplementedError


def resolve_people(agent: object, refs: tuple[str, ...]) -> PeopleResolution:
    """把手机号、邮箱、当前聊天的成员引用换成人；一个都不漏报。"""
    raise NotImplementedError
