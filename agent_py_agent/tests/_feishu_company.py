"""公司通讯录的本机替身：接在飞书替身上，按官方接口形状答复部门、成员和通讯录权限范围；不访问飞书。"""
from __future__ import annotations

import threading
from contextlib import contextmanager
from types import SimpleNamespace
from urllib.parse import parse_qs, unquote, urlsplit

from agent_py_agent.agent.adapter.feishu import FeishuAdapter
from agent_py_agent.agent.delivery.registry import NOTIFY_CHANNEL, ChannelAdapterRegistry
from agent_py_agent.agent.user_space.home_layout import home_paths
from agent_py_agent.tests import _fake_feishu

APPS = {'cli_notify': 'notify-secret', 'cli_other': 'other-secret'}
NO_SCOPE = (400, {'code': 99991672, 'msg': 'Access denied'})
NOT_VISIBLE = (403, {'code': 40004, 'msg': 'no dept authority error'})


def employee(key, name, *departments, en_name='', nickname='', **status):
    """一个员工；手机号、邮箱、open_id 是飞书会一起给、但我们不该存的内容。"""
    return {'union_id': f'on_{key}', 'open_id': f'ou_{key}', 'user_id': f'uid_{key}', 'name': name, 'en_name': en_name, 'nickname': nickname,
            'mobile': f'+86138{key}', 'email': f'{key}@company.example', 'department_ids': list(departments or ('0',)),
            'status': {'is_frozen': False, 'is_resigned': False, 'is_activated': True, 'is_exited': False, 'is_unjoin': False, **status}}


class CompanyFeishu(_fake_feishu.FakeFeishu):
    """departments 是 {部门编号: (名称, 上级编号)}，staff 是 employee() 的列表，都要用 found() 设置。

    visible 为 None 表示通讯录权限范围是全员，否则是 (部门编号, union_id) 两个列表。
    hidden 是应用没开权限所以不给的字段；too_big 是飞书不肯一次列出所有层级的部门。
    接口短名：scopes、children、departments_batch、find_by_department、users_batch。
    """

    def __init__(self, **options):
        super().__init__(**options)
        self.request = threading.local()
        self.visible, self.hidden, self.too_big = None, set(), set()
        self.found({}, [])

    def found(self, departments, staff):
        self.departments, self.staff = departments, staff
        self.children = {}
        for department_id, (_name, parent) in departments.items():
            self.children.setdefault(parent, []).append(department_id)
        self.members = {}
        for person in staff:
            for department_id in person['department_ids']:
                self.members.setdefault(department_id, []).append(person)

    def below(self, department_id):
        found = []
        for child in self.children.get(department_id, ()):
            found += [child, *self.below(child)]
        return found

    def answer(self, call):
        parts = call.path.split('/')
        if parts[:3] == ['', 'contact', 'v3'] and parts[-1] in {'scopes', 'children', 'batch', 'find_by_department'}:
            call = call._replace(endpoint=f'{parts[3]}_batch' if parts[-1] == 'batch' else parts[-1])
        return super().answer(call)

    def _usual(self, call):
        reader = getattr(self, '_' + call.endpoint, None)
        return reader(call, parse_qs(self.request.query)) if reader and call.app in self.apps else super()._usual(call)

    def _allowed(self, department_id):
        if self.visible is None:
            return True
        return any(department_id in (top, *self.below(top)) for top in self.visible[0])

    def _page(self, query, rows, key='items'):
        start, size = int(query.get('page_token', ['0'])[0]), int(query['page_size'][0])
        assert size <= 50
        page = {key: rows[start:start + size]} if rows else {}
        return 200, {'code': 0, 'data': {**page, **({'has_more': True, 'page_token': str(start + size)} if start + size < len(rows) else {'has_more': False})}}

    def _department(self, department_id):
        name = {} if 'department_name' in self.hidden else {'name': self.departments[department_id][0]}
        return {'open_department_id': department_id, 'parent_department_id': self.departments[department_id][1], **name}

    def _person(self, person):
        return {key: value for key, value in person.items() if key not in self.hidden}

    def _scopes(self, call, query):
        # 全员范围时飞书给一级部门和根部门的直属成员；部门和个人合在一起分页。
        departments, people = self.visible or (self.children.get('0', []), [one['union_id'] for one in self.members.get('0', [])])
        status, answer = self._page(query, [('department_ids', one) for one in departments] + [('user_ids', one) for one in people])
        rows = answer['data'].pop('items', [])
        answer['data'].update({key: [one for kind, one in rows if kind == key] for key in ('department_ids', 'user_ids')})
        return status, answer

    def _children(self, call, query):
        department_id, all_levels = unquote(call.path.split('/')[-2]), query['fetch_child'] == ['true']
        if not self._allowed(department_id):
            return NOT_VISIBLE
        if all_levels and department_id in self.too_big:
            return 400, {'code': 43010, 'msg': 'big dept forbid recursion error'}
        below = self.below(department_id) if all_levels else self.children.get(department_id, [])
        return self._page(query, [self._department(one) for one in below])

    def _departments_batch(self, call, query):
        assert len(query['department_ids']) <= 50 and all(self._allowed(one) for one in query['department_ids'])
        return 200, {'code': 0, 'data': {'items': [self._department(one) for one in query['department_ids']]}}

    def _find_by_department(self, call, query):
        assert query['user_id_type'] == ['union_id'] and query['department_id_type'] == ['open_department_id']
        if not self._allowed(query['department_id'][0]):
            return NOT_VISIBLE
        return self._page(query, [self._person(one) for one in self.members.get(query['department_id'][0], [])])

    def _users_batch(self, call, query):
        assert len(query['user_ids']) <= 50 and query['user_id_type'] == ['union_id']
        return 200, {'code': 0, 'data': {'items': [self._person(one) for one in self.staff if one['union_id'] in query['user_ids']]}}


class _CompanyHandler(_fake_feishu._Handler):
    # 按编号成批查询时同一个参数会重复出现，原替身只留第一个。
    def _serve(self):
        self.server.feishu.request.query = urlsplit(self.path).query
        super()._serve()

    do_GET = do_POST = _serve


@contextmanager
def fake_company(monkeypatch, departments, staff):
    monkeypatch.setattr(_fake_feishu, 'FakeFeishu', CompanyFeishu)
    monkeypatch.setattr(_fake_feishu, '_Handler', _CompanyHandler)
    with _fake_feishu.fake_feishu(monkeypatch, apps=dict(APPS)) as service:
        service.found(departments, staff)
        yield service


def asking_agent(home, app_id='cli_notify'):
    """按姓名找人只用到共享数据根和通知机器人；app_id 留空就是没有配置通知机器人。"""
    registry = ChannelAdapterRegistry()
    if app_id:
        registry.register_adapter(NOTIFY_CHANNEL, FeishuAdapter({'feishu_app_id': app_id, 'feishu_app_secret': APPS[app_id]}))
    return SimpleNamespace(delivery_service=SimpleNamespace(registry=registry), home_paths=home_paths(home))
