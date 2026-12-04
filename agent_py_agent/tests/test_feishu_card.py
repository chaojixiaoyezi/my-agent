"""飞书 SOUL 确认卡片单测:卡片 JSON 构造、lark 回调对象归一化、以及核心回调逻辑 apply_card_action
(confirm→写进 owner 的 SOUL.md;decline/找不到→不写;重复 confirm→只写一次)。
真机没法测真人点按钮(护栏禁止给真实用户发消息),所以回调逻辑靠模拟 card.action payload 的单测覆盖。"""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.adapter.feishu_card import (
    apply_card_action,
    build_persona_confirm_card,
    extract_card_action,
    extract_webhook_card_action,
)
from agent_py_agent.agent.capability import persona_pending
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity, resolve_owner_home

# --------------------------------------------------------------------------- 卡片 JSON 构造


def test_build_card_has_two_buttons_carrying_token_and_choice():
    card = build_persona_confirm_card("tok123", "soul", "语气偏活泼")
    assert card["header"]["title"]["content"] == "确认写入长期设定"
    # 一句话说明里带内容与目标标签
    div_text = card["elements"][0]["text"]["content"]
    assert "语气偏活泼" in div_text and "SOUL" in div_text
    actions = card["elements"][1]["actions"]
    assert len(actions) == 3
    values = {a["value"]["choice"]: a["value"]["token"] for a in actions}
    assert values == {
        "confirm": "tok123",
        "decline": "tok123",
        "cancel": "tok123",
    }  # 两按钮 action.value 都带同一 token


# --------------------------------------------------------------------------- lark 回调归一化


def _fake_action(value, open_id="ou_clicker", form_value=None):
    action = SimpleNamespace(tag="button", value=value)
    if form_value is not None:
        action.form_value = form_value
    return SimpleNamespace(
        event=SimpleNamespace(
            action=action,
            operator=SimpleNamespace(open_id=open_id),
        )
    )


def test_extract_card_action_from_dict_value():
    norm = extract_card_action(_fake_action({"token": "t1", "choice": "confirm"}, open_id="ou_9"))
    assert norm == {
        "value": {"token": "t1", "choice": "confirm"},
        "operator_open_id": "ou_9",
        "form_value": {},
    }


def test_extract_card_action_form_value():
    # 密码卡是表单提交:form_value 里带输入框值(密码走这,不进聊天)。
    norm = extract_card_action(
        _fake_action({"session_lock_action": "pwd_unlock"}, form_value={"pwd": "Abcd1234"})
    )
    assert norm is not None and norm["form_value"] == {"pwd": "Abcd1234"}


def test_extract_card_action_from_json_string_value():
    # 某些 SDK 版本 action.value 是 JSON 串:也要能解析
    norm = extract_card_action(_fake_action('{"token": "t2", "choice": "decline"}'))
    assert norm is not None and norm["value"] == {"token": "t2", "choice": "decline"}


def test_extract_card_action_invalid_returns_none():
    assert extract_card_action(SimpleNamespace(event=None)) is None
    assert extract_card_action(SimpleNamespace()) is None
    assert extract_card_action(_fake_action("not-json")) is None
    assert extract_card_action(_fake_action(123)) is None  # value 非 dict/串


def test_extract_webhook_card_action_supports_v2_payload():
    norm = extract_webhook_card_action(
        {
            "event": {
                "operator": {"operator_id": {"open_id": "ou_webhook"}},
                "action": {
                    "value": {"session_lock_action": "pwd_set", "user_id": "ou_webhook"},
                    "form_value": {"pwd": "Abcd1234"},
                },
            }
        }
    )
    assert norm == {
        "value": {"session_lock_action": "pwd_set", "user_id": "ou_webhook"},
        "operator_open_id": "ou_webhook",
        "form_value": {"pwd": "Abcd1234"},
    }


# --------------------------------------------------------------------------- 核心回调逻辑


def _pending(root, target="soul", content="语气偏活泼", owner_id="ou_owner"):
    return persona_pending.add(root, ("feishu", "user", owner_id), target, content)


