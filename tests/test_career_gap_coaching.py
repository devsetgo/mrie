# -*- coding: utf-8 -*-
"""
E9e (docs/career/E9_RESUME_GAPS.md): the owner's own answer on a fit gap,
reviewed by one AI call against their default résumé, and the partial
status. The model is a fake; data is synthetic.
"""

import json
from types import SimpleNamespace

import httpx
import pytest

from src.db_tables import CareerGapThemes, CareerUsageLedger
from src.functions.career import gap_coaching
from src.functions.career.gap_service import GapGroup, GapItem
from src.settings import settings
from tests.helpers import create_user, login_as
from tests.test_career_gap_facts import _fact, _state
from tests.test_career_gaps import GAPS, _act, _key, _page, _section
from tests.test_career_qualification import JSON, _csrf, _rows
from tests.test_career_resumes import _act as _resume_act
from tests.test_career_resumes import _add_txt
from tests.test_career_review import _job

pytest_plugins = ["tests.test_career_gaps"]  # its career/gap_rater fixtures

LABEL = "Kubernetes in production"
ANSWER = "I ran two fictional EKS clusters at a synthetic insurer for a year."
RESUME = "Synthetic engineering lead. Built fictional web platforms on AWS."
ROLES = ["Lead, Example Co (2020 to present)", "Engineer, Sample Ltd (2015 to 2020)"]


def review(**over):
    data = {
        "verdict": "partly",
        "summary": "Shows hands-on cluster work, not production ownership at scale.",
        "missing": ["Production on-call ownership"],
        "questions": ["How many services ran on the clusters?"],
        "resume_edits": [
            {
                "current": None,
                "suggested": "Ran two EKS clusters for a fictional insurer",
                "role_id": "r0",
            }
        ],
        "facts": [
            {
                "role_id": "r0",
                "statement": "Ran two EKS clusters for a fictional insurer",
                "metric_value": 2,
                "metric_unit": "clusters",
            }
        ],
    }
    data.update(over)
    return data


class FakeCoach:
    def __init__(self):
        self.answer: str = json.dumps(review())
        self.exc: BaseException | None = None
        self.payloads: list[dict] = []

    async def __call__(self, model, payload, max_output_tokens):
        self.payloads.append(json.loads(payload))
        if self.exc is not None:
            raise self.exc
        return SimpleNamespace(
            output_text=self.answer,
            usage=SimpleNamespace(input_tokens=900, output_tokens=300),
        )


@pytest.fixture
def coach(career, monkeypatch):
    monkeypatch.setattr(settings, "career_gap_coach_model", "test-model")
    fake = FakeCoach()
    monkeypatch.setattr(gap_coaching, "call_model", fake)
    return fake


@pytest.fixture
def gap(career, gap_rater):
    gap_rater.by_title = {"T-K": {"reqs": [(LABEL, "not_met")]}}
    _job(career, "T-K", company="Zebra Analytics (fictional)")
    return _key(career, LABEL)


def _answer(client, key, answer=ANSWER, do="analyze"):
    return client.post(
        f"{GAPS}/{key}/answer",
        data={"csrf_token": _csrf(client, GAPS), "answer": answer, "do": do},
        headers=JSON,
        follow_redirects=False,
    )


def _msg(response):
    assert response.status_code == 303
    return response.headers["location"].split("msg=")[1].split("#")[0]


def _ledger(client):
    return [
        r for r in _rows(client, CareerUsageLedger) if r.operation == "gap_coaching"
    ]


def _default_resume(client, text=RESUME, label="CV synthetic"):
    pkid = _add_txt(client, text, label=label)
    assert _resume_act(client, pkid, "approve").status_code == 303
    assert _resume_act(client, pkid, "default").status_code == 303


# --- answer validation (pure) -------------------------------------------------------


def test_a_valid_review_names_roles_by_label():
    parsed = gap_coaching.parse_analysis(json.dumps(review()), ROLES)
    assert parsed["verdict"] == "partly"
    assert parsed["resume_edits"] == [
        {
            "current": None,
            "suggested": "Ran two EKS clusters for a fictional insurer",
            "role": ROLES[0],
        }
    ]
    assert parsed["facts"][0]["role"] == ROLES[0]
    assert parsed["facts"][0]["metric_unit"] == "clusters"


