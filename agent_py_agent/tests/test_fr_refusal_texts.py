"""Text-only contracts for release diagnostics. No services, installations, databases or real owners."""
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.local_storage.body_chunks import BodyReadError
from agent_py_agent.agent.user_space import storage_control as control
from agent_py_agent.agent.user_space import storage_export as batch
from agent_py_agent.agent.user_space.storage_handoff import ExportCapacity
from agent_py_agent.cli import local_delivery_status as delivery
from agent_py_agent.cli import storage_export as cli


def plain(text, *facts):
    assert all(fact in text for fact in facts), text
    assert not any(x in text for x in (
        '请先清理磁盘', '运行 ', '执行 find', 'chmod ', 'systemctl ', 'my-agent ', '--check', '--package',
        '同一条回退命令', '重试同一命令', '登录服务器',
    )), text


# Each case asserts the reason-specific next step, not just a CJK character.
@pytest.mark.parametrize(('code', 'specific'), [
    ('EXPORT_DOMAIN_UNREGISTERED', '还不支持'),
    ('EXPORT_DOMAIN_CAPACITY_CHANGED', '两次核对的文件清单不同'),
    ('EXPORT_DOMAIN_K7_MIRROR_MISMATCH', '与原文件不一致'),
    ('EXPORT_READBACK_SOURCE_MISSING', '20261208.1'),
    ('EXPORT_DOMAIN_READBACK', '旧版本没能读回'),
    ('EXPORT_DOMAIN_CONFLICT', '已有文件与本批内容不同'),
    ('EXPORT_DOMAIN_WATERMARK_CHANGED', '与本批开始时不同'),
    ('EXPORT_DOMAIN_INCOMPLETE', '还有文件或核对记录未完成'),
    ('EXPORT_DOMAIN_SOURCE_PENDING', '还有未确认的写入'),
    ('EXPORT_DOMAIN_SOURCE_UNKNOWN', '哪些记录已正式保存'),
    ('EXPORT_DOMAIN_GENERATION', '存储版本与本批不一致'),
    ('EXPORT_DOMAIN_PLAN_INVALID', '文件清单不完整或不符合要求'),
    ('EXPORT_DOMAIN_TARGET_UNSUPPORTED', '旧版文件的保存方式'),
    ('EXPORT_DOMAIN_OVERLAP', '同一个旧文件位置'),
    ('EXPORT_DOMAIN_OUTPUT_UNVERIFIED', '文件内容或时间'),
    ('EXPORT_DOMAIN_REGISTRY', '处理程序与登记不一致'),
])
@pytest.mark.parametrize('as_json', [False, True])
def test_rollback_renders_the_registered_reason_only(code, specific, as_json, capsys):
    release = '20261208.1' if code == 'EXPORT_READBACK_SOURCE_MISSING' else None
    cli._emit(SimpleNamespace(json=as_json), 'discover', 'discover_failed', code=code,
              domain='sample_domain', release=release, pending=False)
    out = capsys.readouterr().out
    if as_json:
        row = json.loads(out)
        assert row == {'step': 'discover', 'reason': 'discover_failed', 'message': row['message'],
                       'code': code, 'gateway': 'unchanged', 'pending': False, 'domain': 'sample_domain',
                       **({'release': release} if release else {})}
        out = row['message']
    plain(out, code, specific, '当前版本', '未停止任何服务')
    assert '未确认只有导回程序在运行' not in out


@pytest.mark.parametrize('stopped', [False, True])
@pytest.mark.parametrize('known', [True, False])
def test_capacity_keeps_measured_shortfall_distinct_from_unavailable(known, stopped, capsys):
    disk = SimpleNamespace(device=17, enough=False, required_bytes=3000000000, required_files=12,
                           available_bytes=2000000000, available_files=11)
    # 9d25ada8e 新增待核用户数，沿用实际估算对象，纯文案夹具不另抄字段。
    plan = ExportCapacity(disks={17: disk}) if known else None
    why, _ = cli._capacity_message(plan, stopped=stopped)
    cli._emit(SimpleNamespace(json=True), 'export' if stopped else 'discover', 'export_failed' if stopped
              else 'discover_failed', code='capacity_insufficient', capacity=why, pending=False,
              gateway='stopped' if stopped else 'unchanged')
    row = json.loads(capsys.readouterr().out)
    assert row['code'] == 'capacity_insufficient' and row['pending'] is False
    plain(row['message'], row['code'], '管理员', '暂缓', '未导回、未安装',
          '需要约 3 GB / 12 个文件，现有 2 GB / 11 个' if known else '无法核实')
    assert ('未停服' in row['message']) is (not stopped)
    assert ('需要约' in row['message']) is known


