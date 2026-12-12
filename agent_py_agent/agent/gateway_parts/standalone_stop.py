"""停机事实的持久格式和正常终止类型，读取方无需加载停机流程。"""

STANDALONE_STOP_SCHEMA = "gateway_standalone_stop.v1"
NORMAL_STOP_KINDS = frozenset({"planned_stop", "signal_shutdown", "planned_update_stop"})