def _owner_soul(root, owner_id="ou_owner"):
    return resolve_owner_home(root, OwnerIdentity.provider_user("feishu", owner_id)).soul_md


def test_confirm_appends_to_owner_soul(tmp_path):
    token = _pending(tmp_path, target="soul", content="语气偏活泼")
    result = apply_card_action({"token": token, "choice": "confirm"}, tmp_path, "ou_owner")
    assert result["wrote"] is True and result["owner_id"] == "ou_owner"
    soul = _owner_soul(tmp_path)
    assert soul.exists() and "语气偏活泼" in soul.read_text(encoding="utf-8")
    # 记录已消费,pop 不再存在
    assert persona_pending.load(tmp_path, token) is None


def test_agents_cannot_enter_obsolete_confirmation_queue(tmp_path):
    with pytest.raises(ValueError, match="only SOUL"):
        _pending(tmp_path, target="agents", content="产物用 HTML")


def test_decline_does_not_write(tmp_path):
    token = _pending(tmp_path, target="soul", content="别写我")
    result = apply_card_action({"token": token, "choice": "decline"}, tmp_path, "ou_owner")
    assert result["wrote"] is False and "取消" in result["reply_text"]
    # SOUL 文件没被创建/没这句
    soul = _owner_soul(tmp_path)
    assert (not soul.exists()) or "别写我" not in soul.read_text(encoding="utf-8")
    assert persona_pending.load(tmp_path, token) is None  # decline 也丢弃了待确认记录


def test_token_not_found_no_write(tmp_path):
    result = apply_card_action(
        {"token": "deadbeefdeadbeef", "choice": "confirm"}, tmp_path, "ou_owner"
    )
    assert result["wrote"] is False and "失效" in result["reply_text"]


def test_repeated_confirm_writes_only_once(tmp_path):
    token = _pending(tmp_path, target="soul", content="只写一次")
    first = apply_card_action({"token": token, "choice": "confirm"}, tmp_path, "ou_owner")
    second = apply_card_action({"token": token, "choice": "confirm"}, tmp_path, "ou_owner")
    assert first["wrote"] is True and second["wrote"] is False
    assert second == {**first, "wrote": False}
    assert _owner_soul(tmp_path).read_text(encoding="utf-8").count("只写一次") == 1


def test_confirmation_of_existing_setting_records_no_new_write(tmp_path):
    owner = "ou_owner"
    content = "已经存在的设定"
    first = {"token": _pending(tmp_path, content=content), "choice": "confirm"}
    second = {"token": _pending(tmp_path, content=content), "choice": "confirm"}
    assert apply_card_action(first, tmp_path, owner)["wrote"] is True
    receipt = apply_card_action(second, tmp_path, owner)
    assert receipt["wrote"] is False and receipt["effect_outcome"] == "not_started"
    assert "本次没有改动" in receipt["reply_text"]
    assert apply_card_action(second, tmp_path, owner) == receipt
    assert [row["version"] for row in _persona_repo(tmp_path).history("soul")] == [0, 1]


def _persona_repo(root):
    from agent_py_agent.agent.capability.persona_repository import PersonaRepository

    return PersonaRepository.from_owner_result(resolve_owner_home(root, OwnerIdentity.provider_user("feishu", "ou_owner")))


def _persona_confirmation_record(root, token):
    return json.loads((root / "pending_persona" / f"{token}.json").read_bytes())


def test_confirmation_retries_original_claim_after_mutation_failure(tmp_path, monkeypatch):
    from agent_py_agent.agent.capability.persona_repository import PersonaRepository

    token = _pending(tmp_path, content="可恢复的设定")
    value = {"token": token, "choice": "confirm"}

    def fail_before_mutating(self, request, *, fence):
        stored = _persona_confirmation_record(tmp_path, token)
        assert stored["status"] == "claimed"
        assert stored["expected_sha256"] == request.expected_sha256
        assert stored["expected_revision"] == fence.expected_revision == 0
        raise OSError("injected failure before persona mutation")

    with monkeypatch.context() as patch:
        patch.setattr(PersonaRepository, "mutate", fail_before_mutating)
        assert apply_card_action(value, tmp_path, "ou_owner")["status"] == "retryable"
    assert not _owner_soul(tmp_path).exists()
    claimed = _persona_confirmation_record(tmp_path, token)
    done = apply_card_action(value, tmp_path, "ou_owner")
    assert done["wrote"] and done["effect_outcome"] == "committed"
    assert done["clicked_by"] == claimed["clicked_by"]
    assert _persona_confirmation_record(tmp_path, token)["receipt"] == done