@pytest.mark.parametrize('enough', [False, True])
def test_partial_capacity_names_measured_and_unavailable_separately(enough):
    disk = SimpleNamespace(device=17, enough=enough, required_bytes=3000000000, required_files=12,
                           available_bytes=4000000000 if enough else 2000000000, available_files=13 if enough else 11)
    refusal, summary = cli._capacity_message(ExportCapacity(disks={17: disk}, deferred_owners=1))
    plain(summary, '需要约 3 GB / 12 个文件', '已核实部分' + ('充足' if enough else '不足'),
          '有 1 个用户的数据暂时读不到', '不把未知当成空间不足')
    if enough:
        assert refusal == ''
    else:
        plain(refusal, '现有 2 GB / 11 个', '管理员', '未停服')


@pytest.mark.parametrize('as_json', [False, True])
def test_permanent_temp_name_exhaustion_does_not_tell_people_to_retry_or_delete(as_json, capsys):
    exc = batch.TempAttemptsExhausted(['.fixture-a', '.fixture-b'])
    cli._emit(SimpleNamespace(json=as_json), 'export', 'export_failed', code=exc.code, gateway='stopped',
              pending=True, decision=exc.decision)
    out = capsys.readouterr().out
    plain(out, exc.code, '2', '.fixture-a', '未删除', '释放磁盘空间也不能', '暂缓', '网关已停服')
    if as_json:
        assert json.loads(out)['pending'] is True


@pytest.mark.parametrize('has_due', [False, True])
def test_scoped_status_keeps_the_code_and_only_a_real_recheck_time(has_due):
    reason = control.PERMISSION_DENIED
    message = control._permission_message(Path('/fixture/private-data'), (123.0,) if has_due else None)
    rows = control._details(('sample',), {'sample': reason}, 'ready', {reason: message})
    assert rows['sample']['reason'] == reason and rows['sample']['state'] == control.bucket(reason)
    out = control.render_domains({'domains': rows})
    plain(out, reason, '归属', '保留原件', '管理员', '核查')
    assert ('下次自动复查约' in out) is has_due
    assert '/fixture' not in out


def test_workspace_change_is_rechecked_without_user_server_access():
    reason = 'LOCAL_STORE_WORKSPACE_CHANGED'
    row = control._details(('sample',), {'sample': reason}, 'ready', {})
    assert row['sample']['reason'] == reason and row['sample']['state'] == control.bucket(reason)
    plain(control.render_domains({'domains': row}), reason, '工作区', '保留原件', '重新核对')


@pytest.mark.parametrize(('code', 'why'), [
    ('LS_BODY_SCHEMA_UNSUPPORTED', '不支持'), ('LS_BODY_CHUNK_MISSING', '缺少'),
    ('LS_BODY_REVISION_MISMATCH', '版本不一致'), ('LS_BODY_HASH_MISMATCH', '校验值'),
])
def test_body_read_refusal_names_the_actual_integrity_problem(code, why):
    err = BodyReadError(code)
    assert err.reason == code
    plain(str(err), code, why, '预览', '管理员', '原件或备份')


@pytest.mark.parametrize(('state', 'explanation'), [('last_complete_sweep', '上次完整清点'),
                                                      ('partial', '只统计了部分')])
def test_public_discard_counts_do_not_claim_delivery_or_resend(state, explanation):
    data = {'owner': {'state': state, 'as_of': 77, 'by_reason': {
        'DELIVERY_RECIPIENT_REJECTED': 2, 'DELIVERY_OUTCOME_UNKNOWN_EXPIRED': 3}}}
    line, = delivery.format_host_discard_status(data)
    plain(line, state, explanation, 'DELIVERY_RECIPIENT_REJECTED=2', 'DELIVERY_OUTCOME_UNKNOWN_EXPIRED=3',
          '拒绝', '结果未知', '不再发送')
    assert data['owner']['as_of'] == 77 and len(data['owner']['by_reason']) == 2


