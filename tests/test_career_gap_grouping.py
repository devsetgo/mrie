# -*- coding: utf-8 -*-
"""
E9b: AI grouping of fit gaps into themes, and the manual merge / take-out /
rename. The model is a fake; data is synthetic.
"""

import json
import re
from types import SimpleNamespace

import pytest

from src.db_tables import (
    CareerGapGroupingRuns,
    CareerGapThemes,
    CareerGapThemeTexts,
    CareerUsageLedger,
)
from src.functions.career import gap_service
from src.settings import settings
from tests.helpers import create_user, login_as
from tests.test_career_gaps import GAPS, _act, _key, _page, _section
from tests.test_career_qualification import JSON, _admin_id, _csrf, _rows
from tests.test_career_review import _job

pytest_plugins = ["tests.test_career_gaps"]  # its career/gap_rater fixtures

KUBE = "Kubernetes in production"
EKS = "Experience running EKS clusters"
RUST = "Rust systems programming"


def kube_answer(data):
    """Puts Kubernetes/EKS gaps together; every other gap on its own."""
    kube = [
        g["id"] for g in data["gaps"] if re.search("kubernetes|eks", g["text"], re.I)
    ]
    existing = next(
        (t["id"] for t in data["themes"] if "kubernetes" in t["label"].lower()), None
    )
    themes = []
    if kube:
        themes.append(
            {
                "existing": existing,
                "label": None if existing else "Kubernetes operations",
                "gap_ids": kube,
            }
        )
    themes += [
        {"existing": None, "label": f"Alone {g['id']}", "gap_ids": [g["id"]]}
        for g in data["gaps"]
        if g["id"] not in kube
    ]
    return json.dumps({"themes": themes})


class FakeGrouper:
    def __init__(self):
        self.answer = kube_answer
        self.exc: BaseException | None = None
        self.payloads: list[str] = []

    async def __call__(self, model, payload, max_output_tokens):
        self.payloads.append(payload)
        if self.exc is not None:
            raise self.exc
        text = (
            self.answer(json.loads(payload)) if callable(self.answer) else self.answer
        )
        return SimpleNamespace(
            output_text=text,
            usage=SimpleNamespace(input_tokens=500, output_tokens=100),
        )


@pytest.fixture
def grouper(career, monkeypatch):
    monkeypatch.setattr(settings, "career_gap_model", "test-model")
    fake = FakeGrouper()
    monkeypatch.setattr(gap_service, "call_model", fake)
    return fake


@pytest.fixture
def three_gaps(career, gap_rater, grouper):
    gap_rater.by_title = {
        "T-A": {"reqs": [(KUBE, "not_met"), (RUST, "not_met")]},
        "T-B": {"reqs": [(EKS, "partially_met")]},
    }
    _job(career, "T-A", company="Zebra Analytics (fictional)")
    _job(career, "T-B")
    return career


def _group(client):
    return client.post(
        f"{GAPS}/group",
        data={"csrf_token": _csrf(client, GAPS)},
        headers=JSON,
        follow_redirects=False,
    )


def _run(client):
    (run,) = _rows(client, CareerGapGroupingRuns)
    return run


def _ledger(client):
    return [
        r for r in _rows(client, CareerUsageLedger) if r.operation == "gap_grouping"
    ]


# --- answer validation (pure) -------------------------------------------------------

GAP_IDS = {"g1", "g2", "g3"}


@pytest.mark.parametrize(
    "answer",
    [
        "not json",
        "[]",
        json.dumps({"themes": "x"}),
        json.dumps(
            {"themes": [{"label": "A", "gap_ids": ["g1", "g2"]}]}
        ),  # g3 left out
        json.dumps({"themes": [{"label": "A", "gap_ids": ["g1", "g2", "g3", "g1"]}]}),
        json.dumps({"themes": [{"label": "A", "gap_ids": ["g1", "g2", "g9"]}]}),
        json.dumps({"themes": [{"label": " ", "gap_ids": ["g1", "g2", "g3"]}]}),
        json.dumps({"themes": [{"existing": "t9", "gap_ids": ["g1", "g2", "g3"]}]}),
        json.dumps({"themes": [{"label": "A", "gap_ids": []}]}),
        json.dumps({"themes": ["g1"]}),
    ],
)
def test_a_rule_breaking_answer_is_rejected(answer):
    assert gap_service.parse_grouping(answer, GAP_IDS, {"t1"}) is None