def test_confirmation_recovers_ledger_commit_after_later_persona_write(tmp_path, monkeypatch):
    from agent_py_agent.agent.capability.persona_repository import PersonaMutationRequest

    token = _pending(tmp_path, content="原卡已提交")
    value = {"token": token, "choice": "confirm"}

    def fail_finishing(self, receipt):
        assert receipt["effect_outcome"] == "committed"
        raise OSError("injected failure saving final card receipt")

    with monkeypatch.context() as patch:
        patch.setattr(persona_pending.PersonaConfirmation, "complete", fail_finishing)
        assert apply_card_action(value, tmp_path, "ou_owner")["effect_outcome"] == "unknown"

    claimed = _persona_confirmation_record(tmp_path, token)
    repository = _persona_repo(tmp_path)
    assert claimed["status"] == "claimed"
    assert [row["version"] for row in repository.history("soul")] == [0, 1]
    repository.mutate(PersonaMutationRequest("soul", "add", content="后续独立修改", confirmed=True))

    foreign = apply_card_action(value, tmp_path, "ou_other")
    assert foreign["wrote"] is False and "发起人" in foreign["reply_text"]
    assert "原卡已提交" not in foreign["reply_text"]
    resumed = apply_card_action(value, tmp_path, "ou_owner")
    assert resumed["status"] == "completed" and resumed["effect_outcome"] == "committed"
    assert resumed["wrote"] is False and resumed["clicked_by"] == claimed["clicked_by"]
    assert [row["version"] for row in repository.history("soul")] == [0, 1, 2]
    assert _owner_soul(tmp_path).read_text(encoding="utf-8").count("原卡已提交") == 1
    assert apply_card_action(value, tmp_path, "ou_owner") == resumed


def test_confirmation_without_ledger_witness_retains_unknown_body_change(tmp_path, monkeypatch):
    from agent_py_agent.agent.capability.persona_repository import PersonaRepository

    token = _pending(tmp_path, content="正文先写入")
    value = {"token": token, "choice": "confirm"}

    def interrupt_after_body(self, request, *, fence):
        self.path_for("soul").write_text("- 正文先写入\n", encoding="utf-8")
        raise OSError("injected interruption before the version ledger")

    with monkeypatch.context() as patch:
        patch.setattr(PersonaRepository, "mutate", interrupt_after_body)
        assert apply_card_action(value, tmp_path, "ou_owner")["effect_outcome"] == "unknown"
    assert not _persona_repo(tmp_path).history("soul")
    resumed = apply_card_action(value, tmp_path, "ou_owner")
    assert resumed["effect_outcome"] == "unknown" and resumed["status"] == "retryable"
    assert resumed["error_code"] == "FEISHU_PERSONA_CONFIRMATION_UNSETTLED"
    assert _persona_confirmation_record(tmp_path, token)["status"] == "claimed"
    assert not _persona_repo(tmp_path).history("soul")


def test_confirmation_settles_claim_when_another_operation_committed_first(tmp_path, monkeypatch):
    from agent_py_agent.agent.capability.persona_repository import (
        PersonaMutationRequest,
        PersonaRepository,
    )

    token = _pending(tmp_path, content="尚未提交的提案")
    value = {"token": token, "choice": "confirm"}

    def fail_before_mutating(self, request, *, fence):
        raise OSError("injected failure before persona mutation")

    with monkeypatch.context() as patch:
        patch.setattr(PersonaRepository, "mutate", fail_before_mutating)
        assert apply_card_action(value, tmp_path, "ou_owner")["status"] == "retryable"

    repository = _persona_repo(tmp_path)
    repository.mutate(PersonaMutationRequest("soul", "add", content="后来先成功的写入", confirmed=True))
    result = apply_card_action(value, tmp_path, "ou_owner")
    assert result["effect_outcome"] == "not_started" and result["error_code"] == "PERSONA_VERSION_CONFLICT"
    assert _persona_confirmation_record(tmp_path, token)["receipt"] == result
    assert [row["version"] for row in repository.history("soul")] == [0, 1]


