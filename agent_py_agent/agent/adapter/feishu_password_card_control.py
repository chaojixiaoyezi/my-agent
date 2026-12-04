# LLM: 密码卡nonce/状态放原SessionLockStore同一用户行，仅控制输入卡生命周期；不是密码权限账，取消不触碰hash/活跃/消息队列。
# 模块用途: 为密码首设、解锁、改密提供签名原卡及跨进程串行的取消/提交CAS，密码仍只交原UnlockService。
from __future__ import annotations

import hashlib
import json
import time
import uuid
from pathlib import Path

from ..common.json_io import locked_json_path
from ..session_lock.feishu_cards import PASSWORD_MODE_ACTIONS, password_card_username_field
from ..user_space.interaction_actor_audit import (
    interaction_actor_text,
    interaction_audit_host,
    record_interaction_actor,
)
from ..user_space.interaction_refs import sign_interaction_reference, verify_interaction_reference
from ..user_space.owner_resolver import OwnerIdentity, resolve_owner_home

_CARD_TTL_SECONDS = 600  # 原密码卡签名的有效期。
_CARD_RETRY_INTERVAL_SECONDS = 30  # 同一密码卡的后台补发间隔。


# LLM: 锁名只来自稳定user哈希，覆盖开卡/回执/提交/取消，服务内短SQL另开连接不会和长SQLite写锁互锁。
# 函数用途: 跨进程串行同用户密码卡控制，不改变认证锁状态。
def _lock(store,user):
    return locked_json_path(Path(store._path+'.card-'+hashlib.sha256(user.encode()).hexdigest()+'.json'))


# LLM: 新卡替换同用户旧nonce，签名固定个人owner/actor/mode；不自动解锁、首设或记录活跃。
# 函数用途: 在原用户行登记一张待输入卡并返回签名，不发送网络请求。
def prepare_password_card(adapter,user,mode,*,username_field=None,expected_chat_id="",pending_since=None):
    if mode not in PASSWORD_MODE_ACTIONS or not user:
        raise ValueError('密码卡模式无效')
    store=adapter._unlock.store
    owner={'provider':'feishu','owner_kind':'user','owner_id':user}
    home=resolve_owner_home(adapter.my_agent_home,OwnerIdentity(**owner)).home_dir
    now = time.time()
    payload = {
        'kind': 'session_password', 'channel': 'feishu', 'owner': owner, 'actor_id': user,
        'nonce': uuid.uuid4().hex, 'mode': mode, 'expires_at': now + _CARD_TTL_SECONDS,
        'username_field': password_card_username_field(mode, username_field),
    }
    with _lock(store, user):
        if mode == 'set_username':
            # 绑定后又清空时，即使账号名再次为空，旧的免密补设卡也必须重新打开。
            payload['username_revision'] = store.credential_snapshot(user).username_revision
        scope = {'username_field': payload['username_field'], 'expected_chat_id': expected_chat_id}
        if 'username_revision' in payload:
            scope['username_revision'] = payload['username_revision']
        delivery_state = {**scope, 'next_delivery_at': now + _CARD_RETRY_INTERVAL_SECONDS}
        with store._connect() as conn:
            if expected_chat_id:
                row = conn.execute(
                    "SELECT card_nonce, card_mode, card_status, card_expires_at, card_message_id, "
                    "card_chat_id, card_actor_json FROM private_chat_locks WHERE user_id=?", (user,),
                ).fetchone()
                if row is not None and row['card_nonce']:
                    previous = json.loads(row['card_actor_json'])
                    next_delivery_at = previous.pop('next_delivery_at', 0)
                    unexpired = row['card_expires_at'] > now
                    same_card = row['card_mode'] == mode and previous == scope
                    retriable = row['card_status'] in {'pending', 'failed'}
                    if pending_since is not None:
                        if unexpired and row['card_message_id'] and row['card_chat_id'] == expected_chat_id:
                            return None
                        if row['card_expires_at'] - _CARD_TTL_SECONDS >= pending_since and (
                            not (unexpired and same_card and retriable) or next_delivery_at > now
                        ):
                            return None
                    if unexpired and same_card and retriable:
                        if row['card_message_id'] and row['card_chat_id'] == expected_chat_id:
                            return None
                        if pending_since is not None and next_delivery_at > now:
                            return None
                        payload['nonce'] = row['card_nonce']
                        payload['expires_at'] = row['card_expires_at']
                        conn.execute("UPDATE private_chat_locks SET card_actor_json=? WHERE user_id=?",
                                     (json.dumps(delivery_state), user))
                        return sign_interaction_reference(home, payload), payload
            conn.execute("INSERT INTO private_chat_locks(user_id) VALUES(?) ON CONFLICT(user_id) DO NOTHING", (user,))
            conn.execute(
                """UPDATE private_chat_locks
                   SET card_nonce=?, card_mode=?, card_status='pending', card_expires_at=?,
                       card_message_id='', card_chat_id='', card_actor_json=?
                   WHERE user_id=?""",
                (payload['nonce'], mode, payload['expires_at'], json.dumps(delivery_state), user),
            )
    return sign_interaction_reference(home, payload), payload


