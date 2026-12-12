"""冻结槽位数据类的快速构造：@fast_frozen 放在 @dataclass(frozen=True, slots=True) 之上。

dataclasses 为冻结类生成的 __init__ 逐字段调用 object.__setattr__(self, name, value)，每次都要在
类型上查找属性；python3.14t 关闭 GIL、上千个冻结类在 128 线程里同时构造时，类型缓存的哈希带冲突让
这些查找落到全局类型锁上（R3 §2.1、§4.1）。fast_frozen 按 dataclasses 的同一规则重新生成 __init__，
只把每个字段的赋值换成类创建时一次性取到的成员描述符 __set__；签名、默认值、default_factory、kw_only、
InitVar、__post_init__ 调用以及 eq/hash/repr/FrozenInstanceError 全部不变（差分测试钉住）；pickle/copy 状态
按转换前的布局输出，并能读回转换前后各版本写出的状态（见 _restore_state）。
同时安装 __replace__（copy.replace 协议）与 __fast_replace__；fast_replace 对未转换的类回落到
dataclasses.replace。
"""

from __future__ import annotations

import dataclasses
import sys
import threading
import types
from collections.abc import Callable

_FIELD = dataclasses._FIELD
_FIELD_INITVAR = dataclasses._FIELD_INITVAR
_HAS_DEFAULT_FACTORY = dataclasses._HAS_DEFAULT_FACTORY
_MISSING = dataclasses.MISSING

_LOCK = threading.Lock()
# 本进程内已转换的类（只读视图；每次转换整体替换元组）。
CONVERTED_CLASSES: tuple[type, ...] = ()
# 已转换类 -> 其 __fast_replace__；fast_replace 按 type(obj) 精确命中，子类不继承（回落 dataclasses.replace）。
_REPLACERS: dict[type, Callable[..., object]] = {}
# 标准库给冻结槽位数据类装的状态函数（按 fields() 顺序的值列表）；类体自己定义了其中任一个时 fast_frozen 两个都不换。
_STDLIB_STATE_FUNCTIONS = (dataclasses._dataclass_getstate, dataclasses._dataclass_setstate)
# 转换前就已是 @dataclass(frozen=True, slots=True) 的类（模块.限定名）。它们的历史读取方是标准库按位置配对的
# _dataclass_setstate，所以继续输出位置列表；新增这类转换时把类加进来。其余转换类转换前由实例 __dict__ 保存字段。
_POSITIONAL_STATE_CLASSES = frozenset((
    "agent_py_agent.agent.gateway_parts.request_event_hub.Gap",
    "agent_py_agent.agent.gateway_parts.request_event_hub.RequestEvent",
))


# LLM: 沿 MRO 找第一个定义该名字的类；必须是成员描述符（槽位），否则说明它不是槽位字段。
#   返回的是描述符的 __set__（method-wrapper），调用 setter(obj, value) 直接写槽位，不经 __setattr__。
# 函数用途: 取得某个槽位字段的写入函数，替代 __post_init__ 里的 object.__setattr__(self, "x", v)。
def slot_setter(cls: type, name: str) -> Callable[[object, object], None]:
    for klass in getattr(cls, "__mro__", ()):
        descriptor = klass.__dict__.get(name)
        if descriptor is None:
            continue
        if isinstance(descriptor, types.MemberDescriptorType):
            return descriptor.__set__
        break
    raise TypeError(f"{getattr(cls, '__qualname__', cls)!s}.{name} is not a slot field")


# LLM: dataclasses 生成的 __init__ 由 exec 在 "<string>" 里以 __create_fn__ 闭包产出，且 __qualname__ 被改成
#   “类名.__init__”；类体里手写的 __init__ 文件名与限定名都不同。fast_frozen 生成的 __init__ 也满足同一形状。
# 函数用途: 判断一个 __init__ 是否为 dataclasses（或本模块）生成的。
def _is_generated_init(cls: type, init: object) -> bool:
    code = getattr(init, "__code__", None)
    return (code is not None and code.co_filename == "<string>" and code.co_name == "__init__"
            and getattr(code, "co_qualname", "__create_fn__.").startswith("__create_fn__.")
            and getattr(init, "__qualname__", "") == f"{cls.__qualname__}.__init__")