def test_a_valid_answer_is_read():
    answer = json.dumps(
        {
            "themes": [
                {"existing": "t1", "label": None, "gap_ids": ["g2"]},
                {"existing": None, "label": "  Cloud   ops ", "gap_ids": ["g1", "g3"]},
            ]
        }
    )
    assert gap_service.parse_grouping(answer, GAP_IDS, {"t1"}) == [
        ("t1", None, ["g2"]),
        (None, "Cloud ops", ["g1", "g3"]),
    ]


# --- a run ----------------------------------------------------------------------------


def test_grouping_puts_similar_gaps_in_one_theme(three_gaps, grouper):
    client = three_gaps
    html = _page(client)
    assert "Group 3 loose gaps" in html
    response = _group(client)
    assert response.status_code == 303
    assert response.headers["location"] == f"{GAPS}?msg=group_started"
    html = _page(client)
    theme = _section(html, "Open (2)")
    assert "<strong>Kubernetes operations</strong>" in theme
    assert "<strong>Rust systems programming</strong>" in theme  # alone: own text
    assert "Alone" not in html
    run = _run(client)
    assert (run.outcome, run.item_count, run.theme_count) == ("succeeded", 3, 1)
    assert run.prompt_hash == gap_service.GROUPING_PROMPT_HASH
    (ledger,) = _ledger(client)
    assert ledger.status == "settled"
    assert run.ledger_id == ledger.pkid
    assert "Last run" in html and "done (3 gaps, 1 theme changed)" in html


def test_only_gap_texts_are_sent(three_gaps, grouper):
    _group(three_gaps)
    (payload,) = grouper.payloads
    data = json.loads(payload)
    assert sorted(g["text"] for g in data["gaps"]) == sorted([KUBE, EKS, RUST])
    for private in ("T-A", "T-B", "Zebra", "Example Co", "Synthetic"):
        assert private not in payload


def test_new_gaps_join_an_existing_theme_and_keep_its_decision(
    career,
    gap_rater,
    grouper,
):
    gap_rater.by_title = {"T-A": {"reqs": [(KUBE, "not_met")]}}
    _job(career, "T-A")
    assert _act(career, _key(career, KUBE), "have_it").status_code == 303
    gap_rater.by_title = {"T-B": {"reqs": [(EKS, "not_met")]}}
    _job(career, "T-B")
    assert _group(career).status_code == 303
    (payload,) = grouper.payloads
    assert json.loads(payload)["themes"] == [{"id": "t1", "label": KUBE}]
    mine = _section(_page(career), "Experience you have (1)")
    assert "2 jobs" in mine and EKS in mine
    assert len(_rows(career, CareerGapThemes)) == 1


def test_a_rule_breaking_answer_changes_nothing_but_is_billed(three_gaps, grouper):
    grouper.answer = json.dumps({"themes": []})
    _group(three_gaps)
    assert _run(three_gaps).outcome == "invalid_output"
    assert _rows(three_gaps, CareerGapThemeTexts) == []
    assert [r.status for r in _ledger(three_gaps)] == ["settled"]
    assert "didn't follow the rules" in _page(three_gaps)


def test_an_api_error_releases_the_reservation(three_gaps, grouper):
    grouper.exc = RuntimeError("boom")
    _group(three_gaps)
    assert _run(three_gaps).outcome == "api_error"
    assert [r.status for r in _ledger(three_gaps)] == ["released"]