def password_card_delivery_pending(adapter, payload) -> bool:
    with adapter._unlock.store._connect() as conn:
        return conn.execute(
            "SELECT 1 FROM private_chat_locks WHERE user_id=? AND card_nonce=? AND card_mode=? "
            "AND card_status IN ('pending','failed') AND card_expires_at>? AND card_message_id='' AND card_chat_id=''",
            (payload['actor_id'], payload['nonce'], payload['mode'], time.time()),
        ).fetchone() is not None


# LLM: 回执只绑定本nonce，异步旧卡回执不能覆盖新卡；发送失败不声称卡片真实送达。
# 函数用途: 保存原密码卡实际message/chat身份或失败状态。
def bind_password_card(adapter,payload,receipt):
    store=adapter._unlock.store
    delivered = bool(receipt.get('message_id') and receipt.get('chat_id'))
    with _lock(store,payload['actor_id']),store._connect() as conn:
        conn.execute(
            "UPDATE private_chat_locks SET card_message_id=?,card_chat_id=?,card_status=? WHERE user_id=? "
            "AND card_nonce=? AND card_status IN ('pending','failed') AND card_message_id='' AND card_chat_id=''",
            (str(receipt['message_id']) if delivered else '', str(receipt['chat_id']) if delivered else '',
             'pending' if delivered else 'failed', payload['actor_id'], payload['nonce']),
        )
        conn.commit()


# LLM: SDK身份、MAC及真实卡回执先核对；取消可过期且只退休本nonce，提交与取消同锁，不能取消已完成密码动作。
# 函数用途: 处理密码卡一次明确动作，密码值仅瞬时交原服务，不落状态/审计/回复。
def resolve_password_card(adapter, norm, value, *, require_username=False, require_username_if_unbound=False):
    from ..session_lock.feishu_cards import PasswordActionOutcome, password_action_outcome
    actor=str(norm.get('operator_open_id') or '')
    decision='cancel' if value.get('session_lock_action')=='pwd_cancel' else 'submit'
    payload=verify_interaction_reference(Path(adapter.my_agent_home),str(value.get('reference') or ''),
        channel='feishu',actor_id=actor,decision=decision)
    if payload.get('kind')!='session_password' or value.get('user_id')!=actor:
        raise ValueError('密码卡身份不匹配')
    mode=payload.get('mode')
    expected=PASSWORD_MODE_ACTIONS.get(mode)
    if decision!='cancel' and value.get('session_lock_action')!=expected:
        raise ValueError('密码动作不匹配')
    store=adapter._unlock.store
    with _lock(store,actor):
        row=_original_row(store,actor,payload,norm)
        if row['card_status']=='cancelled' and decision!='cancel':
            return PasswordActionOutcome(False,'这张输入卡已取消，未解锁或修改密码。')
        if row['card_status']=='cancelled':
            facts=json.loads(row['card_actor_json'])
            return PasswordActionOutcome(True,interaction_actor_text(facts)+' 已取消这张输入卡；锁和密码未改变。')
        if row['card_status']!='pending':
            return PasswordActionOutcome(False,'原卡已处理，取消没有撤销或修改已完成的操作。')
        host=interaction_audit_host(adapter.my_agent_home,payload['owner'])
        facts=record_interaction_actor(host,payload,decision='cancel' if decision=='cancel' else expected,actor=actor)
        if decision=='cancel':
            result=PasswordActionOutcome(True,interaction_actor_text(facts)+' 已取消这张输入卡；锁和密码未改变。')
        else:
            username_field=password_card_username_field(mode,payload.get('username_field','none'))
            result=password_action_outcome(
                adapter._unlock,value,norm.get('form_value') or {},username_field=username_field,
                username_revision=payload.get('username_revision'),
                require_username=require_username and mode in {'set','unlock'},
                require_username_if_unbound=require_username_if_unbound,
            )
        status='cancelled' if decision=='cancel' else 'completed' if result.ok else 'pending'
        with store._connect() as conn:
            conn.execute('UPDATE private_chat_locks SET card_status=?,card_actor_json=? WHERE user_id=? AND card_nonce=?',
                (status,json.dumps(facts,ensure_ascii=False),actor,payload['nonce']))
            conn.commit()
        return result


# LLM: 一张卡必须同时匹配原nonce/mode和飞书实际message/chat；他人、转发或旧代次不修改原行。
# 函数用途: 只读核验原密码输入卡，缺回执不能被当成真实送达。
def _original_row(store,actor,payload,norm):
    with store._connect() as conn:
        row=conn.execute('SELECT * FROM private_chat_locks WHERE user_id=?',(actor,)).fetchone()
    if (row is None or row['card_nonce']!=payload.get('nonce') or row['card_mode']!=payload.get('mode')
            or not row['card_message_id'] or row['card_message_id']!=norm.get('message_id')
            or not row['card_chat_id'] or row['card_chat_id']!=norm.get('chat_id')):
        raise ValueError('密码卡已失效或不是原私人卡')
    return row