# 函数用途: 返回参与 __init__ 的字段（普通字段与 InitVar，按定义顺序，基类字段在前），与 dataclasses 一致。
def _init_fields(cls: type) -> list[dataclasses.Field]:
    return [f for f in cls.__dataclass_fields__.values() if f._field_type in (_FIELD, _FIELD_INITVAR)]


# LLM: 与 dataclasses.__create_fn__ 同一做法：把要引用的对象作为外层函数参数传入（闭包单元），在类所在模块的
#   全局字典里 exec，得到的函数 __globals__/__module__ 与 dataclasses 生成的一致。
# 函数用途: 编译一段只定义一个内层函数的源码并返回该函数。
def _create_fn(cls: type, name: str, source_lines: list[str], namespace: dict[str, object]) -> Callable:
    body = "\n".join(f" {line}" for line in source_lines)
    text = f"def __create_fn__({', '.join(namespace)}):\n{body}\n return {name}"
    module = sys.modules.get(cls.__module__)
    scope: dict[str, object] = {}
    exec(text, module.__dict__ if module is not None else {}, scope)
    fn = scope["__create_fn__"](**namespace)
    fn.__qualname__ = f"{cls.__qualname__}.{name}"
    return fn


# LLM: 参数表、默认值对象与赋值顺序逐条对齐 dataclasses._init_fn/_field_init（slots=True、frozen=True 分支）：
#   有 default_factory 且 init 的字段用 _HAS_DEFAULT_FACTORY 哨兵占位、为哨兵时调用工厂；init=False 的字段
#   用工厂或默认值初始化；InitVar 只作参数并原样传给 __post_init__；字段名为 self 时自身参数改名。
# 函数用途: 生成以成员描述符 __set__ 直接写槽位的 __init__。
def _build_init(cls: type) -> Callable:
    fields = _init_fields(cls)
    self_name = "__dataclass_self__" if "self" in cls.__dataclass_fields__ else "self"
    namespace: dict[str, object] = {"__fast_HAS_DEFAULT_FACTORY__": _HAS_DEFAULT_FACTORY}

    def parameter(f: dataclasses.Field) -> str:
        if f.default is not _MISSING:
            namespace[f"__fast_dflt_{f.name}__"] = f.default
            return f"{f.name}=__fast_dflt_{f.name}__"
        if f.default_factory is not _MISSING:
            return f"{f.name}=__fast_HAS_DEFAULT_FACTORY__"
        return f.name

    parameters = [self_name, *(parameter(f) for f in fields if f.init and not f.kw_only)]
    keyword_only = [parameter(f) for f in fields if f.init and f.kw_only]
    if keyword_only:
        parameters += ["*", *keyword_only]
    body: list[str] = []
    for f in fields:
        if f._field_type is _FIELD_INITVAR:
            continue
        if f.default_factory is not _MISSING:
            namespace[f"__fast_factory_{f.name}__"] = f.default_factory
            value = (f"__fast_factory_{f.name}__() if {f.name} is __fast_HAS_DEFAULT_FACTORY__ else {f.name}"
                     if f.init else f"__fast_factory_{f.name}__()")
        elif f.init:
            value = f.name
        elif f.default is not _MISSING:
            namespace[f"__fast_dflt_{f.name}__"] = f.default
            value = f"__fast_dflt_{f.name}__"
        else:
            continue
        namespace[f"__fast_set_{f.name}__"] = slot_setter(cls, f.name)
        body.append(f" __fast_set_{f.name}__({self_name}, {value})")
    if hasattr(cls, "__post_init__"):
        initvars = ", ".join(f.name for f in fields if f._field_type is _FIELD_INITVAR)
        body.append(f" {self_name}.__post_init__({initvars})")
    fn = _create_fn(cls, "__init__", [f"def __init__({', '.join(parameters)}):", *(body or [" pass"])], namespace)
    original = cls.__dict__["__init__"]
    annotate = getattr(original, "__annotate__", None)
    if annotate is not None:
        fn.__annotate__ = annotate
    else:
        fn.__annotations__ = dict(original.__annotations__)
    return fn


