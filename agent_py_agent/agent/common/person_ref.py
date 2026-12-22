# LLM: 只认写法、只做遮蔽，不查人、不联网；审批和进度卡片在参数校验之前就要用，所以不依赖任何业务模块。
#   手机号、邮箱和飞书编号只在 value 里，label 是唯一可以给人看、进结果和卡片的写法。
# 模块用途: 认出一项收件人写的是手机号、邮箱、@、编号还是姓名，并给出遮好的称呼。
from __future__ import annotations

import re
from dataclasses import dataclass, field

_PHONE = re.compile(r"\+?\d{7,15}")
_MAIL = re.compile(r"[^\s@<>]+@[^\s@<>]+\.[^\s@<>]+")
# 模型看到的 @ 占位符：普通消息是 @_user_2，富文本消息是 @@_user_2；有的富文本直接给 @ou_xxx。
_MENTION = re.compile(r"@?(@_user_\d+)")
_OPEN_ID = re.compile(r"@?(ou_\w+)")


@dataclass(frozen=True)
class PersonRef:
    """名单里的一项：原样的写法、是什么（phone、mail、mention、open_id、name，看不出时为空）、去查的值、给人看的称呼。"""

    ref: str = field(repr=False)
    kind: str
    value: str = field(repr=False)
    label: str


# 函数用途: 认出一项收件人；position 是它在名单里的位置，没有别的称呼时用来指明是第几位。
def read_person_ref(ref: str, position: int) -> PersonRef:
    text = ref.strip()
    number = re.sub(r"[\s()（）-]", "", text)
    if _PHONE.fullmatch(number):
        # 飞书登记大陆手机号时不带区号，带着 +86 查不到。
        number = re.sub(r"^\+86(?=1\d{10}$)", "", number)
        return PersonRef(ref, "phone", number, f"尾号 {number[-4:]}")
    if _MAIL.fullmatch(text):
        return PersonRef(ref, "mail", text, f"{text[0]}***@{text.rpartition('@')[2]}")
    if member := _MENTION.fullmatch(text):
        return PersonRef(ref, "mention", member[1], member[1])
    if member := _OPEN_ID.fullmatch(text):
        return PersonRef(ref, "open_id", member[1], f"第 {position} 位（姓名未知）")
    name, shown = text.removeprefix("@").strip(), _masked(text)
    # 混着号码或编号的不是姓名，不拿去查通讯录。
    return PersonRef(ref, "name" if name and shown == text else "", name, shown)


# LLM: 参数此时还没有校验；写错类型的部分不显示，真正的校验在执行前做。
# 函数用途: 把一批收件人写成一行遮好的称呼，给审批卡片和进度卡片用。
def shown_people(refs: object) -> str:
    texts = [ref for ref in refs if isinstance(ref, str)] if isinstance(refs, list) else []
    return f"{len(texts)} 人：" + "、".join(read_person_ref(text, n).label for n, text in enumerate(texts, 1)) if texts else ""


# 函数用途: 遮住一段自由文字里的号码（中间有空格也算）、邮箱和飞书编号，其余照原样显示，方便对上是哪一项。
def _masked(text: str) -> str:
    digits = len(re.findall(r"\d", text))
    if digits >= 7:
        text = re.sub(r"\d", "*", text, count=digits - 4)
    # 只从一段连续字符的开头找：开头找不到，后面的字符也找不到。
    text = re.sub(r"(?<![^\s@<>])([^\s@<>])[^\s@<>]*@(?=[^\s@<>]+\.)", r"\1***@", text)
    return re.sub(r"\b(o[a-z]_)\w+", r"\1***", text)


__all__ = ["PersonRef", "read_person_ref", "shown_people"]
