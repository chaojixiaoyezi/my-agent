"""W7 工作区拉取投影的静态合同；身份、路径与副作用仍由原领域核验。"""
from __future__ import annotations

from ..business_spaces import gap158_w7_fs_watch as fs_watch
from ..business_spaces import gap158_w7_scm as scm
from ..plugin_host.schemas import closed, integer, text
from .business_api_v13_contracts import V13Action, closed_with_required, v13_identifier_schema

V13_COLLECTIONS = {}

V13_DEFS = {
    "FsEntry": closed({
        "path": {
            "type": "string",
            "minLength": 1,
            "maxLength": 4096,
            "x-path-rule": "workspace-relative POSIX path; reject absolute, '..' segments, NUL, leading '-', and any resolved target outside the confined root (symlinks resolved before the check)",
        },
        "kind": {"type": "string", "enum": ["file", "dir", "symlink", "other"]},
        "size": {"type": "integer", "minimum": 0},
        "mtime_ns": {"type": "integer", "minimum": 0},
    }),
    "FsSnapshot": closed({
        "entries": {"type": "array", "items": {"$ref": "#/$defs/FsEntry"}, "maxItems": 5000},
        "truncated": {"type": "boolean"},
    }),
    "FsChange": closed(
        {
            "op": {"type": "string", "enum": ["created", "modified", "deleted"]},
            "path": {
                "type": "string",
                "minLength": 1,
                "maxLength": 4096,
                "x-path-rule": "workspace-relative POSIX path; reject absolute, '..' segments, NUL, leading '-', and any resolved target outside the confined root (symlinks resolved before the check)",
            },
            "kind": {"type": "string", "enum": ["file", "dir", "symlink", "other"]},
        },
        {"size": {"type": "integer", "minimum": 0}, "mtime_ns": {"type": "integer", "minimum": 0}},
    ),
    "FsSearchMatch": closed({
        "path": {
            "type": "string",
            "minLength": 1,
            "maxLength": 4096,
            "x-path-rule": "workspace-relative POSIX path; reject absolute, '..' segments, NUL, leading '-', and any resolved target outside the confined root (symlinks resolved before the check)",
        },
        "line": {"type": "integer", "minimum": 0},
        "preview": text(512),
    }),
    "FsEvent": closed(
        {
            "seq": {"type": "integer", "minimum": 0},
            "kind": {"type": "string", "enum": ["snapshot", "delta", "search_match", "overflow"]},
            "epoch": {"type": "integer", "minimum": 0},
        },
        {
            "changes": {"type": "array", "items": {"$ref": "#/$defs/FsChange"}, "maxItems": 500},
            "match": {"$ref": "#/$defs/FsSearchMatch"},
            "search_id": text(128),
            "reason": text(64),
        },
    ),
    "ScmFile": closed(
        {
            "path": {
                "type": "string",
                "minLength": 1,
                "maxLength": 4096,
                "x-path-rule": "workspace-relative POSIX path; reject absolute, '..' segments, NUL, leading '-', and any resolved target outside the confined root (symlinks resolved before the check)",
            },
            "status": text(8, minimum=1),
        },
        {"orig_path": text(4096)},
    ),
    "ScmCommit": closed(
        {"sha": text(64, minimum=1), "subject": text(500)},
        {
            "author": text(256),
            "at": {"type": "number", "minimum": 0, "description": "unix epoch seconds"},
        },
    ),
    "ScmRepository": closed_with_required(
        {
            "repo_root": {
                "type": "string",
                "minLength": 1,
                "maxLength": 4096,
                "x-path-rule": "workspace-relative POSIX path; reject absolute, '..' segments, NUL, leading '-', and any resolved target outside the confined root (symlinks resolved before the check)",
            },
            "branch": text(256),
            "head": text(64),
            "upstream": text(256),
            "ahead": {"type": "integer", "minimum": 0},
            "behind": {"type": "integer", "minimum": 0},
            "working": {"type": "array", "items": {"$ref": "#/$defs/ScmFile"}, "maxItems": 2000},
            "staged": {"type": "array", "items": {"$ref": "#/$defs/ScmFile"}, "maxItems": 2000},
            "committed": {"type": "array", "items": {"$ref": "#/$defs/ScmCommit"}, "maxItems": 50},
            "truncated": {"type": "boolean"},
        },
        ["repo_root", "working", "staged", "committed", "truncated"],
    ),
    "ScmEvent": closed(
        {
            "seq": {"type": "integer", "minimum": 0},
            "kind": {"type": "string", "enum": ["repositoriesChanged", "overflow"]},
            "repo_seq": {"type": "integer", "minimum": 0},
        },
        {"repository": {"$ref": "#/$defs/ScmRepository"}},
    ),
    "ScmPathFailure": closed({"path": text(4096), "code": text(64, minimum=1)}),
}