@pytest.mark.parametrize(('state', 'why'), [('not_measured', '还没有'), ('unavailable', '暂时读不到')])
def test_unknown_delivery_census_not_reported_as_zero_health_or_success(state, why):
    data = {'owner': {'state': state}}
    assert delivery.format_host_discard_status(data) == []  # doctor must not add an all-clear check
    line, = delivery.format_host_discard_status(data, include_unmeasured=True)
    plain(line, state, why, '不能当作零')
    assert 'shared' not in line and data == {'owner': {'state': state}}


@pytest.mark.parametrize(('reason', 'why'), [('LOCAL_STORE_PROJECTION_WAIT', '下次维护'),
                                              ('LOCAL_STORE_PROJECTION_REQUIRES_PINS', '核全保护引用')])
def test_projection_page_next_action_is_descriptive_only(reason, why):
    from agent_py_agent.agent.user_space.owner_maintenance import _projection_preparation_report

    raw = {'partial': True, 'scanned': 0, 'deleted_ids': [], 'reason_code': reason}
    report = _projection_preparation_report(raw)
    assert report == {**raw, 'executed': False, 'next_action': report['next_action']}
    assert 'next_action' not in raw
    plain(reason + '：' + report['next_action'], reason, why, '保留')
    assert _projection_preparation_report({'scanned': 2}) == {'scanned': 2, 'executed': True}


def test_root_observer_logs_existing_actions_without_promising_repair(caplog):
    from agent_py_agent.agent.user_space import creation_root_rows as root

    root._warn_root_diverged()                      # existing file-only observation
    root._warn_root_diverged('ROOT_SOURCE_MOVING')  # failed observation on a later operation
    first, second = caplog.messages[-2:]
    plain(first, 'ROOT_ROW_DIVERGED', 'action=repair_from_files', '原文件', '重新核对')
    plain(second, 'ROOT_ROW_DIVERGED', 'reason=ROOT_SOURCE_MOVING', 'action=retain_files_retry_next_operation',
          '下一次相关操作', '原文件')


def test_manual_handoff_only_describes_the_actual_service_choice():
    services = SimpleNamespace(unit='fixture', restore_plan=lambda: [('网关', 1, ('gateway', 'start')),
        ('适配器', 2, ('adapter', 'start')), ('监护服务', None, ())])
    plain(cli._next_step(services), '保持停止', '回退', '保留当前版本', '网关、适配器、监护服务')
    fallback = SimpleNamespace(unit=None, restore_plan=lambda: [])
    assert '此前在运行' not in cli._next_step(fallback)  # no proof it was running before


def test_rollback_preflight_wants_a_decision_not_a_generated_shell(monkeypatch, capsys):
    from agent_py_agent.cli import update

    prefix = Path('/fixture/install')
    old = Path('/fixture/old.run')
    monkeypatch.setattr(update.installation_maintenance, 'apply_offline_update',
                        lambda package, *, storage_check, check_only: storage_check(prefix))
    monkeypatch.setattr(update, '_check_package_storage', lambda *_, **kw: 'storage_export_required')
    monkeypatch.setattr(cli, 'package_scope', lambda _: object())
    monkeypatch.setattr(cli, '_capacity_check', lambda _: ('', '容量已核对。', object()))
    assert update.cmd_update(SimpleNamespace(check=True, package=old)) == 1
    text = capsys.readouterr().out
    plain(text, 'storage_export_required', '只检查', '未停服', '自动导回', '管理员', '决定')
    assert '/fixture/' not in text


@pytest.mark.parametrize('reason', [None, 'LS_BODY_HASH_MISMATCH'])
def test_doctor_preserves_the_missing_record_and_only_offers_a_decision(reason):
    from agent_py_agent.cli.local_doctor import _check_content_files

    missing = [{'id': 'sample', **({'reason': reason} if reason else {})}]
    checks, suggestions = [], []
    _check_content_files(checks, suggestions, missing, 1)
    assert len(checks) == len(suggestions) == 1
    assert not checks[0]['ok'] and checks[0]['details']['missing'] == missing
    plain(suggestions[0], '管理员', '决定', '原件或备份' if reason else '重建')
