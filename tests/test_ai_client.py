# -*- coding: utf-8 -*-
"""
The OpenAI client is built lazily and its absence is reported precisely - see
get_client()/require_client() in src/functions/openai_api.py - and the
task -> model table and the one call helper, respond()/respond_json().

"Missing package" and "missing key" are fixed in different places, so each
must be named on its own; and because the client used to be an import-time
constant, a process that started without one could never recover. Neither
`openai` nor OPENAI_KEY is needed here: AsyncOpenAI and the key are swapped
for fakes.
"""

import asyncio
import json
from types import SimpleNamespace

import pytest
from pydantic import SecretStr

from src.functions import ai, openai_api


class _FakeAsyncOpenAI:
    instances = []

    def __init__(self, api_key):
        self.api_key = api_key
        type(self).instances.append(self)


@pytest.fixture
def fake_openai(monkeypatch):
    """`openai` installed, key configured, and no client built yet."""
    _FakeAsyncOpenAI.instances = []
    monkeypatch.setattr(openai_api, "AsyncOpenAI", _FakeAsyncOpenAI)
    monkeypatch.setattr(openai_api.settings, "openai_key", SecretStr("test-key"))
    monkeypatch.setattr(openai_api, "_client", None)
    return _FakeAsyncOpenAI


def test_reason_is_none_when_package_and_key_are_present(fake_openai):
    assert openai_api._client_unavailable_reason() is None


def test_reason_names_the_missing_package(fake_openai, monkeypatch):
    monkeypatch.setattr(openai_api, "AsyncOpenAI", None)

    reason = openai_api._client_unavailable_reason()

    assert "'openai' package is not installed" in reason
    assert "OPENAI_KEY" not in reason


@pytest.mark.parametrize("missing_key", [None, SecretStr("")], ids=["unset", "empty"])
def test_reason_names_the_missing_key(fake_openai, monkeypatch, missing_key):
    monkeypatch.setattr(openai_api.settings, "openai_key", missing_key)

    reason = openai_api._client_unavailable_reason()

    assert "OPENAI_KEY is not set" in reason
    assert "package" not in reason


def test_get_client_builds_once_with_the_configured_key(fake_openai):
    first = openai_api.get_client()
    second = openai_api.get_client()

    assert first is second
    assert len(fake_openai.instances) == 1
    assert first.api_key == "test-key"


def test_get_client_recovers_once_the_key_appears(fake_openai, monkeypatch):
    # The reason for building lazily: an unavailable client must not stick.
    monkeypatch.setattr(openai_api.settings, "openai_key", None)
    assert openai_api.get_client() is None
    assert fake_openai.instances == []

    monkeypatch.setattr(openai_api.settings, "openai_key", SecretStr("late-key"))

    assert openai_api.get_client().api_key == "late-key"


def test_require_client_returns_the_client_when_available(fake_openai):
    assert openai_api.require_client("anything") is openai_api.get_client()


def test_require_client_names_the_feature_and_the_reason(fake_openai, monkeypatch):
    monkeypatch.setattr(openai_api, "AsyncOpenAI", None)

    with pytest.raises(RuntimeError) as excinfo:
        openai_api.require_client("note analysis")

    assert "note analysis disabled" in str(excinfo.value)
    assert "'openai' package is not installed" in str(excinfo.value)


@pytest.mark.parametrize(
    "call,feature",
    [
        (lambda: ai.get_analysis(content="An entry."), "notes_analysis"),
        (lambda: ai.get_link_analysis("https://example.com/page"), "link_analysis"),
    ],
    ids=["get_analysis", "get_link_analysis"],
)
def test_ai_entry_points_raise_a_clear_error_without_a_client(
    fake_openai, monkeypatch, call, feature
):
    # Not an AttributeError from calling into `None`.
    monkeypatch.setattr(openai_api.settings, "openai_key", None)

    coroutine = call()
    with pytest.raises(RuntimeError, match=f"{feature}.*disabled.*OPENAI_KEY"):
        asyncio.run(coroutine)


def test_shape_about_content_coerces_bad_model_output():
    shaped = ai._shape_about_content(
        {
            "headline": "  Hello  ",
            "intro": "one paragraph as a string",
            "sections": [
                {"heading": "Kept", "paragraphs": ["p"], "highlights": "solo"},
                {"heading": "", "paragraphs": ["no heading"]},
                {"heading": "No body", "paragraphs": [], "highlights": []},
                "not a dict",
            ],
        }
    )
    assert shaped == {
        "headline": "Hello",
        "intro": ["one paragraph as a string"],
        "sections": [{"heading": "Kept", "paragraphs": ["p"], "highlights": ["solo"]}],
    }


def test_shape_about_content_handles_missing_keys():
    assert ai._shape_about_content({}) == {"headline": "", "intro": [], "sections": []}