def test_a_timeout_keeps_counting(three_gaps, grouper):
    grouper.exc = TimeoutError()
    _group(three_gaps)
    assert _run(three_gaps).outcome == "timeout"
    assert [r.status for r in _ledger(three_gaps)] == ["uncertain"]


def test_ai_off_is_refused_without_a_call(three_gaps, grouper, monkeypatch):
    monkeypatch.setattr(settings, "career_ai_enabled", False)
    assert "AI is switched off" in _page(three_gaps)
    _group(three_gaps)
    run = _run(three_gaps)
    assert (run.outcome, run.error_code) == ("refused", "spend_ai_disabled")
    assert grouper.payloads == []
    assert _ledger(three_gaps) == []


def test_no_model_says_it_isnt_set_up(three_gaps, monkeypatch):
    monkeypatch.setattr(settings, "career_gap_model", None)
    assert "Grouping isn't set up" in _page(three_gaps)


def test_a_second_run_while_one_is_going_is_refused(three_gaps, grouper):
    three_gaps.portal.call(gap_service.start_run, _admin_id(three_gaps))
    response = _group(three_gaps)
    assert response.headers["location"] == f"{GAPS}?msg=group_busy"
    assert grouper.payloads == []


def test_nothing_to_group(career, grouper):
    response = _group(career)
    assert response.headers["location"] == f"{GAPS}?msg=group_nothing"
    assert _rows(career, CareerGapGroupingRuns) == []


# --- manual edits ---------------------------------------------------------------------


def _edit(client, key, action, **data):
    return client.post(
        f"{GAPS}/{key}/{action}",
        data={"csrf_token": _csrf(client, GAPS), **data},
        headers=JSON,
        follow_redirects=False,
    )


def test_merge_take_out_and_rename(three_gaps):
    client = three_gaps
    kube, eks = _key(client, KUBE), _key(client, EKS)
    assert _edit(client, eks, "merge", target=kube).status_code == 303
    html = _page(client)
    assert "Open (2)" in html
    assert "2 jobs" in html and "Take out" in html
    assert (
        _edit(client, kube, "rename", label="  Container platforms ").status_code == 303
    )
    assert "<strong>Container platforms</strong>" in _page(client)
    assert _edit(client, eks, "ungroup").status_code == 303
    assert f"<strong>{EKS}</strong>" in _page(client)
    # The last text can't be taken out: that would drop the theme's decision.
    assert _edit(client, kube, "ungroup").status_code == 404


def test_merging_a_theme_moves_all_its_gaps(three_gaps):
    client = three_gaps
    kube, eks, rust = _key(client, KUBE), _key(client, EKS), _key(client, RUST)
    assert _edit(client, eks, "merge", target=kube).status_code == 303
    assert _edit(client, rust, "merge", target=kube).status_code == 303
    assert _edit(client, kube, "merge", target=rust).status_code == 404  # same theme
    assert "Open (1)" in _page(client)
    assert len(_rows(client, CareerGapThemes)) == 1


@pytest.mark.parametrize(
    ("action", "data"),
    [
        ("merge", {"target": "not-a-key"}),
        ("merge", {"target": "a" * 64}),
        ("merge", {}),
        ("rename", {"label": "New"}),  # a loose gap has no theme to rename
        ("rename", {"label": "  "}),
        ("ungroup", {}),
    ],
)
def test_bad_edits_are_404(three_gaps, action, data):
    assert _edit(three_gaps, _key(three_gaps, KUBE), action, **data).status_code == 404
    assert _rows(three_gaps, CareerGapThemes) == []


def test_another_user_cannot_merge_my_gaps(three_gaps):
    kube, eks = _key(three_gaps, KUBE), _key(three_gaps, EKS)
    other = create_user(three_gaps, roles={"career": True})
    login_as(three_gaps, other, roles={"career": True})
    assert _edit(three_gaps, eks, "merge", target=kube).status_code == 404
    assert _rows(three_gaps, CareerGapThemes) == []
