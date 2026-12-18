# -*- coding: utf-8 -*-
"""
The one place the app talks to OpenAI: the shared client, which model each
AI task uses, and the call itself.

Every feature (Notes, Links, About, Career, and future modules) names a
task from TASKS and calls `respond()` / `respond_json()`. To add a task,
add a row to TASKS (and its setting in settings.py); to change a model,
change that setting. Nothing outside this module builds a client or
passes model-specific parameters.

All calls use the Responses API with store=False and never send
`temperature`: reasoning models (gpt-5-nano, gpt-6-*) reject anything but
the default with a 400, and a per-model allowlist of which models accept
it broke the Notes AI every time the model changed.
"""

import json
from dataclasses import dataclass
from typing import Any, Optional

from loguru import logger

from ..settings import settings

try:
    from openai import AsyncOpenAI
except ImportError:
    AsyncOpenAI = None


@dataclass(frozen=True)
class AiTask:
    """
    One kind of model call.

    model_setting: the settings field naming its model.
    falls_back: when that setting is unset, use OPENAI_MODEL. Career tasks
        don't: an unset career model means that job never spends money.
    timeout_seconds / timeout_setting: per-call timeout; a setting, when
        named, wins so the career worker's lease limit stays configurable.
    """

    name: str
    model_setting: str
    falls_back: bool
    timeout_seconds: float = 60
    timeout_setting: Optional[str] = None


TASKS: dict[str, AiTask] = {
    task.name: task
    for task in (
        AiTask("notes_analysis", "notes_model", falls_back=True),
        AiTask("link_analysis", "links_model", falls_back=True),
        # A whole page is a long generation; reasoning models take 30s+.
        AiTask("about_draft", "about_model", falls_back=True, timeout_seconds=120),
        AiTask(
            "career_qualification",
            "career_qualification_model",
            falls_back=False,
            timeout_setting="career_model_timeout_seconds",
        ),
        AiTask(
            "career_extraction",
            "career_extraction_model",
            falls_back=False,
            timeout_setting="career_model_timeout_seconds",
        ),
        AiTask(
            "career_triage",
            "career_triage_model",
            falls_back=False,
            timeout_setting="career_model_timeout_seconds",
        ),
        AiTask(
            "career_discovery",
            "career_discovery_model",
            falls_back=False,
            timeout_setting="career_model_timeout_seconds",
        ),
        AiTask(
            "career_gap_grouping",
            "career_gap_model",
            falls_back=False,
            timeout_setting="career_model_timeout_seconds",
        ),
        AiTask(
            "career_gap_coaching",
            "career_gap_coach_model",
            falls_back=False,
            timeout_setting="career_model_timeout_seconds",
        ),
    )
}


def model_for(task: str) -> Optional[str]:
    """The model configured for a task, or None when it has none."""
    spec = TASKS[task]
    model = getattr(settings, spec.model_setting)
    if not model and spec.falls_back:
        model = settings.openai_model
    return model or None


def timeout_for(task: str) -> float:
    spec = TASKS[task]
    if spec.timeout_setting:
        return float(getattr(settings, spec.timeout_setting))
    return spec.timeout_seconds


def _client_unavailable_reason() -> Optional[str]:
    """
    Returns why no OpenAI client can be built, or None if one can.

    The two preconditions fail for completely different reasons (a missing
    package vs. a missing setting) and are fixed in completely different
    places, so they're reported separately - a combined "not installed or
    not configured" message sends you looking in the wrong place.
    """
    if AsyncOpenAI is None:
        return (
            "the 'openai' package is not installed (it is pinned in "
            "requirements/prd.txt - see the optional-dependency pattern in "
            "CLAUDE.md)"
        )
    if not settings.openai_key:
        return "OPENAI_KEY is not set in the environment/.env"
    return None


_client = None


def get_client():
    """
    Returns the shared AsyncOpenAI client, building it on first use.

    Built lazily rather than at import time: a process that imported this
    module before `openai` was installed used to report "AI disabled" for
    its whole lifetime even once the package was present. Settings are
    still read once per process, so changing OPENAI_KEY in .env does
    require a restart (uvicorn's --reload watches .py files, not .env).
    """
    global _client
    if _client is None and _client_unavailable_reason() is None:
        _client = AsyncOpenAI(api_key=settings.openai_key.get_secret_value())
    return _client


def require_client(feature: str):
    """
    Returns a usable client or raises with the specific reason it can't.

    `feature` names the caller's capability so the log says what was lost.
    """
    client = get_client()
    if client is None:
        raise RuntimeError(f"{feature} disabled - {_client_unavailable_reason()}")
    return client


_startup_reason = _client_unavailable_reason()
if _startup_reason is not None:
    logger.warning(f"OpenAI client unavailable at import - {_startup_reason}")


async def respond(
    task: str,
    *,
    instructions: str,
    input: str,
    model: Optional[str] = None,
    text_format: Optional[dict] = None,
    **options: Any,
) -> Any:
    """
    One Responses API call for `task`; returns the raw response.

    `model` overrides the task's configured model (career passes the one
    its spend reservation was priced for). `text_format` is the Responses
    API `text.format` object. `options` passes through call-specific
    parameters such as max_output_tokens, tools or max_tool_calls.
    Raises RuntimeError when the task has no model or no client, and
    openai errors as they come.
    """
    model = model or model_for(task)
    if not model:
        raise RuntimeError(f"{task} disabled - no model is configured for it")
    client = require_client(task)
    if text_format is not None:
        options["text"] = {"format": text_format}
    if text_format is not None and text_format.get("type") == "json_object":
        # JSON mode demands the word "json" in the *input* messages; the
        # `instructions` parameter doesn't count (400 "Response input
        # messages must contain the word 'json'"), so send them as a
        # developer message there instead.
        options["input"] = [
            {"role": "developer", "content": instructions},
            {"role": "user", "content": input},
        ]
    else:
        options["instructions"] = instructions
        options["input"] = input
    return await client.responses.create(
        model=model,
        store=False,
        timeout=timeout_for(task),
        **options,
    )


JSON_OBJECT = {"type": "json_object"}


async def respond_json(
    task: str,
    *,
    instructions: str,
    input: str,
    text_format: dict = JSON_OBJECT,
    **options: Any,
) -> dict:
    """
    respond() in JSON mode, parsed. Returns {} when the model's JSON is
    not an object; raises json.JSONDecodeError when it isn't JSON at all
    (e.g. cut off at the output limit). JSON mode needs the word "JSON"
    in the instructions.
    """
    response = await respond(
        task,
        instructions=instructions,
        input=input,
        text_format=text_format,
        **options,
    )
    parsed = json.loads(getattr(response, "output_text", "") or "{}")
    return parsed if isinstance(parsed, dict) else {}
