"""只为已显式进入的后台会话接收原工具审批，列表观察不创建兴趣。"""
from __future__ import annotations

import threading
import time
from uuid import uuid4

from ...agent.gateway_parts.local_client_token import LocalClientCredentialError
from ..chat_client_context import post_gateway_json
from .tui_permission_queue import ExternalPermissionObservation


def _reset_generation(runtime_obj) -> int:
    return getattr(runtime_obj, "conversation_reset_generation", 0)


def _post_approval(agent, path, body):
    try:
        return post_gateway_json(agent, path, body, timeout=5)
    except (LocalClientCredentialError, OSError):
        return 0, {}


def _approval_page(status, result):
    if status != 200 or not isinstance(result, dict) or result.get('ok') is not True:
        return None
    coverage = result.get('coverage')
    root = result.get('root_task_id')
    rows = result.get('agent_permission_requests')
    cursor = result.get('next_cursor')
    if (coverage not in ('partial', 'complete') or not isinstance(root, str) or not isinstance(rows, list)
            or not root and (rows or coverage != 'complete')
            or cursor is not None and (not isinstance(cursor, str) or not cursor or coverage == 'complete')):
        return None
    return root, rows, cursor, coverage == 'complete'


def start_background_approval_observation(agent, navigation, stop_event, wake):
    def selected():
        snapshot = navigation.snapshot()
        return (snapshot.active_agent_id, snapshot.active_thread_id)

    def observe():
        current, view, runtime, next_read = ('', ''), None, None, 0.0
        root_generation = _reset_generation(navigation.root_runtime)
        cursor, observed_root, ready = None, None, None
        membership = ExternalPermissionObservation()

        def close():
            nonlocal view, runtime, cursor, observed_root, ready, membership
            old, old_runtime = view, runtime
            view, runtime = None, None
            cursor, observed_root, ready = None, None, None
            membership = ExternalPermissionObservation()
            if old_runtime is not None:
                old_runtime.sync_agent_permission_requests([], decision_writer=lambda *_: {'ok': False},
                                                           interest_id=old['view_id'])
            if old is not None:
                _post_approval(agent, '/client/agent-approval-view', {
                    'conversation_id': navigation.root_runtime.session_id,
                    'operation': 'close', 'view': old})

        def view_changed(selected_runtime):
            try:
                if previous is not None:
                    previous(selected_runtime)
            finally:
                wake.set()

        def reset_changed():
            if root_generation != _reset_generation(navigation.root_runtime):
                wake.set()

        # 先订阅，再读页面；读取/发送期间的切换也必须打断下一次等待。
        with navigation._lock:
            previous = navigation._view_change
            navigation._view_change = view_changed
        navigation.root_runtime.store.subscribe(reset_changed)
        try:
            while not stop_event.is_set():
                target = selected()
                observed_generation = _reset_generation(navigation.root_runtime)
                if observed_generation != root_generation:
                    close()
                    current, root_generation = target, observed_generation
                    # 原会话reset后，须重新进入后台页；滞后显示不能自动续旧兴趣。
                if target != current:
                    close()
                    current, next_read = target, 0.0
                    if all(target):
                        view = {'agent_id': target[0], 'view_id': uuid4().hex}
                        runtime = navigation.root_runtime
                if view is not None and time.monotonic() >= next_read:
                    frozen, target_runtime, target_key = dict(view), runtime, current
                    generation = _reset_generation(target_runtime)
                    source_generation = root_generation
                    body = {
                        'conversation_id': navigation.root_runtime.session_id,
                        'operation': 'observe', 'view': frozen,
                    }
                    if cursor is not None:
                        body['cursor'] = cursor
                    status, result = _post_approval(agent, '/client/agent-approval-view', body)
                    next_read = time.monotonic() + 5
                    if (selected() != target_key or generation != _reset_generation(target_runtime)
                            or source_generation != _reset_generation(navigation.root_runtime)):
                        continue
                    page = _approval_page(status, result)
                    if page is None or cursor is not None and page[0] != observed_root:
                        # 没有权威成员观察时保留面板与原请求，暂停回写直至重新核验。
                        cursor, observed_root, ready = None, None, None
                        membership = ExternalPermissionObservation()
                    elif result.get('incomplete_reason') == 'APPROVAL_SCAN_BUSY':
                        ready = None
                    else:
                        root, rows, continuation, complete = page
                        observed_root = root

                        def decide(run_id, request, decision, *, original=frozen, key=target_key,
                                   root_task_id=root, original_runtime=target_runtime,
                                   original_generation=generation, original_source_generation=source_generation):
                            # 离开/重入同名页也有不同view；迟到按钮不能借新界面复活。
                            if (selected() != key or view != original or runtime is not original_runtime
                                    or original_generation != _reset_generation(original_runtime)
                                    or original_source_generation != _reset_generation(navigation.root_runtime)
                                    or not root_task_id or (verified := ready) is None or verified[0] != root_task_id
                                    or not verified[1].includes(original['view_id'], run_id, request)):
                                return {'ok': False, 'error_code': 'BACKGROUND_APPROVAL_VIEW_INACTIVE'}
                            status, receipt = _post_approval(agent, '/client/agent-permission', {
                                'conversation_id': navigation.root_runtime.session_id,
                                'run_id': run_id, 'request': request.to_dict(), 'decision': decision.to_dict(),
                                'background_view': {**original, 'root_task_id': root_task_id}})
                            return receipt if status == 200 else {'ok': False}

                        target_runtime.apply_conversation_snapshot(generation, lambda:
                            target_runtime.sync_agent_permission_requests(
                                rows, decision_writer=decide, interest_id=frozen['view_id'],
                                complete=complete, observation=membership))
                        ready = (root, membership)
                        if continuation is None:
                            membership = ExternalPermissionObservation()
                        elif continuation != cursor:
                            # 保留原连续翻页节奏，不能因取消空闲轮询而连续挤占网关。
                            next_read = time.monotonic() + .2
                        cursor = continuation
                wake.wait(None if view is None else max(0.0, next_read - time.monotonic()))
                wake.clear()
        finally:
            with navigation._lock:
                if navigation._view_change is view_changed:
                    navigation._view_change = previous
            close()

    thread = threading.Thread(target=observe, name='tui-background-approval-view', daemon=True)
    thread.start()
    return thread