# LLM: 只对本类实例走快路径；init=False 字段出现在改动里、或缺少无默认值的 InitVar 时，直接交给
#   dataclasses.replace，让它抛出与当前解释器完全相同的异常（3.12 为 ValueError，3.13+ 为 TypeError）。
#   这两项回落条件在生成时按字段名展开成对本次调用 changes 的字面量成员判断（与 dataclasses.replace 自己的
#   f.name in changes 同一语义），没有这类字段就不生成。不要改回对类级共享集合调用 isdisjoint(changes) 或
#   <= changes.keys()：3.14t 关闭 GIL 时两者都会进入那个共享集合的临界区，所有线程替换同一个类时排在这把锁上，
#   128 线程吞吐只有 16 线程的约 0.2。其余情况按 dataclasses.replace 的规则用 self.<字段> 补齐缺省的 init 字段与
#   带默认值的 InitVar，再以 object.__new__ + 快速 __init__ 构造（类未改 __new__、元类未改 __call__ 时与
#   cls(**changes) 等价）。
# 函数用途: 生成 __replace__/__fast_replace__。
def _build_replace(cls: type, init_fn: Callable) -> Callable:
    fields = _init_fields(cls)
    direct = cls.__new__ is object.__new__ and type(cls).__call__ is type.__call__
    namespace: dict[str, object] = {
        "__fast_cls__": cls,
        "__fast_type__": type,
        "__fast_init__": init_fn,
        "__fast_new__": object.__new__,
        "__fast_dc_replace__": dataclasses.replace,
    }
    fallback = ["__fast_type__(self) is not __fast_cls__"]
    fallback += [f"{f.name!r} in changes" for f in fields if not f.init]
    fallback += [f"{f.name!r} not in changes" for f in fields
                 if f._field_type is _FIELD_INITVAR and f.default is _MISSING]
    lines = [
        "def __replace__(self, /, **changes):",
        f" if {' or '.join(fallback)}:",
        "  return __fast_dc_replace__(self, **changes)",
    ]
    for f in fields:
        if f.init:
            lines.append(f" if {f.name!r} not in changes:")
            lines.append(f"  changes[{f.name!r}] = self.{f.name}")
    if direct:
        lines += [" __fast_obj__ = __fast_new__(__fast_cls__)", " __fast_init__(__fast_obj__, **changes)",
                  " return __fast_obj__"]
    else:
        lines.append(" return __fast_cls__(**changes)")
    return _create_fn(cls, "__replace__", lines, namespace)


# LLM: 与转换前（无 slots）实例 __dict__ 同形：旧版本没有 __setstate__，读取方按 __dict__.update 原样恢复；本模块的
#   _restore_state 按名恢复。只含 dataclasses.fields() 的字段（与标准库一致），字段未赋值时同样抛 AttributeError。
# 函数用途: 转换类的 __getstate__（pickle 与 copy 共用）：返回 {字段名: 值}。
def _named_state(self) -> dict[str, object]:
    return {f.name: getattr(self, f.name) for f in dataclasses.fields(self)}