@pytest.mark.parametrize(
    "over",
    [
        {"verdict": "maybe"},
        {"summary": "  "},
        {"missing": ["x"] * 6},
        {"questions": [""]},
        {"questions": "not a list"},
        {"resume_edits": [{"current": None, "suggested": "x", "role_id": "r9"}]},
        {"resume_edits": [{"current": " ", "suggested": "x", "role_id": None}]},
        {"resume_edits": [{"current": None, "suggested": "", "role_id": None}]},
        {"facts": [{"role_id": None, "statement": "s", "metric_value": True}]},
        {"facts": [{"role_id": None, "statement": "s", "metric_value": "2"}]},
        {"facts": [{"role_id": "x1", "statement": "s"}]},
        {"facts": [{"role_id": None, "statement": "s"}] * 4},
    ],
)
def test_a_review_that_breaks_a_rule_is_rejected(over):
    assert gap_coaching.parse_analysis(json.dumps(review(**over)), ROLES) is None


def test_not_json_is_rejected():
    assert gap_coaching.parse_analysis("Sure! Here's my review", ROLES) is None
    assert gap_coaching.parse_analysis("[]", ROLES) is None


def test_input_holds_the_gap_answer_roles_and_resume_but_no_job_or_employer():
    item = GapItem(
        key="k1",
        kind="requirement",
        text=LABEL,
        detail="not met",
        opportunity_id="o1",
        job_title="Synthetic Platform Lead",
        company="Zebra Analytics (fictional)",
        evidence=("Run Kubernetes in production.", "On-call rota.", "Third."),
        assessed_at=None,
    )
    group = GapGroup(key="k1", label=LABEL, items=[item, item])
    data = json.loads(gap_coaching.build_input(group, ANSWER, ROLES, RESUME))
    assert data["theme"] == LABEL
    assert data["asked_for"] == [
        {
            "text": LABEL,
            "how_it_matched": "not met",
            "posting_quotes": ["Run Kubernetes in production.", "On-call rota."],
        }
    ]
    assert data["answer"] == ANSWER
    assert data["roles"][1] == {"id": "r1", "label": ROLES[1]}
    assert data["resume"] == RESUME
    text = json.dumps(data)
    assert "Zebra" not in text and "Synthetic Platform Lead" not in text


def test_answer_keeps_paragraphs_and_is_capped():
    assert gap_coaching.clean_answer("  one   two \n\n three ") == "one two\n\nthree"
    assert len(gap_coaching.clean_answer("x" * 9000)) == gap_coaching.ANSWER_MAX


# --- the route --------------------------------------------------------------------


def test_save_only_stores_the_answer_encrypted_without_a_call(career, coach, gap):
    assert _msg(_answer(career, gap, do="save")) == "answer_saved"
    assert coach.payloads == []
    (theme,) = _rows(career, CareerGapThemes)
    assert theme.status == "open"
    assert ANSWER.encode() not in theme.encrypted_answer
    assert ANSWER in _page(career)


def test_review_is_shown_with_its_suggestions(career, coach, gap):
    _default_resume(career)
    assert _msg(_answer(career, gap)) == "answer_analyzed"
    (payload,) = coach.payloads
    assert payload["answer"] == ANSWER
    assert payload["resume"] == RESUME
    assert payload["theme"] == LABEL
    assert "Zebra" not in json.dumps(payload)
    (row,) = _ledger(career)
    assert row.status == "settled"
    (theme,) = _rows(career, CareerGapThemes)
    assert b"on-call" not in theme.encrypted_analysis
    html = _page(career)
    assert "Partly covers it" in html
    assert "Production on-call ownership" in html
    assert "How many services ran on the clusters?" in html
    assert "Add: “Ran two EKS clusters for a fictional insurer”" in html
    assert "against CV synthetic" in html
    assert "Mark as Partly" in html
    # Facts are offered only once the theme says the owner has some of it.
    assert "Mark this gap <em>I have this</em> or <em>Partly</em>" in html


