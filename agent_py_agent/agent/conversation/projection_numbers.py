"""会话投影的整数字段转换。轻量展示路径无需导入存储实现。"""


def int_or_zero(value: object) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def nonnegative_int(value: object) -> int:
    return max(0, int_or_zero(value))
