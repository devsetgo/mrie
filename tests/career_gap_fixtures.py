# -*- coding: utf-8 -*-
"""
Fixtures shared by the fit-gap tests (tests/test_career_gap*.py): a
stand-in qualification model whose gaps each test sets per job title, and
a logged-in client with the career module, AI and an approved profile and
policy. Loaded for every test module by pytest_plugins in tests/conftest.py,
the only place pytest wants it.
"""

import pytest

from src.functions.career import work_queue
from src.functions.career.qualification import ModelAnswer
from src.functions.career.qualification_schema import QualificationOutput
from src.settings import ModelPrice, settings
from tests.test_career_qualification import _import_and_approve, _valid_output

ALL_FOUR = [4] * 6


class GapRater:
    """A stand-in model: each job title gets its own requirements/barriers."""

    def __init__(self):
        self.by_title: dict[str, dict] = {}

    async def __call__(self, model, envelope, max_output_tokens):
        spec = self.by_title.get(envelope.payload["job"]["title"], {})
        out = _valid_output(envelope, ratings=spec.get("ratings", ALL_FOUR))
        data = out.model_dump()
        pid = sorted(envelope.paragraph_ids)[0]
        data["job_requirements"]["mandatory_requirements"] = [
            {
                "requirement": text,
                "match": match,
                "job_evidence_ids": [pid],
                "profile_fact_ids": [],
                "rationale": "Synthetic",
            }
            for text, match in spec.get("reqs", [])
        ]
        data["barriers"] = [
            {
                "claim": claim,
                "severity": "review",
                "job_evidence_ids": [pid],
                "profile_fact_ids": [],
            }
            for claim in spec.get("barriers", [])
        ]
        return ModelAnswer(QualificationOutput.model_validate(data), 1200, 400)


@pytest.fixture
def gap_rater(monkeypatch):
    model = GapRater()
    monkeypatch.setattr(work_queue, "call_model", model)
    return model


@pytest.fixture
def career(logged_in_client, monkeypatch, gap_rater):
    monkeypatch.setattr(settings, "career_enabled", True)
    monkeypatch.setattr(settings, "career_ai_enabled", True)
    monkeypatch.setattr(settings, "career_qualification_model", "test-model")
    monkeypatch.setattr(
        settings,
        "openai_model_prices",
        {"test-model": ModelPrice(input_per_mtok=1.0, output_per_mtok=10.0)},
    )
    _import_and_approve(logged_in_client, "profile")
    _import_and_approve(logged_in_client, "policy")
    return logged_in_client
