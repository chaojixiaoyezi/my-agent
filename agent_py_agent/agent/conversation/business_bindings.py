"""单一InterfaceBinding记录；反向空间关联现查，不另写空间侧镜像列表。"""
from __future__ import annotations

import uuid
from contextlib import nullcontext

from ..common.opaque_id import OpaqueIdError, validate_opaque_id
from .background_team_lifecycle import (
    BACKGROUND_IDENTITY_KEY,
    background_identity,
    background_identity_admission_held,
    background_identity_allows_work,
    background_identity_transition,
    bound_subscription_controller,
)
from .business_access import BusinessError, require_access, require_revision, validate_result
from .business_spaces import _copy


class _ObligationTargetChanged(Exception):
    """目录事务的目标不再匹配已持有的身份准入；从新快照重试。"""


def commit_background_obligation(catalog, action, params, *, actor, expected_revision, idempotency_key,
                                 target, mutate):
    """原身份准入在磁盘 quota 和 catalog 之前取得，持有到原 journal 耐久发表。"""
    store = getattr(catalog, "conversation_store", None)
    arguments = dict(actor=actor, expected_revision=expected_revision, idempotency_key=idempotency_key)
    if store is None:
        def require_host_for_managed_reference(state, request):
            desired = target(state, request)
            if desired is not None and desired[1]:
                raise BusinessError('HOST_NOT_READY', effect_outcome='not_started', details={
                    'next_action': '由绑定该 owner 规范会话库的宿主提交原订阅或绑定操作。'})
            return mutate(state, request)

        return catalog._transaction(action, params, mutate=require_host_for_managed_reference, **arguments)

    for _ in range(3):
        desired = target(catalog.authorize_call(action, params, actor=actor), params)
        reference = None
        resolution_error = None
        guarded = False
        if desired is None:
            thread_id = None
        else:
            label, canonical = desired
            try:
                thread_id = validate_opaque_id(canonical or label, kind='thread_id')
            except OpaqueIdError:
                thread_id = None
            thread = store.threads.load(thread_id) if thread_id else None
            resolver = catalog.reference_resolver
            if action in {'subscriptions.create', 'subscriptions.resume'}:
                resolver = getattr(resolver, 'bounded_controller', None)
            if canonical is None and thread is None and callable(resolver):
                try:
                    reference = catalog.controller_reference_proof(label, actor=actor, resolver=resolver)
                except BusinessError as error:
                    if error.code != 'REFERENCE_NOT_FOUND':
                        resolution_error = error
                if reference and reference.get('controller_thread_id'):
                    thread_id = validate_opaque_id(reference['controller_thread_id'], kind='thread_id')
                    thread = store.threads.load(thread_id)
                    canonical = thread_id
            guarded = thread_id is not None and bool(
                canonical or thread is not None and BACKGROUND_IDENTITY_KEY in thread.metadata
            )
        transition = (background_identity_transition(store, thread_id)
                      if guarded and not background_identity_admission_held(store, thread_id) else nullcontext())

        def guarded_mutation(state, request):
            if target(state, request) != desired:
                raise _ObligationTargetChanged
            if resolution_error is not None and action.startswith('interfaces.'):
                raise resolution_error
            return mutate(state, request, reference=reference)

        def verify():
            if resolution_error is not None:
                raise resolution_error
            if thread_id is None:
                return
            current, error = store.threads.load_report(thread_id)
            if error:
                raise BusinessError('STORE_UNAVAILABLE', effect_outcome='not_started', details={
                    'next_action': '核实已绑定控制器的规范线程记录后，用原幂等键重试。'})
            try:
                identity = background_identity(current) if current is not None else None
            except (TypeError, ValueError) as error:
                raise BusinessError('STORE_UNAVAILABLE', effect_outcome='not_started', details={
                    'next_action': '核实已绑定控制器的后台身份记录后，用原幂等键重试。'}) from error
            if identity is not None and not guarded:
                raise _ObligationTargetChanged
            if reference and reference.get('controller_thread_id') and identity is not None and (
                    label not in {current.thread_id, current.title, current.metadata[BACKGROUND_IDENTITY_KEY].get('name')}
                    or identity.space_id != reference.get('space_id')):
                raise _ObligationTargetChanged
            if guarded and (identity is None or current.owner_id != catalog.owner_id
                            or not background_identity_allows_work(current)):
                raise BusinessError('AGENT_NOT_AVAILABLE', effect_outcome='not_started', details={
                    'agent_id': thread_id,
                    'next_action': '选择可接收新义务的控制器，或先恢复该后台身份，再提交订阅或绑定更新。'})

        try:
            with transition:
                return catalog._transaction(action, params, mutate=guarded_mutation, commit_guard=verify, **arguments)
        except _ObligationTargetChanged:
            continue
    raise BusinessError('HOST_NOT_READY', effect_outcome='not_started', details={
        'next_action': '重新读取订阅和绑定的当前版本后，用原幂等键重试。'})


def _binding_obligation_target(state, row, prospective, owner_id):
    """同一控制器的既有义务或无启用订阅时，不增加身份准入要求。"""
    if prospective['controller']['mode'] != 'agent':
        return None
    identifier = prospective['binding_id']
    updated = {'bindings': {identifier: prospective}}
    previous = {'bindings': {identifier: row}} if row is not None else {'bindings': {}}
    for subscription in state.get('subscriptions', {}).values():
        if subscription.get('state') != 'active' or subscription.get('source_ref') != identifier:
            continue
        controller = bound_subscription_controller(updated, subscription, owner_id)
        if controller and (controller != bound_subscription_controller(previous, subscription, owner_id)
                           or row is not None and 'controller_thread_id' not in row):
            return prospective["controller"]["agent_id"], prospective.get("controller_thread_id")
    return None