def test_confirmation_refuses_a_stale_revision_even_when_body_hash_matches(tmp_path):
    from agent_py_agent.agent.capability.persona_repository import PersonaMutationRequest

    repository = _persona_repo(tmp_path)
    repository.mutate(PersonaMutationRequest("soul", "add", content="原设定", confirmed=True))
    original_sha, revision = repository.mutation_revision("soul")
    token = persona_pending.add(
        tmp_path, ("feishu", "user", "ou_owner"), "soul", "陈旧提案",
        expected_sha256=original_sha, expected_revision=revision,
    )
    repository.mutate(PersonaMutationRequest("soul", "add", content="中间版本", confirmed=True))
    repository.mutate(PersonaMutationRequest("soul", "rollback", confirmed=True, rollback_version=revision))
    assert repository.current_sha256("soul") == original_sha
    stale = apply_card_action({"token": token, "choice": "confirm"}, tmp_path, "ou_owner")
    assert stale["status"] == "conflict" and stale["effect_outcome"] == "not_started"
    assert _persona_confirmation_record(tmp_path, token)["receipt"] == stale
    assert "陈旧提案" not in _owner_soul(tmp_path).read_text(encoding="utf-8")


def test_confirm_remove_uses_bound_entry_id_not_free_text(tmp_path):
    soul = _owner_soul(tmp_path)
    soul.parent.mkdir(parents=True, exist_ok=True)
    soul.write_text("# SOUL\n- 旧语气\n", encoding="utf-8")
    from agent_py_agent.agent.capability.persona_repository import persona_entry_id

    entry_id = persona_entry_id("soul", "旧语气")
    token = persona_pending.add(
        tmp_path,
        ("feishu", "user", "ou_owner"),
        "soul",
        "",
        action="remove",
        entry_id=entry_id,
    )

    result = apply_card_action({"token": token, "choice": "confirm"}, tmp_path, "ou_owner")

    assert result["wrote"] is True
    assert "旧语气" not in soul.read_text(encoding="utf-8")


def test_confirm_refuses_stale_persona_snapshot(tmp_path):
    from agent_py_agent.agent.capability.persona_repository import PersonaRepository

    soul = _owner_soul(tmp_path)
    soul.parent.mkdir(parents=True, exist_ok=True)
    soul.write_text("# SOUL\n", encoding="utf-8")
    repository = PersonaRepository(
        owner_home=soul.parent,
        soul_path=soul,
        user_path=soul.parent / "USER.md",
        agents_path=soul.parent / "AGENTS.md",
    )
    token = persona_pending.add(
        tmp_path,
        ("feishu", "user", "ou_owner"),
        "soul",
        "语气偏活泼",
        expected_sha256=repository.current_sha256("soul"),
    )
    soul.write_text("# SOUL\n- 用户稍后做出的修改\n", encoding="utf-8")

    result = apply_card_action({"token": token, "choice": "confirm"}, tmp_path, "ou_owner")

    assert result["wrote"] is False
    assert soul.read_text(encoding="utf-8") == "# SOUL\n- 用户稍后做出的修改\n"
    assert persona_pending.load(tmp_path, token) is None


def test_missing_token_in_value(tmp_path):
    assert apply_card_action({}, tmp_path)["wrote"] is False
    assert apply_card_action({"choice": "confirm"}, tmp_path)["wrote"] is False


def test_non_owner_cannot_consume_or_confirm_pending_persona(tmp_path):
    token = _pending(tmp_path, target="soul", content="只允许本人确认")
    result = apply_card_action({"token": token, "choice": "confirm"}, tmp_path, "ou_other")
    assert result["wrote"] is False and "发起人" in result["reply_text"]
    assert persona_pending.load(tmp_path, token) is not None
    assert not _owner_soul(tmp_path).exists()
