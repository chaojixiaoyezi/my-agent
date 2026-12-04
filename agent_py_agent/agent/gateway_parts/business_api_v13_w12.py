"""W12 的原生扩展动作、闭合契约与就绪条件；业务逻辑由对应领域模块持有。"""
from __future__ import annotations

from ..business_spaces import (
    v13_w12_metrics as metrics,
)
from ..business_spaces import (
    v13_w12_oncall_push as oncall_push,
)
from ..business_spaces import (
    v13_w12_shifts_analytics as shifts_analytics,
)
from ..business_spaces import (
    v13_w12_telemetry as telemetry,
)
from ..plugin_host.schemas import closed, text
from .business_api_v13_contracts import V13Action


# LLM: ready只看当前宿主开关，不创建目录或把可用性当授权；读写仍走W0实时末核。
# 函数用途: 宣告本地集合动作是否具备基础服务。
def _store_ready(call):
    return bool(getattr(call.services.host.config, 'business_spaces_enabled', False))


# LLM: 成本必须有冻结usage读口，缺源不制造零消耗；此处不发查询或建状态。
# 函数用途: 检查成本查询所需的原生来源。
def _usage_ready(call):
    return _store_ready(call) and call.services.ready('usage.get')


# LLM: 异步执行复用W0的原任务端口条件；就绪检查不会派发模型工作。
# 函数用途: 检查规则转换的后台执行和任务观察入口。
def _jobs_ready(call):
    return (_store_ready(call)
            and callable(getattr(call.services.background, 'execute', None))
            and call.services.ready('tasks.get'))