V13_ACTIONS = (
    V13Action('fs_watch.subscribe', 'control',
        closed(
            {
                "root": {
                    "type": "string",
                    "minLength": 1,
                    "maxLength": 4096,
                    "x-path-rule": "workspace-relative POSIX path; reject absolute, '..' segments, NUL, leading '-', and any resolved target outside the confined root (symlinks resolved before the check)",
                }
            },
            {
                "recursive": {"type": "boolean"},
                "max_depth": integer(8),
                "include_globs": {"type": "array", "items": text(256, minimum=1), "maxItems": 16},
                "exclude_globs": {"type": "array", "items": text(256, minimum=1), "maxItems": 16},
            },
        ),
        closed({
            "subscription_id": v13_identifier_schema(),
            "epoch": {"type": "integer", "minimum": 0},
            "seq": {"type": "integer", "minimum": 0},
            "snapshot": {"$ref": "#/$defs/FsSnapshot"},
        }),
        fs_watch.subscribe, idempotency_required=True),
    V13Action('fs_watch.events', 'read',
        closed(
            {"subscription_id": v13_identifier_schema(), "after_seq": {"type": "integer", "minimum": 0}},
            {"limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 50}},
        ),
        closed({
            "subscription_id": v13_identifier_schema(),
            "epoch": {"type": "integer", "minimum": 0},
            "events": {"type": "array", "items": {"$ref": "#/$defs/FsEvent"}, "maxItems": 100},
            "next_seq": {"type": "integer", "minimum": 0},
            "overflow": {"type": "boolean"},
        }),
        fs_watch.events, idempotency_required=False),
    V13Action('fs_watch.remount', 'control',
        closed({"subscription_id": v13_identifier_schema()}),
        closed({
            "subscription_id": v13_identifier_schema(),
            "epoch": {"type": "integer", "minimum": 0},
            "seq": {"type": "integer", "minimum": 0},
            "snapshot": {"$ref": "#/$defs/FsSnapshot"},
        }),
        fs_watch.remount, idempotency_required=True),
    V13Action('fs_watch.unsubscribe', 'control',
        closed({"subscription_id": v13_identifier_schema()}),
        closed({"removed": {"type": "boolean"}}),
        fs_watch.unsubscribe, idempotency_required=True),
    V13Action('fs_watch.search', 'execute',
        closed(
            {"subscription_id": v13_identifier_schema(), "query": text(256, minimum=1)},
            {"glob": text(256), "max_results": integer(500, minimum=1)},
        ),
        closed({
            "search_id": v13_identifier_schema(),
            "state": {"type": "string", "enum": ["running", "completed", "cancelled"]},
        }),
        fs_watch.search, idempotency_required=True),
    V13Action('fs_watch.search_cancel', 'control',
        closed({"search_id": v13_identifier_schema()}),
        closed({
            "search_id": v13_identifier_schema(),
            "state": {"type": "string", "enum": ["running", "completed", "cancelled"]},
        }),
        fs_watch.search_cancel, idempotency_required=True),
    V13Action('scm.subscribe', 'control',
        closed({
            "repo_root": {
                "type": "string",
                "minLength": 1,
                "maxLength": 4096,
                "x-path-rule": "workspace-relative POSIX path; reject absolute, '..' segments, NUL, leading '-', and any resolved target outside the confined root (symlinks resolved before the check)",
            }
        }),
        closed({
            "subscription_id": v13_identifier_schema(),
            "repo_seq": {"type": "integer", "minimum": 0},
            "repository": {"$ref": "#/$defs/ScmRepository"},
        }),
        scm.subscribe, idempotency_required=True),
    V13Action('scm.events', 'read',
        closed(
            {"subscription_id": v13_identifier_schema(), "after_seq": {"type": "integer", "minimum": 0}},
            {"limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 50}},
        ),
        closed({
            "events": {"type": "array", "items": {"$ref": "#/$defs/ScmEvent"}, "maxItems": 100},
            "next_seq": {"type": "integer", "minimum": 0},
            "overflow": {"type": "boolean"},
        }),
        scm.events, idempotency_required=False),
    V13Action('scm.unsubscribe', 'control',
        closed({"subscription_id": v13_identifier_schema()}),
        closed({"removed": {"type": "boolean"}}),
        scm.unsubscribe, idempotency_required=True),
    V13Action('scm.stage', 'execute',
        closed({
            "subscription_id": v13_identifier_schema(),
            "paths": {
                "type": "array",
                "items": {
                    "type": "string",
                    "minLength": 1,
                    "maxLength": 4096,
                    "x-path-rule": "workspace-relative POSIX path; reject absolute, '..' segments, NUL, leading '-', and any resolved target outside the confined root (symlinks resolved before the check)",
                },
                "maxItems": 200,
            },
        }),
        closed({
            "succeeded": {
                "type": "array",
                "items": {
                    "type": "string",
                    "minLength": 1,
                    "maxLength": 4096,
                    "x-path-rule": "workspace-relative POSIX path; reject absolute, '..' segments, NUL, leading '-', and any resolved target outside the confined root (symlinks resolved before the check)",
                },
                "maxItems": 200,
            },
            "failed": {"type": "array", "items": {"$ref": "#/$defs/ScmPathFailure"}, "maxItems": 200},
            "repo_seq": {"type": "integer", "minimum": 0},
        }),
        scm.stage, idempotency_required=True),
    V13Action('scm.unstage', 'execute',
        closed({
            "subscription_id": v13_identifier_schema(),
            "paths": {
                "type": "array",
                "items": {
                    "type": "string",
                    "minLength": 1,
                    "maxLength": 4096,
                    "x-path-rule": "workspace-relative POSIX path; reject absolute, '..' segments, NUL, leading '-', and any resolved target outside the confined root (symlinks resolved before the check)",
                },
                "maxItems": 200,
            },
        }),
        closed({
            "succeeded": {
                "type": "array",
                "items": {
                    "type": "string",
                    "minLength": 1,
                    "maxLength": 4096,
                    "x-path-rule": "workspace-relative POSIX path; reject absolute, '..' segments, NUL, leading '-', and any resolved target outside the confined root (symlinks resolved before the check)",
                },
                "maxItems": 200,
            },
            "failed": {"type": "array", "items": {"$ref": "#/$defs/ScmPathFailure"}, "maxItems": 200},
            "repo_seq": {"type": "integer", "minimum": 0},
        }),
        scm.unstage, idempotency_required=True),
    V13Action('scm.discard', 'execute',
        closed({
            "subscription_id": v13_identifier_schema(),
            "paths": {
                "type": "array",
                "items": {
                    "type": "string",
                    "minLength": 1,
                    "maxLength": 4096,
                    "x-path-rule": "workspace-relative POSIX path; reject absolute, '..' segments, NUL, leading '-', and any resolved target outside the confined root (symlinks resolved before the check)",
                },
                "maxItems": 200,
            },
            "expected_repo_seq": {"type": "integer", "minimum": 0},
        }),
        closed({
            "succeeded": {
                "type": "array",
                "items": {
                    "type": "string",
                    "minLength": 1,
                    "maxLength": 4096,
                    "x-path-rule": "workspace-relative POSIX path; reject absolute, '..' segments, NUL, leading '-', and any resolved target outside the confined root (symlinks resolved before the check)",
                },
                "maxItems": 200,
            },
            "failed": {"type": "array", "items": {"$ref": "#/$defs/ScmPathFailure"}, "maxItems": 200},
            "repo_seq": {"type": "integer", "minimum": 0},
        }),
        scm.discard, idempotency_required=True),
)