def test_get_about_from_resume_sends_voice_and_focus(fake_openai, monkeypatch):
    sent = {}

    async def create(**kwargs):
        sent.update(kwargs)
        body = {"headline": "H", "intro": ["i"], "sections": []}
        return SimpleNamespace(output_text=json.dumps(body))

    client = SimpleNamespace(responses=SimpleNamespace(create=create))
    monkeypatch.setattr(openai_api, "require_client", lambda feature: client)

    result = asyncio.run(
        ai.get_about_from_resume("CV text", voice="third", focus="Python")
    )

    assert result == {"headline": "H", "intro": ["i"], "sections": []}
    developer, user = sent["input"]
    assert developer["role"] == "developer"
    assert "third person" in developer["content"]
    assert user["role"] == "user"
    assert "Python" in user["content"]
    assert sent["text"] == {"format": {"type": "json_object"}}
    assert sent["timeout"] == 120


# --- task -> model table and the call helper ---------------------------------


@pytest.fixture
def recorded_calls(monkeypatch):
    calls = []

    async def create(**kwargs):
        calls.append(kwargs)
        return SimpleNamespace(output_text=json.dumps({"ok": True}))

    client = SimpleNamespace(responses=SimpleNamespace(create=create))
    monkeypatch.setattr(openai_api, "require_client", lambda feature: client)
    return calls


def test_every_task_names_a_real_setting():
    for task in openai_api.TASKS.values():
        assert task.model_setting in openai_api.settings.model_fields
        if task.timeout_setting:
            assert task.timeout_setting in openai_api.settings.model_fields


def test_non_career_task_falls_back_to_openai_model(monkeypatch):
    monkeypatch.setattr(openai_api.settings, "openai_model", "default-model")
    monkeypatch.setattr(openai_api.settings, "notes_model", None)
    assert openai_api.model_for("notes_analysis") == "default-model"

    monkeypatch.setattr(openai_api.settings, "notes_model", "notes-only")
    assert openai_api.model_for("notes_analysis") == "notes-only"


def test_career_task_never_falls_back(monkeypatch):
    # An unset career model means that job never spends money.
    monkeypatch.setattr(openai_api.settings, "openai_model", "default-model")
    monkeypatch.setattr(openai_api.settings, "career_triage_model", None)
    assert openai_api.model_for("career_triage") is None


def test_career_timeout_comes_from_its_setting(monkeypatch):
    monkeypatch.setattr(openai_api.settings, "career_model_timeout_seconds", 90)
    assert openai_api.timeout_for("career_qualification") == 90


def test_respond_never_sends_temperature_and_never_stores(recorded_calls, monkeypatch):
    # Reasoning models reject any temperature but the default with a 400.
    monkeypatch.setattr(openai_api.settings, "notes_model", "gpt-6-luna")
    asyncio.run(
        openai_api.respond_json("notes_analysis", instructions="JSON", input="x")
    )

    (call,) = recorded_calls
    assert "temperature" not in call
    assert call["store"] is False
    assert call["model"] == "gpt-6-luna"
    assert call["timeout"] == 60


def test_json_mode_puts_the_instructions_in_the_input_messages(recorded_calls):
    # JSON mode 400s unless "json" is in the input messages; text in the
    # `instructions` parameter doesn't count.
    asyncio.run(
        openai_api.respond_json(
            "notes_analysis", instructions="Reply in JSON.", input="note"
        )
    )

    (call,) = recorded_calls
    assert "instructions" not in call
    assert call["input"] == [
        {"role": "developer", "content": "Reply in JSON."},
        {"role": "user", "content": "note"},
    ]


def test_schema_mode_keeps_the_instructions_parameter(recorded_calls):
    schema = {"type": "json_schema", "name": "x", "schema": {"type": "object"}}
    asyncio.run(
        openai_api.respond_json(
            "notes_analysis", instructions="i", input="x", text_format=schema
        )
    )

    (call,) = recorded_calls
    assert call["instructions"] == "i"
    assert call["input"] == "x"


def test_respond_model_argument_overrides_the_setting(recorded_calls):
    asyncio.run(
        openai_api.respond(
            "career_qualification", model="priced-model", instructions="i", input="x"
        )
    )
    assert recorded_calls[0]["model"] == "priced-model"


def test_respond_refuses_a_task_without_a_model(recorded_calls, monkeypatch):
    monkeypatch.setattr(openai_api.settings, "career_extraction_model", None)
    with pytest.raises(RuntimeError, match="career_extraction.*no model"):
        asyncio.run(
            openai_api.respond("career_extraction", instructions="i", input="x")
        )
    assert recorded_calls == []


def test_respond_json_returns_empty_dict_for_non_object_json(monkeypatch):
    async def create(**kwargs):
        return SimpleNamespace(output_text="[1, 2]")

    client = SimpleNamespace(responses=SimpleNamespace(create=create))
    monkeypatch.setattr(openai_api, "require_client", lambda feature: client)
    result = asyncio.run(
        openai_api.respond_json("link_analysis", instructions="JSON", input="x")
    )
    assert result == {}
