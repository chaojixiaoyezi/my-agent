"""资产描述块纯函数：写入、历史上限、容错读取、对外字段、R2 与 R4 辅助判断。"""
from __future__ import annotations

import copy

import pytest

from agent_py_agent.agent.assets import asset_description as ad


def test_first_write_starts_revision_one_with_history():
    block = ad.apply_description(None, '  每 20 分钟巡检一次。  ', by_kind='agent', by_display='agent', now=100.0)
    assert block['text'] == '每 20 分钟巡检一次。'
    assert block['revision'] == 1
    assert block['source'] == 'agent'
    assert block['updated_at'] == 100.0
    assert block['history'] == [{'revision': 1, 'at': 100.0, 'by': {'kind': 'agent', 'display': 'agent'},
                                 'summary': '首次写入描述'}]


def test_second_write_bumps_revision_and_keeps_input_unchanged():
    first = ad.apply_description(None, '旧描述', by_kind='agent', now=1.0)
    snapshot = copy.deepcopy(first)
    second = ad.apply_description(first, '新描述', by_kind='user', by_display='显示名', now=2.0, change_summary='加了日报')
    assert first == snapshot
    assert second['revision'] == 2 and second['source'] == 'user'
    assert second['updated_by'] == {'kind': 'user', 'display': '显示名'}
    assert [entry['summary'] for entry in second['history']] == ['首次写入描述', '加了日报']


def test_history_keeps_only_newest_entries():
    block = None
    for index in range(ad.DESCRIPTION_HISTORY_ENTRIES + 5):
        block = ad.apply_description(block, f'第 {index} 版', by_kind='agent', now=float(index + 1))
    assert block['revision'] == ad.DESCRIPTION_HISTORY_ENTRIES + 5
    assert len(block['history']) == ad.DESCRIPTION_HISTORY_ENTRIES
    assert block['history'][0]['revision'] == 6
    assert block['history'][-1]['revision'] == ad.DESCRIPTION_HISTORY_ENTRIES + 5


@pytest.mark.parametrize('text', [None, 3, '', '   ', 'x' * (ad.DESCRIPTION_MAX_SIZE + 1)])
def test_invalid_text_is_rejected_with_code(text):
    with pytest.raises(ad.AssetDescriptionError) as raised:
        ad.apply_description(None, text, by_kind='agent')
    assert raised.value.code == 'ASSET_DESCRIPTION_INVALID'
    assert str(raised.value).startswith('ASSET_DESCRIPTION_INVALID:')


def test_invalid_author_kind_is_rejected():
    with pytest.raises(ad.AssetDescriptionError):
        ad.apply_description(None, '描述', by_kind='admin')


@pytest.mark.parametrize('block', [None, [], 'text', {'text': ''}, {'text': 3}, {}])
def test_missing_or_broken_block_reads_as_no_description(block):
    view = ad.description_view(block)
    assert view == {'text': '', 'revision': 0, 'updated_at': 0.0, 'updated_by': None, 'source': 'none', 'history': []}


def test_broken_fields_are_normalized_without_raising():
    view = ad.description_view({'text': '描述', 'revision': True, 'updated_at': -5, 'updated_by': 'x',
                                'source': 'root', 'history': [None, {'revision': 0}, {'revision': 2, 'at': 'bad'}]})
    assert view['revision'] == 1
    assert view['updated_at'] == 0.0
    assert view['updated_by'] == {'kind': 'agent', 'display': 'agent'}
    assert view['source'] == 'agent'
    assert view['history'] == [{'revision': 2, 'at': 0.0, 'by': {'kind': 'agent', 'display': 'agent'}, 'summary': ''}]


def test_public_fields_without_description():
    assert ad.public_description_fields(None) == {
        'description': '', 'description_revision': 0, 'description_updated_at': '',
        'description_updated_by': None, 'description_source': 'none'}


def test_public_fields_with_history():
    block = ad.apply_description(None, '描述', by_kind='user', by_display='显示名', now=1_700_000_000.0)
    fields = ad.public_description_fields(block, include_history=True)
    assert fields['description'] == '描述'
    assert fields['description_revision'] == 1
    assert fields['description_source'] == 'user'
    assert fields['description_updated_at'].startswith('20')
    assert fields['description_updated_at'][-6] in '+-'
    assert fields['description_history'][0]['summary'] == '首次写入描述'


def test_metadata_helpers_do_not_mutate_caller():
    metadata = {'other': 1}
    block = ad.apply_description(None, '描述', by_kind='agent', now=1.0)
    merged = ad.with_description_block(metadata, block)
    assert metadata == {'other': 1}
    assert ad.description_block_of(merged) == block
    assert ad.description_block_of(None) is None
    assert ad.description_block_of({'asset_description': 'bad'}) is None


def test_logic_changed_ignores_key_order_and_none_vs_missing():
    before = {'prompt': 'a', 'rules': [{'id': 'r1', 'schedule': {'every': 60, 'tz': 'x'}}]}
    after = {'rules': [{'schedule': {'tz': 'x', 'every': 60}, 'id': 'r1'}], 'prompt': 'a', 'target': None}
    assert not ad.logic_changed(before, after, ('prompt', 'rules', 'target'))
    assert ad.logic_changed(before, {**after, 'prompt': 'b'}, ('prompt', 'rules', 'target'))


def test_r2_requires_description_only_when_logic_changed():
    ad.require_description_for_logic_change(False, None)
    ad.require_description_for_logic_change(True, '新描述')
    with pytest.raises(ad.AssetDescriptionError) as raised:
        ad.require_description_for_logic_change(True, '  ')
    assert raised.value.code == 'ASSET_DESCRIPTION_STALE'


def test_r4_mentions_outside_references():
    candidates = [('script', 'ip_lookup', 'IP 查询'), ('script', 'judge', '判定'), ('skill', 'ab', 'ab')]
    found = ad.mentioned_but_unreferenced('先跑 judge，再用 IP_LOOKUP 查归属', candidates, [('script', 'judge')])
    assert found == [{'kind': 'script', 'id': 'ip_lookup'}]
    assert ad.mentioned_but_unreferenced('', candidates, []) == []


def test_mention_check_matches_whole_ids_only():
    from agent_py_agent.agent.assets.asset_description import mentioned_but_unreferenced

    candidates = [('workflow', 'app-log-error-check', 'app-log-error-check'), ('script', 'csvsum', '求和脚本')]
    text = '每轮先运行工作流 tui1-app-log-error-check，再用求和脚本汇总。'
    assert mentioned_but_unreferenced(text, candidates, []) == [{'kind': 'script', 'id': 'csvsum'}]
    assert mentioned_but_unreferenced('运行 app-log-error-check。', candidates, []) == [
        {'kind': 'workflow', 'id': 'app-log-error-check'}]