class InterfaceBindingService:
    def __init__(self, spaces):
        self.spaces = spaces

    @staticmethod
    def view(row):
        return {key: _copy(row[key]) for key in ('binding_id', 'surface_ref', 'name', 'space_ids',
                                                'default_space_id', 'controller', 'revision')}

    def _checked(self, row, state, *, actor, action, reference=None):
        self.spaces.reference('surface', row['surface_ref'], actor=actor)
        if row['default_space_id'] not in row['space_ids']:
            raise BusinessError('SPACE_SCOPE_MISMATCH')
        for sid in row['space_ids']:
            self.spaces._space(state, sid, active=True)
            require_access(actor, action, service=self.spaces, space_id=sid, binding_id=row['binding_id'])
        if row['controller']['mode'] == 'agent':
            agent = (reference if reference is not None else
                     self.spaces.reference('agent', row.get('controller_thread_id') or row['controller']['agent_id'],
                                           actor=actor))
            if agent['state'] == 'retired':
                raise BusinessError('REFERENCE_NOT_FOUND')
            if agent.get('space_id') not in row['space_ids']:
                raise BusinessError('SPACE_SCOPE_MISMATCH')
            return agent.get('controller_thread_id')
        return None

    def call(self, action, params, *, actor, expected_revision=None, idempotency_key=None):
        service = self.spaces
        state = service.authorize_call(action, params, actor=actor)
        if action == 'interfaces.list':
            if 'surface_ref' in params:
                service.reference('surface', params['surface_ref'], actor=actor)
            rows = []
            for row in sorted(state['bindings'].values(), key=lambda r: r['binding_id']):
                if (row['state'] != 'bound' or 'space_id' in params and params['space_id'] not in row['space_ids']
                        or 'surface_ref' in params and params['surface_ref'] != row['surface_ref']):
                    continue
                try:
                    service.authorize_call(action, {'binding_id': row['binding_id']}, actor=actor, state=state)
                    self._checked(row, state, actor=actor, action=action)
                except BusinessError as error:
                    if error.code not in ('BUSINESS_ACCESS_DENIED', 'REFERENCE_NOT_FOUND', 'SPACE_ARCHIVED'):
                        raise
                    continue
                rows.append(self.view(row))
            return validate_result(action, service.page(action, params, rows, state, actor=actor))
        if action in ('interfaces.get', 'interfaces.resolve'):
            row = state['bindings'][params['binding_id']]
            self._checked(row, state, actor=actor, action=action)
            result = {'binding': self.view(row), 'allowed_actions': service.allowed_actions(actor, binding_id=row['binding_id'])}
            if action == 'interfaces.get':
                result['revision'] = row['revision']
            else:
                chosen = params.get('selected_space_id', row['default_space_id'])
                if chosen not in row['space_ids']:
                    raise BusinessError('SPACE_SCOPE_MISMATCH')
                result.update(effective_spaces=list(row['space_ids']), controller_ref=row['controller'].get('agent_id'))
            return validate_result(action, result)
        binding_id = 'binding-' + uuid.uuid4().hex if action == 'interfaces.bind' else params['binding_id']

        def target(current, values):
            row = current['bindings'].get(binding_id)
            prospective = ({'owner_id': service.owner_id, 'binding_id': binding_id, **values, 'state': 'bound'}
                           if action == 'interfaces.bind' else {**row, **values})
            if row and prospective['controller'] != row['controller']:
                prospective.pop('controller_thread_id', None)
            return _binding_obligation_target(current, row, prospective, service.owner_id)

        def mutate(current, values, *, reference=None):
            if action == 'interfaces.bind':
                if any(row['state'] == 'bound' and row['surface_ref'] == values['surface_ref'] for row in current['bindings'].values()):
                    raise BusinessError('BINDING_CONFLICT')
                row = {'owner_id': service.owner_id, 'binding_id': binding_id,
                       **_copy(values), 'revision': 0, 'state': 'bound'}
                canonical = self._checked(row, current, actor=actor, action=action, reference=reference)
                if canonical:
                    row['controller_thread_id'] = canonical
                current['bindings'][row['binding_id']] = row
                return {'binding_id': row['binding_id'], 'revision': 0, 'binding': self.view(row),
                        'allowed_actions': service.allowed_actions(actor, binding_id=row['binding_id'])}, True
            row = current['bindings'][values['binding_id']]
            require_revision(expected_revision, row['revision'])
            if action == 'interfaces.unbind':
                row.update(state='unbound', revision=row['revision'] + 1)
                return {'binding_id': row['binding_id'], 'state': 'unbound', 'unaffected_refs': list(row['space_ids'])}, True
            prospective = {**row, **{k: _copy(v) for k, v in values.items() if k != 'binding_id'}}
            if prospective['controller'] != row['controller']:
                prospective.pop('controller_thread_id', None)
            canonical = self._checked(prospective, current, actor=actor, action=action, reference=reference)
            prospective.pop('controller_thread_id', None)
            if canonical:
                prospective['controller_thread_id'] = canonical
            prospective['revision'] += 1
            current['bindings'][row['binding_id']] = prospective
            return {'binding': self.view(prospective), 'revision': prospective['revision'], 'affected_runs': []}, True
        arguments = dict(actor=actor, expected_revision=expected_revision, idempotency_key=idempotency_key, mutate=mutate)
        if action == 'interfaces.unbind':
            return service._transaction(action, params, **arguments)
        return commit_background_obligation(service, action, params, target=target, **arguments)
