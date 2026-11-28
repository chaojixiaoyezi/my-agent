"""活动回合输入的执行选项核验与任务锁。"""
from .request_client import GatewayAskExecutionOptions
from .workspace_scope import GATEWAY_WORKSPACE_RECEIPT_KEY


# 图片随消息投递，文件、注入和引用需要独立执行；工作区身份由目标回合复核。
def active_text_options_match(prepared):
    if 'workspace' in prepared and (type(prepared['workspace']) is not dict
                                    or GATEWAY_WORKSPACE_RECEIPT_KEY not in prepared):
        return False
    options = GatewayAskExecutionOptions.from_payload(prepared)
    if (prepared.get('kind') != 'ask' or prepared.get('system_task')
            or not options.cli_chat_style_projection_valid or options.prompt_files or options.inject
            or (prepared.get('metadata') or {}).get('quoted_message_references') is not None):
        return False
    return True


# 周期对账持有回合锁时只尝试取得任务锁，避免和任务执行方反向等待。
def input_background_task_guard(store, task_id):
    from ..conversation.store_io import safe_file_stem
    from .io import locked_file_transition
    stem = safe_file_stem(task_id)
    return locked_file_transition(store.storage.tasks_dir / ('.' + stem + '.transition'), blocking=False)
