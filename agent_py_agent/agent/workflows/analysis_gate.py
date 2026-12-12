"""为分析步骤选择隔离参数。"""

import json


# LLM: 隔离选择不授权工具或创建子代理，只构造交给原三参handler的请求字段。
# 函数用途: 生成C-ISOLATION参数并记录非法值替换。
def isolation_params(spec, record):
    configured = spec.get('config', {}).get('analysis_isolation', 'stateless_skill')
    if configured not in ('stateless_skill', 'lightweight_subagent'):
        record.escalation_result['analysis_isolation_replaced'] = True
        configured = 'stateless_skill'
    return json.loads(json.dumps({'analysis_isolation': configured}))