V13_DEFS = {
    "V13AgentUsage": closed(
        {
            "agent_id": {"$ref": "#/$defs/Id"},
            "name": {"anyOf": [text(200, minimum=1), {"type": "null"}]},
            "actual": {"$ref": "#/$defs/UsageMeasure"},
            "estimated": {"$ref": "#/$defs/UsageMeasure"},
        }
    ),
    "V13AnalystStats": closed(
        {
            "analyst": text(128, minimum=1),
            "alerts_triaged": {"type": "integer", "minimum": 0},
            "cases_closed": {"type": "integer", "minimum": 0},
            "mttr_seconds": {"anyOf": [{"type": "number"}, {"type": "null"}]},
            "false_positive_rate": {
                "anyOf": [{"type": "number", "minimum": 0.0, "maximum": 1.0}, {"type": "null"}]
            },
            "sla_met_rate": {
                "anyOf": [{"type": "number", "minimum": 0.0, "maximum": 1.0}, {"type": "null"}]
            },
        }
    ),
    "V13AnalystThroughput": closed(
        {
            "analyst": text(128, minimum=1),
            "alerts_triaged": {"type": "integer", "minimum": 0},
            "cases_closed": {"type": "integer", "minimum": 0},
        }
    ),
    "V13CaseBrief": closed(
        {
            "case_id": {"$ref": "#/$defs/Id"},
            "title": text(300, minimum=1),
            "severity": text(16, minimum=1),
            "status": text(32, minimum=1),
        }
    ),
    "V13DeadLetterGroup": closed(
        {
            "error_code": text(128, minimum=1),
            "source": {
                "type": "string",
                "enum": ["scheduler_run", "alert_delivery", "script_run", "async_job"],
            },
            "count": {"type": "integer", "minimum": 0},
            "first_at": {"$ref": "#/$defs/Timestamp"},
            "last_at": {"$ref": "#/$defs/Timestamp"},
            "sample_refs": {"type": "array", "items": text(128, minimum=1), "maxItems": 10},
        }
    ),
    "V13EntityCount": closed(
        {
            "type": text(32, minimum=1),
            "value": text(512, minimum=1),
            "count": {"type": "integer", "minimum": 0},
        }
    ),
    "V13FunnelStage": closed(
        {
            "stage": {
                "type": "string",
                "enum": ["ingest", "normalize", "fuse", "correlate", "alert"],
            },
            "count": {"anyOf": [{"type": "integer", "minimum": 0}, {"type": "null"}]},
            "source": text(200, minimum=1),
        }
    ),
    "V13Handoff": closed(
        {
            "handoff_id": {"$ref": "#/$defs/Id"},
            "shift_id": {"type": "string", "pattern": "^[a-z][a-z0-9_]{0,31}$"},
            "from_subject": text(128, minimum=1),
            "to_subject": {"anyOf": [text(128, minimum=1), {"type": "null"}]},
            "summary": text(8000),
            "open_cases": {
                "type": "array",
                "items": {"$ref": "#/$defs/V13CaseBrief"},
                "maxItems": 100,
            },
            "open_alert_ids": {"type": "array", "items": {"$ref": "#/$defs/Id"}, "maxItems": 100},
            "notes": {"anyOf": [text(4000), {"type": "null"}]},
            "created_at": {"$ref": "#/$defs/Timestamp"},
        }
    ),
    "V13Insight": closed(
        {
            "kind": {
                "type": "string",
                "enum": [
                    "noisy_rule",
                    "rising_severity",
                    "top_entity",
                    "sla_risk",
                    "known_indicator",
                ],
            },
            "title": text(200, minimum=1),
            "detail": text(1000),
            "severity": {"type": "string", "enum": ["info", "low", "medium", "high"]},
            "evidence": {"$ref": "#/$defs/JsonObject"},
        }
    ),
    "V13InvestigationUsage": closed(
        {
            "run_id": {"$ref": "#/$defs/Id"},
            "case_id": {"$ref": "#/$defs/NullableId"},
            "task_id": {"$ref": "#/$defs/NullableId"},
            "actual": {"$ref": "#/$defs/UsageMeasure"},
        }
    ),
    "V13ModelAttempts": closed(
        {"model": text(200, minimum=1), "attempt_count": {"type": "integer", "minimum": 0}}
    ),
    "V13OnCallEntry": closed(
        {
            "subject_id": text(128, minimum=1),
            "display_name": {"anyOf": [text(120, minimum=1), {"type": "null"}]},
            "on_call": {"type": "boolean"},
            "until": {"anyOf": [{"$ref": "#/$defs/Timestamp"}, {"type": "null"}]},
            "note": {"anyOf": [text(500), {"type": "null"}]},
            "source": {"type": "string", "enum": ["self", "shift"]},
            "shift_id": {
                "anyOf": [{"type": "string", "pattern": "^[a-z][a-z0-9_]{0,31}$"}, {"type": "null"}]
            },
            "updated_at": {"anyOf": [{"$ref": "#/$defs/Timestamp"}, {"type": "null"}]},
        }
    ),
    "V13PipelineStage": closed(
        {
            "id": {"type": "string", "enum": ["ingest", "normalize", "fuse", "correlate", "alert"]},
            "status": {"type": "string", "enum": ["healthy", "degraded", "unavailable"]},
            "eps": {"anyOf": [{"type": "number"}, {"type": "null"}]},
            "lag_ms": {"anyOf": [{"type": "integer", "minimum": 0}, {"type": "null"}]},
            "processed": {"anyOf": [{"type": "integer", "minimum": 0}, {"type": "null"}]},
            "failed": {"anyOf": [{"type": "integer", "minimum": 0}, {"type": "null"}]},
            "last_activity_at": {"anyOf": [{"$ref": "#/$defs/Timestamp"}, {"type": "null"}]},
            "reason_code": {"anyOf": [text(128, minimum=1), {"type": "null"}]},
            "source": text(200, minimum=1),
        }
    ),
    "V13PushKeys": closed({"p256dh": text(128, minimum=1), "auth": text(64, minimum=1)}),
    "V13PushResult": closed(
        {
            "subscription_id": {"$ref": "#/$defs/Id"},
            "endpoint_host": text(256, minimum=1),
            "status": {"type": "string", "enum": ["delivered", "failed", "expired", "skipped"]},
            "http_status": {"anyOf": [{"type": "integer", "minimum": 0}, {"type": "null"}]},
            "error_code": {"anyOf": [text(128, minimum=1), {"type": "null"}]},
        }
    ),
    "V13RealtimeFilter": closed(
        {"space_id": {"$ref": "#/$defs/NullableId"}, "thread_id": {"$ref": "#/$defs/NullableId"}}
    ),
    "V13RuleCount": closed(
        {
            "rule_id": {"$ref": "#/$defs/NullableId"},
            "name": {"anyOf": [text(200, minimum=1), {"type": "null"}]},
            "count": {"type": "integer", "minimum": 0},
        }
    ),
    "V13Shift": closed(
        {
            "shift_id": {"type": "string", "pattern": "^[a-z][a-z0-9_]{0,31}$"},
            "name": text(120, minimum=1),
            "start": {"type": "string", "pattern": "^([01][0-9]|2[0-3]):[0-5][0-9]$"},
            "end": {"type": "string", "pattern": "^([01][0-9]|2[0-3]):[0-5][0-9]$"},
            "days": {
                "type": "array",
                "items": {
                    "type": "string",
                    "enum": ["mon", "tue", "wed", "thu", "fri", "sat", "sun"],
                },
                "maxItems": 7,
            },
            "members": {"type": "array", "items": text(128, minimum=1), "maxItems": 100},
            "lead": {"anyOf": [text(128, minimum=1), {"type": "null"}]},
        }
    ),
    "V13ShiftSchedule": closed(
        {
            "timezone": text(64, minimum=1),
            "shifts": {"type": "array", "items": {"$ref": "#/$defs/V13Shift"}, "maxItems": 20},
            "revision": {"type": "integer", "minimum": 0},
            "updated_at": {"$ref": "#/$defs/Timestamp"},
        }
    ),
    "V13SocKpis": closed(
        {
            "alerts_total": {"type": "integer", "minimum": 0},
            "alerts_open": {"type": "integer", "minimum": 0},
            "alerts_critical_open": {"type": "integer", "minimum": 0},
            "cases_open": {"type": "integer", "minimum": 0},
            "cases_closed": {"type": "integer", "minimum": 0},
            "mttd_seconds": {"anyOf": [{"type": "number"}, {"type": "null"}]},
            "mttr_seconds": {"anyOf": [{"type": "number"}, {"type": "null"}]},
            "auto_triage_ratio": {
                "anyOf": [{"type": "number", "minimum": 0.0, "maximum": 1.0}, {"type": "null"}]
            },
            "sla_breaches": {"anyOf": [{"type": "integer", "minimum": 0}, {"type": "null"}]},
        }
    ),
    "V13SpaceUsage": closed(
        {
            "space_id": {"$ref": "#/$defs/Id"},
            "actual": {"$ref": "#/$defs/UsageMeasure"},
            "estimated": {"$ref": "#/$defs/UsageMeasure"},
        }
    ),
    "V13TrendPoint": closed(
        {"at": {"$ref": "#/$defs/Timestamp"}, "count": {"type": "integer", "minimum": 0}}
    ),
    "V13TrendSeries": closed(
        {
            "key": text(64, minimum=1),
            "points": {
                "type": "array",
                "items": {"$ref": "#/$defs/V13TrendPoint"},
                "maxItems": 744,
            },
        }
    ),
    "V13SlaPolicy": closed(
        {
            "severity": {"type": "string", "enum": ["info", "low", "medium", "high", "critical"]},
            "ack_minutes": {"anyOf": [{"type": "integer", "minimum": 0}, {"type": "null"}]},
            "resolve_minutes": {"anyOf": [{"type": "integer", "minimum": 0}, {"type": "null"}]},
        }
    ),
}

