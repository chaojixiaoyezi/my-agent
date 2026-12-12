"""同源登录的请求内 Cookie 容器。仅由宿主在加密会话内保存，不共享进程状态。"""
from __future__ import annotations

import time
from email.utils import parsedate_to_datetime
from http.cookies import CookieError, SimpleCookie
from urllib.parse import urlsplit


class LoginCookieError(ValueError):
    """只有固定的脱敏说明可由 HTTP 层转交工具。"""


def header_values(headers, name):
    if hasattr(headers, 'get_all'):
        return headers.get_all(name, [])
    return [value for key, value in headers.items() if key.lower() == name.lower()]


def _expiry(morsel):
    try:
        if morsel['max-age']:
            return time.time() + int(morsel['max-age'])
        if morsel['expires']:
            return parsedate_to_datetime(morsel['expires']).timestamp()
    except (ValueError, TypeError, OverflowError, OSError):
        pass
    return None


class LoginCookies:
    def __init__(self, config):
        self.enabled = config['cookies']
        self.csrf = config.get('csrf_cookie')
        self.csrf_header = config['csrf_header']
        self.entries = {}
        self.changed = False
        self.issued = False

    def receive(self, url, headers):
        parts = urlsplit(url)
        secrets = []
        for line in header_values(headers, 'Set-Cookie'):
            parsed = SimpleCookie()
            try:
                parsed.load(line)
            except CookieError:
                raise LoginCookieError('源站返回的 Cookie 格式无效，已停止后续请求。请核对登录响应或改用受控浏览器。') from None
            for name, item in parsed.items():
                secrets.extend((item.value, item.coded_value))
                domain = item['domain'].lower().lstrip('.')
                if domain and parts.hostname != domain and not parts.hostname.endswith('.' + domain):
                    continue
                if item['secure'] and parts.scheme != 'https':
                    continue
                # 部分旧传输会将多个 Set-Cookie 合并到同一行，逗号不属于前一个 Path。
                path = item['path'].removesuffix(',') if len(parsed) > 1 else item['path']
                if not path.startswith('/'):
                    path = parts.path.rpartition('/')[0] or '/'
                key = name, path
                expires = _expiry(item)
                if expires is not None and expires <= time.time():
                    self.changed |= self.entries.pop(key, None) is not None
                    continue
                if any(c in item.value for c in '\r\n'):
                    continue
                entry = item.coded_value, item.value, expires
                self.changed |= self.entries.get(key) != entry
                self.entries[key] = entry
                self.issued = True
            if len(self.entries) > 64 or sum(len(k) + len(p) + len(v[0]) for (k, p), v in self.entries.items()) > 32768:
                raise LoginCookieError('源站会话 Cookie 超过 64 项或 32 KiB，已停止后续请求。请改用受控浏览器登录。')
        return secrets

    def headers(self, url, *, business=False):
        path = urlsplit(url).path or '/'
        pairs, headers = [], {}
        now = time.time()
        for (name, scope), (coded, value, expiry) in sorted(self.entries.items(), key=lambda kv: -len(kv[0][1])):
            if expiry is not None and expiry <= now:
                continue
            if scope != path and not path.startswith(scope if scope.endswith('/') else scope + '/'):
                continue
            pairs.append(f'{name}={coded}')
            if business and self.csrf == name:
                headers.setdefault(self.csrf_header, value)
        if pairs:
            headers['Cookie'] = '; '.join(pairs)
        return headers

    def apply(self, headers, url, *, business):
        if business and not self.enabled:
            return
        headers.pop('Cookie', None)
        if self.csrf and business:
            headers.pop(self.csrf_header, None)
        headers.update(self.headers(url, business=business))

    def dump(self, headers):
        # 普通根路径会话沿用原密文内容。有限期或分路径 Cookie 需要保留各自的约束。
        if all(path == '/' and value[2] is None for (_, path), value in self.entries.items()):
            return headers
        return {**headers, ':cookies': [[*key, *value] for key, value in self.entries.items()]}

    def restore(self, headers, url):
        entries = headers.pop(':cookies', None)
        if entries is not None:
            self.entries = {(name, path): (coded, value, expiry) for name, path, coded, value, expiry in entries}
        elif 'Cookie' in headers:
            # 旧会话只有请求头，未声明路径的原 Cookie 适用于同源根目录。
            for name, item in SimpleCookie(headers['Cookie']).items():
                self.entries[name, '/'] = item.coded_value, item.value, None
        self.apply(headers, url, business=True)
        return [v for coded, value, _ in self.entries.values() for v in (coded, value)]