# LLM: 标准库的 _dataclass_setstate 把状态当序列与 fields() 逐个配对：读到转换前的实例字典时，迭代出的是键，
#   槽位里会写进字段名字符串。这里按类型区分三种布局，互不歧义：dict 为转换前的实例字典，按字段名；list 为
#   标准库 _dataclass_getstate 输出的值列表，按 fields() 位置；(实例字典或 None, 槽位字典) 二元组为
#   object.__getstate__ 的槽位布局，合并后按字段名。缺少的字段用声明的 default/default_factory 补齐；未知字段名、
#   无默认值的缺失字段、值比字段多的列表和其它类型都抛 TypeError，且在写入任何槽位之前，不留下部分恢复的对象。
#   冻结类不经 __setattr__，与标准库一样用 object.__setattr__ 写槽位。
# 函数用途: 转换类的 __setstate__（pickle 与 copy 共用）：从命名、位置或槽位布局的状态恢复字段。
def _restore_state(self, state: object) -> None:
    fields = dataclasses.fields(self)
    owner = type(self).__qualname__
    if isinstance(state, dict):
        named = state
    elif type(state) is list:
        if len(state) > len(fields):
            raise TypeError(f"{owner}: pickle state has {len(state)} values for {len(fields)} fields")
        named = dict(zip([f.name for f in fields], state))
    elif type(state) is tuple and len(state) == 2 and all(part is None or isinstance(part, dict) for part in state):
        named = {**(state[0] or {}), **(state[1] or {})}
    else:
        raise TypeError(f"{owner}: unsupported pickle state {type(state).__name__} "
                        "(expected a field dict, a field list or an (instance dict, slot dict) pair)")
    unknown = named.keys() - {f.name for f in fields}
    if unknown:
        raise TypeError(f"{owner}: pickle state has unknown fields {sorted(unknown, key=repr)}")
    values = []
    for f in fields:
        if f.name in named:
            values.append(named[f.name])
        elif f.default is not _MISSING:
            values.append(f.default)
        elif f.default_factory is not _MISSING:
            values.append(f.default_factory())
        else:
            raise TypeError(f"{owner}: pickle state has no value for field {f.name!r}")
    for f, value in zip(fields, values):
        object.__setattr__(self, f.name, value)


# 函数用途: 校验 fast_frozen 的前提：冻结、slots=True、init=True 且 __init__ 由 dataclasses 生成。
def _require_convertible(cls: object) -> None:
    params = getattr(cls, "__dataclass_params__", None) if isinstance(cls, type) else None
    if params is None or "__dataclass_fields__" not in getattr(cls, "__dict__", {}):
        raise TypeError(f"fast_frozen expects a dataclass type, got {cls!r}")
    if not params.frozen or not params.init:
        raise TypeError(f"fast_frozen requires @dataclass(frozen=True, init=True) on {cls.__qualname__}")
    if "__slots__" not in cls.__dict__:
        raise TypeError(f"fast_frozen requires @dataclass(slots=True) on {cls.__qualname__}")
    if not _is_generated_init(cls, cls.__dict__.get("__init__")):
        raise TypeError(f"fast_frozen cannot replace a custom __init__ on {cls.__qualname__}")


# LLM: 类在导入时转换一次：就地替换 __init__ 并装上 __replace__/__fast_replace__，类对象身份不变；重复装饰直接返回。
#   状态函数仍是标准库那一对时换成 _restore_state（读任一布局）与按转换前布局的输出：_POSITIONAL_STATE_CLASSES
#   保留标准库的位置列表，其余为 _named_state。类体自定义的状态函数（含子类自己的）不动。
# 函数用途: 类装饰器，放在 @dataclass(frozen=True, slots=True) 之上。
def fast_frozen(cls: type) -> type:
    global CONVERTED_CLASSES
    with _LOCK:
        if cls in _REPLACERS:
            return cls
        _require_convertible(cls)
        init_fn = _build_init(cls)
        replace_fn = _build_replace(cls, init_fn)
        cls.__init__ = init_fn
        cls.__replace__ = replace_fn
        cls.__fast_replace__ = replace_fn
        if (cls.__dict__.get("__getstate__"), cls.__dict__.get("__setstate__")) == _STDLIB_STATE_FUNCTIONS:
            if f"{cls.__module__}.{cls.__qualname__}" not in _POSITIONAL_STATE_CLASSES:
                cls.__getstate__ = _named_state
            cls.__setstate__ = _restore_state
        _REPLACERS[cls] = replace_fn
        CONVERTED_CLASSES = (*CONVERTED_CLASSES, cls)
    return cls


# 函数用途: 已转换类走 __fast_replace__，其余对象（含已转换类的未转换子类）回落到 dataclasses.replace。
def fast_replace(obj: object, /, **changes: object) -> object:
    replacer = _REPLACERS.get(type(obj))
    if replacer is None:
        return dataclasses.replace(obj, **changes)
    return replacer(obj, **changes)


__all__ = ["CONVERTED_CLASSES", "fast_frozen", "fast_replace", "slot_setter"]
