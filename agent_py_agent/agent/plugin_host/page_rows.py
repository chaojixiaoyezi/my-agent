"""按已授权来源和过滤条件分页只读投影。"""
import base64
import hashlib
import json


def page_rows(rows, request, scope):
    """游标只绑定只读投影版本/过滤/Owner，不是权限令牌；改变来源或范围必须重新分页。"""
    from ..conversation.business_access import BusinessError

    limit, cursor = request.get('limit', 50), request.get('cursor')
    if type(limit) is not int or not 1 <= limit <= 100:
        raise BusinessError('INVALID_SCHEMA', details={'field': 'limit', 'reason': 'PAGE_LIMIT_OUT_OF_RANGE',
            'next_action': 'limit须为1至100的整数；保留上一页查询和过滤条件后重新读取。'})
    identity = hashlib.sha256(json.dumps([scope, rows], ensure_ascii=False, sort_keys=True).encode()).hexdigest()
    offset = 0
    if cursor is not None:
        def expired(reason, field='cursor'):
            return BusinessError('CURSOR_EXPIRED', details={'field': field, 'reason': reason,
                'pagination_recovery': '下一页须保留上一页的query及过滤参数，limit须为1至100；'
                    '可去掉cursor并按原查询从首页重新读取。游标不是授权，不能跨Owner或来源复用。'})
        if type(cursor) is not str or not 1 <= len(cursor) <= 2048:
            raise expired('CURSOR_FORMAT_INVALID')
        try:
            payload = json.loads(base64.b64decode(cursor + '='*(-len(cursor) % 4), altchars=b'-_', validate=True))
        except (ValueError, RecursionError):
            raise expired('CURSOR_FORMAT_INVALID') from None
        if (type(payload) is not dict or set(payload) != {'version', 'identity', 'offset'}
                or type(payload['version']) is not int or payload['version'] != 1):
            raise expired('CURSOR_PAYLOAD_INVALID')
        if payload['identity'] != identity:
            raise expired('CURSOR_SCOPE_OR_SOURCE_CHANGED')
        if type(payload['offset']) is not int or not 0 <= payload['offset'] <= len(rows):
            raise expired('CURSOR_OFFSET_INVALID', 'cursor.offset')
        offset = payload['offset']
    page = rows[offset:offset+limit]
    end = offset + len(page)
    next_cursor = (base64.urlsafe_b64encode(json.dumps({'version': 1, 'identity': identity, 'offset': end}).encode()).decode().rstrip('=')
                   if end < len(rows) else None)
    return page, next_cursor