V13_COLLECTIONS = {'async_jobs': 'owner',
 'audit_log': 'owner',
 'script_runs': 'owner',
 'monitor_rules': 'owner',
 'monitor_sla_policies': 'owner',
 'soc_alerts': 'owner',
 'soc_cases': 'owner',
 'soc_investigations': 'owner',
 'soc_feedback': 'owner',
 'threat_indicators': 'owner',
 'oncall_status': 'owner',
 'push_vapid_keys': 'main',
 'push_subscriptions': 'owner',
 'realtime_tickets': 'owner',
 'shift_schedule': 'owner',
 'shift_handoffs': 'owner'}

V13_JOB_KINDS = {'rule_translation': {
    'result_schema': closed(
        {
            "mode": {"type": "string", "enum": ["translate", "noise_advice", "coverage_advice"]},
            "output": {"anyOf": [text(20000), {"type": "null"}]},
            "target_format": {
                "anyOf": [{"type": "string", "enum": ["sigma", "spl", "kql"]}, {"type": "null"}]
            },
            "advice": {"type": "array", "items": text(1000), "maxItems": 20},
            "warnings": {"type": "array", "items": text(512), "maxItems": 20},
        }
    ),
    'finalize': shifts_analytics.finalize_rule_translation,
}}

V13_ACTIONS = (
    V13Action(
        name='telemetry.funnel.get',
        effect='read',
        params_schema=closed(
            {},
            {
                "space_id": {"$ref": "#/$defs/Id"},
                "window_hours": {"type": "integer", "minimum": 1, "maximum": 720},
            },
        ),
        result_schema=closed(
            {
                "window_hours": {"type": "integer", "minimum": 0},
                "ingested_count": {"anyOf": [{"type": "integer", "minimum": 0}, {"type": "null"}]},
                "normalized_count": {"anyOf": [{"type": "integer", "minimum": 0}, {"type": "null"}]},
                "fused_count": {"anyOf": [{"type": "integer", "minimum": 0}, {"type": "null"}]},
                "correlated_count": {"anyOf": [{"type": "integer", "minimum": 0}, {"type": "null"}]},
                "alert_count": {"anyOf": [{"type": "integer", "minimum": 0}, {"type": "null"}]},
                "reduction_ratio": {
                    "anyOf": [{"type": "number", "minimum": 0.0, "maximum": 1.0}, {"type": "null"}]
                },
                "stages": {"type": "array", "items": {"$ref": "#/$defs/V13FunnelStage"}, "maxItems": 5},
                "unknown": {"type": "array", "items": text(128, minimum=1), "maxItems": 20},
                "coverage": {"$ref": "#/$defs/Coverage"},
            }
        ),
        accepted_result_schema=None,
        handler=telemetry.funnel,
        ready=_store_ready,
        admin=False,
        idempotency_required=False,
        expected_revision_required=False,
        aliases=(),
    ),
    V13Action(
        name='telemetry.pipeline.health',
        effect='read',
        params_schema=closed(
            {},
            {
                "space_id": {"$ref": "#/$defs/Id"},
                "window_hours": {"type": "integer", "minimum": 1, "maximum": 720},
            },
        ),
        result_schema=closed(
            {
                "window_hours": {"type": "integer", "minimum": 0},
                "overall": {"type": "string", "enum": ["healthy", "degraded", "unavailable"]},
                "stages": {"type": "array", "items": {"$ref": "#/$defs/V13PipelineStage"}, "maxItems": 5},
                "generated_at": {"$ref": "#/$defs/Timestamp"},
            }
        ),
        accepted_result_schema=None,
        handler=telemetry.pipeline_health,
        ready=_store_ready,
        admin=False,
        idempotency_required=False,
        expected_revision_required=False,
        aliases=(),
    ),
    V13Action(
        name='telemetry.dead_letters.list',
        effect='read',
        params_schema=closed(
            {},
            {
                "space_id": {"$ref": "#/$defs/Id"},
                "window_hours": {"type": "integer", "minimum": 1, "maximum": 720},
                "source": {
                    "type": "string",
                    "enum": ["scheduler_run", "alert_delivery", "script_run", "async_job"],
                },
            },
        ),
        result_schema=closed(
            {
                "window_hours": {"type": "integer", "minimum": 0},
                "groups": {
                    "type": "array",
                    "items": {"$ref": "#/$defs/V13DeadLetterGroup"},
                    "maxItems": 200,
                },
                "total": {"type": "integer", "minimum": 0},
                "unknown": {"type": "array", "items": text(128, minimum=1), "maxItems": 20},
                "coverage": {"$ref": "#/$defs/Coverage"},
            }
        ),
        accepted_result_schema=None,
        handler=telemetry.dead_letters,
        ready=_store_ready,
        admin=False,
        idempotency_required=False,
        expected_revision_required=False,
        aliases=(),
    ),
    V13Action(
        name='metrics.dashboard',
        effect='read',
        params_schema=closed(
            {},
            {
                "window": {"type": "string", "pattern": "^[1-9][0-9]{0,3}[mhd]$"},
                "space_id": {"$ref": "#/$defs/Id"},
            },
        ),
        result_schema=closed(
            {
                "window": {"type": "string", "pattern": "^[1-9][0-9]{0,3}[mhd]$"},
                "kpis": {"$ref": "#/$defs/V13SocKpis"},
                "trend": {"type": "array", "items": {"$ref": "#/$defs/V13TrendPoint"}, "maxItems": 744},
                "top_rules": {"type": "array", "items": {"$ref": "#/$defs/V13RuleCount"}, "maxItems": 10},
                "coverage": {"$ref": "#/$defs/Coverage"},
            }
        ),
        accepted_result_schema=None,
        handler=metrics.dashboard,
        ready=_store_ready,
        admin=False,
        idempotency_required=False,
        expected_revision_required=False,
        aliases=(),
    ),
    V13Action(
        name='metrics.alerts_trend',
        effect='read',
        params_schema=closed(
            {},
            {
                "window": {"type": "string", "pattern": "^[1-9][0-9]{0,3}[mhd]$"},
                "space_id": {"$ref": "#/$defs/Id"},
                "bucket": {"type": "string", "enum": ["hour", "day"]},
                "group_by": {"type": "string", "enum": ["severity", "status", "source", "rule"]},
            },
        ),
        result_schema=closed(
            {
                "window": {"type": "string", "pattern": "^[1-9][0-9]{0,3}[mhd]$"},
                "bucket": {"type": "string", "enum": ["hour", "day"]},
                "series": {"type": "array", "items": {"$ref": "#/$defs/V13TrendSeries"}, "maxItems": 20},
                "coverage": {"$ref": "#/$defs/Coverage"},
            }
        ),
        accepted_result_schema=None,
        handler=metrics.alerts_trend,
        ready=_store_ready,
        admin=False,
        idempotency_required=False,
        expected_revision_required=False,
        aliases=(),
    ),
    V13Action(
        name='metrics.soc',
        effect='read',
        params_schema=closed(
            {},
            {
                "window": {"type": "string", "pattern": "^[1-9][0-9]{0,3}[mhd]$"},
                "space_id": {"$ref": "#/$defs/Id"},
            },
        ),
        result_schema=closed(
            {
                "window": {"type": "string", "pattern": "^[1-9][0-9]{0,3}[mhd]$"},
                "mttd_seconds": {"anyOf": [{"type": "number"}, {"type": "null"}]},
                "mttr_seconds": {"anyOf": [{"type": "number"}, {"type": "null"}]},
                "case_mttr_seconds": {"anyOf": [{"type": "number"}, {"type": "null"}]},
                "analysts": {
                    "type": "array",
                    "items": {"$ref": "#/$defs/V13AnalystThroughput"},
                    "maxItems": 200,
                },
                "queue": closed(
                    {
                        "new": {"type": "integer", "minimum": 0},
                        "acknowledged": {"type": "integer", "minimum": 0},
                        "in_progress": {"type": "integer", "minimum": 0},
                    }
                ),
                "automation": closed(
                    {
                        "ai_verdicts": {"type": "integer", "minimum": 0},
                        "human_overrides": {"type": "integer", "minimum": 0},
                        "agreement_rate": {
                            "anyOf": [{"type": "number", "minimum": 0.0, "maximum": 1.0}, {"type": "null"}]
                        },
                    }
                ),
                "coverage": {"$ref": "#/$defs/Coverage"},
            }
        ),
        accepted_result_schema=None,
        handler=metrics.soc_metrics,
        ready=_store_ready,
        admin=False,
        idempotency_required=False,
        expected_revision_required=False,
        aliases=('telemetry.soc_metrics.get',),
    ),
    V13Action(
        name='metrics.alert_stats',
        effect='read',
        params_schema=closed(
            {},
            {
                "window": {"type": "string", "pattern": "^[1-9][0-9]{0,3}[mhd]$"},
                "space_id": {"$ref": "#/$defs/Id"},
            },
        ),
        result_schema=closed(
            {
                "window": {"type": "string", "pattern": "^[1-9][0-9]{0,3}[mhd]$"},
                "total": {"type": "integer", "minimum": 0},
                "by_severity": {"$ref": "#/$defs/JsonObject"},
                "by_status": {"$ref": "#/$defs/JsonObject"},
                "by_source": {"$ref": "#/$defs/JsonObject"},
                "by_verdict": {"$ref": "#/$defs/JsonObject"},
                "top_rules": {"type": "array", "items": {"$ref": "#/$defs/V13RuleCount"}, "maxItems": 10},
                "top_entities": {
                    "type": "array",
                    "items": {"$ref": "#/$defs/V13EntityCount"},
                    "maxItems": 10,
                },
                "coverage": {"$ref": "#/$defs/Coverage"},
            }
        ),
        accepted_result_schema=None,
        handler=metrics.alert_stats,
        ready=_store_ready,
        admin=False,
        idempotency_required=False,
        expected_revision_required=False,
        aliases=(),
    ),
    V13Action(
        name='insights.soc',
        effect='read',
        params_schema=closed(
            {},
            {
                "window": {"type": "string", "pattern": "^[1-9][0-9]{0,3}[mhd]$"},
                "space_id": {"$ref": "#/$defs/Id"},
            },
        ),
        result_schema=closed(
            {
                "window": {"type": "string", "pattern": "^[1-9][0-9]{0,3}[mhd]$"},
                "insights": {"type": "array", "items": {"$ref": "#/$defs/V13Insight"}, "maxItems": 20},
                "coverage": {"$ref": "#/$defs/Coverage"},
            }
        ),
        accepted_result_schema=None,
        handler=metrics.insights,
        ready=_store_ready,
        admin=False,
        idempotency_required=False,
        expected_revision_required=False,
        aliases=(),
    ),
    V13Action(
        name='costs.dashboard',
        effect='read',
        params_schema=closed(
            {},
            {
                "window": {"type": "string", "pattern": "^[1-9][0-9]{0,3}[mhd]$"},
                "space_id": {"$ref": "#/$defs/Id"},
            },
        ),
        result_schema=closed(
            {
                "window": {"type": "string", "pattern": "^[1-9][0-9]{0,3}[mhd]$"},
                "totals": closed(
                    {
                        "actual": {"$ref": "#/$defs/UsageMeasure"},
                        "estimated": {"$ref": "#/$defs/UsageMeasure"},
                    }
                ),
                "by_agent": {"type": "array", "items": {"$ref": "#/$defs/V13AgentUsage"}, "maxItems": 100},
                "by_space": {"type": "array", "items": {"$ref": "#/$defs/V13SpaceUsage"}, "maxItems": 100},
                "by_model": {
                    "type": "array",
                    "items": {"$ref": "#/$defs/V13ModelAttempts"},
                    "maxItems": 100,
                },
                "unknown": {"type": "array", "items": text(128, minimum=1), "maxItems": 20},
                "coverage": {"$ref": "#/$defs/Coverage"},
            }
        ),
        accepted_result_schema=None,
        handler=metrics.costs_dashboard,
        ready=_usage_ready,
        admin=False,
        idempotency_required=False,
        expected_revision_required=False,
        aliases=(),
    ),
    V13Action(
        name='costs.investigations_aggregate',
        effect='read',
        params_schema=closed(
            {},
            {
                "window": {"type": "string", "pattern": "^[1-9][0-9]{0,3}[mhd]$"},
                "space_id": {"$ref": "#/$defs/Id"},
                "limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 50},
            },
        ),
        result_schema=closed(
            {
                "window": {"type": "string", "pattern": "^[1-9][0-9]{0,3}[mhd]$"},
                "investigations": {"type": "integer", "minimum": 0},
                "totals": {"$ref": "#/$defs/UsageMeasure"},
                "avg_input_tokens": {"anyOf": [{"type": "number"}, {"type": "null"}]},
                "avg_output_tokens": {"anyOf": [{"type": "number"}, {"type": "null"}]},
                "top": {
                    "type": "array",
                    "items": {"$ref": "#/$defs/V13InvestigationUsage"},
                    "maxItems": 100,
                },
                "unknown": {"type": "array", "items": text(128, minimum=1), "maxItems": 20},
                "coverage": {"$ref": "#/$defs/Coverage"},
            }
        ),
        accepted_result_schema=None,
        handler=metrics.costs_investigations,
        ready=_usage_ready,
        admin=False,
        idempotency_required=False,
        expected_revision_required=False,
        aliases=(),
    ),
    V13Action(
        name='oncall.list',
        effect='read',
        params_schema=closed({}),
        result_schema=closed(
            {
                "items": {"type": "array", "items": {"$ref": "#/$defs/V13OnCallEntry"}, "maxItems": 500},
                "current_shift_id": {
                    "anyOf": [{"type": "string", "pattern": "^[a-z][a-z0-9_]{0,31}$"}, {"type": "null"}]
                },
                "coverage": {"$ref": "#/$defs/Coverage"},
            }
        ),
        accepted_result_schema=None,
        handler=oncall_push.oncall_list,
        ready=_store_ready,
        admin=False,
        idempotency_required=False,
        expected_revision_required=False,
        aliases=(),
    ),
    V13Action(
        name='oncall.me.get',
        effect='read',
        params_schema=closed({}),
        result_schema=closed({"entry": {"$ref": "#/$defs/V13OnCallEntry"}}),
        accepted_result_schema=None,
        handler=oncall_push.oncall_me_get,
        ready=_store_ready,
        admin=False,
        idempotency_required=False,
        expected_revision_required=False,
        aliases=(),
    ),
    V13Action(
        name='oncall.me.set',
        effect='config',
        params_schema=closed(
            {"on_call": {"type": "boolean"}},
            {
                "until": {"$ref": "#/$defs/Timestamp"},
                "note": text(500),
                "display_name": text(120, minimum=1),
            },
        ),
        result_schema=closed(
            {"entry": {"$ref": "#/$defs/V13OnCallEntry"}, "revision": {"type": "integer", "minimum": 0}}
        ),
        accepted_result_schema=None,
        handler=oncall_push.oncall_me_set,
        ready=_store_ready,
        admin=False,
        idempotency_required=True,
        expected_revision_required=False,
        aliases=(),
    ),
    V13Action(
        name='push.vapid.configure',
        effect='config',
        params_schema=closed({}, {"subject": text(256, minimum=1)}),
        result_schema=closed(
            {
                "key_id": {"$ref": "#/$defs/Id"},
                "public_key": text(128, minimum=1),
                "subject_configured": {"type": "boolean"},
                "created": {"type": "boolean"},
            }
        ),
        accepted_result_schema=None,
        handler=oncall_push.vapid_configure,
        ready=_store_ready,
        admin=True,
        idempotency_required=True,
        expected_revision_required=False,
        aliases=(),
    ),
    V13Action(
        name='push.public_key',
        effect='read',
        params_schema=closed({}),
        result_schema=closed(
            {
                "key_id": {"$ref": "#/$defs/Id"},
                "public_key": text(128, minimum=1),
                "subject_configured": {"type": "boolean"},
            }
        ),
        accepted_result_schema=None,
        handler=oncall_push.public_key,
        ready=oncall_push.vapid_ready,
        admin=False,
        idempotency_required=False,
        expected_revision_required=False,
        aliases=(),
    ),
    V13Action(
        name='push.subscribe',
        effect='config',
        params_schema=closed(
            {
                "endpoint": {"type": "string", "minLength": 1, "maxLength": 2048, "pattern": "^https?://"},
                "keys": {"$ref": "#/$defs/V13PushKeys"},
            },
            {"user_agent": text(256, minimum=1)},
        ),
        result_schema=closed(
            {
                "subscription_id": {"$ref": "#/$defs/Id"},
                "endpoint_host": text(256, minimum=1),
                "created": {"type": "boolean"},
            }
        ),
        accepted_result_schema=None,
        handler=oncall_push.subscribe,
        ready=oncall_push.vapid_ready,
        admin=False,
        idempotency_required=True,
        expected_revision_required=False,
        aliases=(),
    ),
    V13Action(
        name='push.unsubscribe',
        effect='config',
        params_schema=closed(
            {},
            {
                "endpoint": {"type": "string", "minLength": 1, "maxLength": 2048, "pattern": "^https?://"},
                "subscription_id": {"$ref": "#/$defs/Id"},
            },
        ),
        result_schema=closed({"removed": {"type": "boolean"}}),
        accepted_result_schema=None,
        handler=oncall_push.unsubscribe,
        ready=_store_ready,
        admin=False,
        idempotency_required=True,
        expected_revision_required=False,
        aliases=(),
    ),
    V13Action(
        name='push.test',
        effect='execute',
        params_schema=closed({}, {"title": text(120, minimum=1), "body": text(500)}),
        result_schema=closed(
            {
                "results": {"type": "array", "items": {"$ref": "#/$defs/V13PushResult"}, "maxItems": 20},
                "delivered": {"type": "integer", "minimum": 0},
                "failed": {"type": "integer", "minimum": 0},
            }
        ),
        accepted_result_schema=None,
        handler=oncall_push.push_test,
        ready=oncall_push.vapid_ready,
        admin=False,
        idempotency_required=True,
        expected_revision_required=False,
        aliases=(),
    ),
    V13Action(
        name='realtime.ticket.mint',
        effect='config',
        params_schema=closed(
            {"channel": {"type": "string", "pattern": "^[a-z][a-z0-9_]{0,31}$"}},
            {
                "space_id": {"$ref": "#/$defs/Id"},
                "thread_id": {"$ref": "#/$defs/Id"},
                "ttl_seconds": {"type": "integer", "minimum": 10, "maximum": 300},
            },
        ),
        result_schema=closed(
            {
                "ticket": text(128, minimum=1),
                "channel": {"type": "string", "pattern": "^[a-z][a-z0-9_]{0,31}$"},
                "filter": {"$ref": "#/$defs/V13RealtimeFilter"},
                "expires_at": {"$ref": "#/$defs/Timestamp"},
                "ws_path": text(300, minimum=1),
            }
        ),
        accepted_result_schema=None,
        handler=oncall_push.ticket_mint,
        ready=_store_ready,
        admin=False,
        idempotency_required=True,
        expected_revision_required=False,
        aliases=(),
    ),
    V13Action(
        name='realtime.ticket.verify',
        effect='control',
        params_schema=closed(
            {
                "ticket": text(128, minimum=1),
                "channel": {"type": "string", "pattern": "^[a-z][a-z0-9_]{0,31}$"},
            }
        ),
        result_schema=closed(
            {
                "valid": {"type": "boolean"},
                "owner_id": {"$ref": "#/$defs/Id"},
                "subject_id": text(128, minimum=1),
                "channel": {"type": "string", "pattern": "^[a-z][a-z0-9_]{0,31}$"},
                "filter": {"$ref": "#/$defs/V13RealtimeFilter"},
                "expires_at": {"$ref": "#/$defs/Timestamp"},
            }
        ),
        accepted_result_schema=None,
        handler=oncall_push.ticket_verify,
        ready=_store_ready,
        admin=False,
        idempotency_required=True,
        expected_revision_required=False,
        aliases=(),
    ),
    V13Action(
        name='realtime.health',
        effect='read',
        params_schema=closed({}),
        result_schema=closed(
            {
                "status": {"type": "string", "enum": ["healthy", "degraded", "unavailable"]},
                "transport": {"const": "ndjson"},
                "stream_route": text(64, minimum=1),
                "websocket_bridge": {"const": "bff"},
                "business_spaces_enabled": {"type": "boolean"},
                "active_tickets": {"type": "integer", "minimum": 0},
                "server_time": {"$ref": "#/$defs/Timestamp"},
            }
        ),
        accepted_result_schema=None,
        handler=oncall_push.realtime_health,
        ready=_store_ready,
        admin=False,
        idempotency_required=False,
        expected_revision_required=False,
        aliases=(),
    ),
    V13Action(
        name='shifts.schedule.get',
        effect='read',
        params_schema=closed({}),
        result_schema=closed(
            {
                "schedule": {"anyOf": [{"$ref": "#/$defs/V13ShiftSchedule"}, {"type": "null"}]},
                "current": closed(
                    {
                        "shift_id": {
                            "anyOf": [
                                {"type": "string", "pattern": "^[a-z][a-z0-9_]{0,31}$"},
                                {"type": "null"},
                            ]
                        },
                        "on_duty": {"type": "array", "items": text(128, minimum=1), "maxItems": 100},
                        "lead": {"anyOf": [text(128, minimum=1), {"type": "null"}]},
                    }
                ),
            }
        ),
        accepted_result_schema=None,
        handler=shifts_analytics.schedule_get,
        ready=_store_ready,
        admin=False,
        idempotency_required=False,
        expected_revision_required=False,
        aliases=(),
    ),
    V13Action(
        name='shifts.schedule.set',
        effect='config',
        params_schema=closed(
            {
                "timezone": text(64, minimum=1),
                "shifts": {"type": "array", "items": {"$ref": "#/$defs/V13Shift"}, "maxItems": 20},
            }
        ),
        result_schema=closed({"schedule": {"$ref": "#/$defs/V13ShiftSchedule"}}),
        accepted_result_schema=None,
        handler=shifts_analytics.schedule_set,
        ready=_store_ready,
        admin=True,
        idempotency_required=True,
        expected_revision_required=True,
        aliases=(),
    ),
    V13Action(
        name='shifts.handoffs.list',
        effect='read',
        params_schema=closed(
            {},
            {
                "shift_id": {"type": "string", "pattern": "^[a-z][a-z0-9_]{0,31}$"},
                "limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 50},
                "cursor": {"$ref": "#/$defs/Cursor"},
            },
        ),
        result_schema=closed(
            {
                "items": {"type": "array", "items": {"$ref": "#/$defs/V13Handoff"}, "maxItems": 100},
                "next_cursor": {"anyOf": [{"$ref": "#/$defs/Cursor"}, {"type": "null"}]},
                "coverage": {"$ref": "#/$defs/Coverage"},
            }
        ),
        accepted_result_schema=None,
        handler=shifts_analytics.handoffs_list,
        ready=_store_ready,
        admin=False,
        idempotency_required=False,
        expected_revision_required=False,
        aliases=(),
    ),
    V13Action(
        name='shifts.handoffs.create',
        effect='config',
        params_schema={'type': 'object',
         'properties': {'shift_id': {'type': 'string', 'pattern': '^[a-z][a-z0-9_]{0,31}$'},
                        'to_subject': {'type': 'string', 'minLength': 1, 'maxLength': 128},
                        'summary': {'type': 'string', 'minLength': 0, 'maxLength': 8000},
                        'open_alert_ids': {'type': 'array', 'items': {'$ref': '#/$defs/Id'}, 'maxItems': 100},
                        'notes': {'type': 'string', 'minLength': 0, 'maxLength': 4000},
                        'include_open_cases': {'type': 'boolean'}},
         'required': ['shift_id', 'summary'],
         'additionalProperties': False},
        result_schema=closed({"handoff": {"$ref": "#/$defs/V13Handoff"}}),
        accepted_result_schema=None,
        handler=shifts_analytics.handoffs_create,
        ready=_store_ready,
        admin=False,
        idempotency_required=True,
        expected_revision_required=False,
        aliases=(),
    ),
    V13Action(
        name='analytics.team.get',
        effect='read',
        params_schema=closed(
            {},
            {
                "window": {"type": "string", "pattern": "^[1-9][0-9]{0,3}[mhd]$"},
                "space_id": {"$ref": "#/$defs/Id"},
            },
        ),
        result_schema=closed(
            {
                "window": {"type": "string", "pattern": "^[1-9][0-9]{0,3}[mhd]$"},
                "analysts": {
                    "type": "array",
                    "items": {"$ref": "#/$defs/V13AnalystStats"},
                    "maxItems": 200,
                },
                "team": {"$ref": "#/$defs/V13AnalystStats"},
                "coverage": {"$ref": "#/$defs/Coverage"},
            }
        ),
        accepted_result_schema=None,
        handler=shifts_analytics.team_analytics,
        ready=_store_ready,
        admin=False,
        idempotency_required=False,
        expected_revision_required=False,
        aliases=(),
    ),
    V13Action(
        name='tools.rule_translate',
        effect='execute',
        params_schema={'type': 'object',
         'properties': {'mode': {'type': 'string', 'enum': ['translate', 'noise_advice', 'coverage_advice']},
                        'source_format': {'type': 'string', 'enum': ['nl', 'sigma', 'spl', 'kql']},
                        'target_format': {'type': 'string', 'enum': ['sigma', 'spl', 'kql']},
                        'text': {'type': 'string', 'minLength': 0, 'maxLength': 20000},
                        'space_id': {'$ref': '#/$defs/Id'}},
         'required': ['mode', 'text'],
         'additionalProperties': False},
        result_schema=closed({"job_id": {"$ref": "#/$defs/Id"}}),
        accepted_result_schema=closed(
            {
                "state": {"const": "accepted"},
                "operation_id": {"$ref": "#/$defs/Id"},
                "job_id": {"$ref": "#/$defs/Id"},
                "task_id": {"$ref": "#/$defs/Id"},
            }
        ),
        handler=shifts_analytics.rule_translate,
        ready=_jobs_ready,
        admin=False,
        idempotency_required=True,
        expected_revision_required=False,
        aliases=(),
    ),
)
