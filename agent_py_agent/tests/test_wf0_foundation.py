from agent_py_agent.agent.assets.workflow_store import normalize_workflow_asset_id


def test_normalize_workflow_asset_id():
    assert normalize_workflow_asset_id('workflow:flow_1') == 'flow_1'
    assert normalize_workflow_asset_id('flow_1') == 'flow_1'
    assert normalize_workflow_asset_id('  workflow:my_wf  ') == 'my_wf'
    assert normalize_workflow_asset_id(123) == 123
