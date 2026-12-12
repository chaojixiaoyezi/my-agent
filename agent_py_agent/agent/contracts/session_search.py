# 模型面与handler共用模式表，旧输入只在版本化边界转换。
SESSION_SEARCH_MODES = {
    "search": (("query",), ("query", "limit", "source_type")),
    "recent": ((), ("limit", "source_type")),
    "around": (("around_id",), ("around_id", "window", "source_type")),
    "message": (("message_id",), ("message_id", "thread_id", "offset", "max_chars")),
    "thread_search": (("query",), ("query", "limit", "source_type")),
    "thread_browse": ((), ("limit", "cursor")),
}