def test_review_without_a_default_resume_sends_none(career, coach, gap):
    _answer(career, gap)
    assert coach.payloads[0]["resume"] is None
    assert "without a résumé" in _page(career)


def test_partial_takes_facts_and_stays_on_the_learning_list(career, coach, gap):
    _answer(career, gap)
    assert _act(career, gap, "partial").status_code == 303
    html = _page(career)
    partly = _section(html, "Partly there")
    assert LABEL in partly
    assert "Ran two EKS clusters for a fictional insurer</textarea>" in partly
    assert 'value="2"' in partly and 'value="clusters"' in partly
    assert "Mark as Partly" not in partly
    assert LABEL in career.get(f"{GAPS}/learning").text
    response = _fact(career, gap, statement="Ran two EKS clusters, fictional")
    assert response.headers["location"].endswith("fact_added")
    assert any(
        f.statement == "Ran two EKS clusters, fictional"
        for role in _state(career).draft.employment
        for f in role.facts
    )


def test_an_edited_answer_marks_the_review_stale(career, coach, gap):
    _answer(career, gap)
    _answer(career, gap, answer=ANSWER + " Also ran on-call.", do="save")
    assert "Your answer has changed since this review." in _page(career)


def test_a_rejected_review_keeps_the_answer(career, coach, gap):
    coach.answer = json.dumps(review(verdict="maybe"))
    assert _msg(_answer(career, gap)) == "answer_invalid"
    (theme,) = _rows(career, CareerGapThemes)
    assert theme.encrypted_answer and theme.encrypted_analysis is None
    assert _ledger(career)[0].status == "settled"  # billed all the same


def test_api_failure_releases_and_timeout_stays_counted(career, coach, gap):
    coach.exc = RuntimeError("boom")
    assert _msg(_answer(career, gap)) == "answer_api_error"
    coach.exc = httpx.ReadTimeout("slow")
    assert _msg(_answer(career, gap)) == "answer_timeout"
    assert sorted(r.status for r in _ledger(career)) == ["released", "uncertain"]


def test_without_a_model_it_is_refused_with_the_reason(career, coach, gap, monkeypatch):
    monkeypatch.setattr(settings, "career_gap_coach_model", None)
    assert _msg(_answer(career, gap)) == "refused_no_model"
    assert coach.payloads == []
    html = career.get(f"{GAPS}?msg=refused_no_model").text
    assert "Not reviewed: No AI model is configured for this." in html
    assert "Reviews need CAREER_GAP_COACH_MODEL" in html


def test_empty_answer_and_unknown_gap(career, coach, gap):
    assert _msg(_answer(career, gap, answer="   ")) == "answer_empty"
    assert _answer(career, "0" * 64).status_code == 404
    assert _answer(career, "not-a-key").status_code == 404


def test_merge_carries_the_answer_to_a_theme_without_one(career, coach, gap_rater):
    gap_rater.by_title = {
        "T-A": {"reqs": [(LABEL, "not_met")]},
        "T-B": {"reqs": [("Experience running EKS clusters", "not_met")]},
    }
    _job(career, "T-A")
    _job(career, "T-B")
    source = _key(career, LABEL)
    target = _key(career, "Experience running EKS clusters")
    _answer(career, source)
    response = career.post(
        f"{GAPS}/{source}/merge",
        data={"csrf_token": _csrf(career, GAPS), "target": target},
        headers=JSON,
        follow_redirects=False,
    )
    assert response.status_code == 303
    (theme,) = _rows(career, CareerGapThemes)
    assert theme.encrypted_answer and theme.encrypted_analysis


def test_another_user_cannot_answer_my_gap(career, coach, gap):
    other = create_user(career, roles={"career": True})
    login_as(career, other, roles={"career": True})
    assert _answer(career, gap).status_code == 404
    assert coach.payloads == []
    assert _rows(career, CareerGapThemes) == []
