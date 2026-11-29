# -*- coding: utf-8 -*-
"""
The career worker: arguments, one bounded pass (round-robin, deadline, skipped
users, error isolation), crash recovery, timeout accounting and backoff, and
the CLI's exit codes.

Synthetic data only. The model call is always replaced; nothing touches the
network. Passes run in the app's event loop; the exit-code tests run the CLI
as a subprocess against a real SQLite file.
"""

# ruff: noqa: F401, F811

import asyncio
import os
import subprocess
import sys
from datetime import timedelta
from pathlib import Path

import httpx
import pytest
from sqlalchemy import update

from src.db_init import async_db
from src.db_tables import (
    CareerAssessments,
    CareerNotificationOutbox,
    CareerUsageLedger,
    Users,
)
from src.functions.career import spend, work_queue, worker
from src.functions.career.work_queue import RunResult
from src.resources import db_ops
from src.settings import ModelPrice, settings
from tests.helpers import create_user, login_as

# Fixtures are imported so pytest finds them; F811 is the by-name use below.
from tests.test_career_qualification import (
    LONG,
    FakeModel,
    _add,
    _admin_id,
    _import_and_approve,
    _items,
    _now,
    _past,
    _rows,
    _set_item,
    approved,
    career_on,
    client_,
    user,
)

ROOT = Path(__file__).resolve().parents[1]


class WorkerFake(FakeModel):
    """FakeModel that accepts timeout_seconds, records titles, and can raise."""

    def __init__(self):
        super().__init__()
        self.titles = []
        self.raise_for = {}  # title -> exception instance
        self.raise_all = None

    async def __call__(self, model, envelope, max_output_tokens, **kwargs):
        title = envelope.payload["job"]["title"]
        self.titles.append(title)
        if self.raise_all is not None:
            raise self.raise_all
        if title in self.raise_for:
            raise self.raise_for[title]
        return await super().__call__(model, envelope, max_output_tokens)


class APITimeoutError(Exception):
    """Named like openai's; is_timeout matches on the class name."""


@pytest.fixture
def fake(monkeypatch):
    model = WorkerFake()
    monkeypatch.setattr(work_queue, "call_model", model)
    return model


@pytest.fixture
def ai_on(monkeypatch):
    """Returns a switch: AI stays off while items are queued (they wait with
    ai_disabled), and the test turns it on once they should be due."""

    def switch():
        monkeypatch.setattr(settings, "career_ai_enabled", True)
        monkeypatch.setattr(settings, "career_qualification_model", "test-model")
        monkeypatch.setattr(
            settings,
            "career_model_prices",
            {"test-model": ModelPrice(input_per_mtok=1.0, output_per_mtok=10.0)},
        )

    return switch


def _add_n(client, n, prefix="T"):
    """n complete opportunities with distinct titles; returns the titles."""
    titles = []
    for i in range(n):
        title = f"{prefix}-{i}"
        _add(client, title=title, company=f"Example Co {prefix}{i} (fictional)")
        titles.append(title)
    return titles


def _make_due(client, user_id=None):
    """Items due now (AI must already be switched on)."""
    for item in _items(client, user_id):
        if item.state != "completed":
            _set_item(client, item.pkid, available_at=_past())


def _run(client, *argv):
    return client.portal.call(worker.run_pass, worker.parse_args(list(argv)))


def _states(client, user_id=None):
    return [i.state for i in _items(client, user_id)]


async def _spent(user_id):
    async with async_db.get_db_session() as session:
        return await spend._spent(session, _past(), user_id)


# --- 1. arguments ---------------------------------------------------------------


def test_defaults():
    args = worker.parse_args([])
    assert args.process == "all"
    assert args.dry_run is False
    assert args.max_runtime == 240
    assert args.max_items == 20


@pytest.mark.parametrize(
    "argv",
    [
        ["--max-items", "0"],
        ["--max-runtime", "0"],
        ["--process", "x"],
    ],
)
def test_bad_arguments_exit_2(argv):
    with pytest.raises(SystemExit) as exc:
        worker.parse_args(argv)
    assert exc.value.code == 2


# --- 2-9. passes ----------------------------------------------------------------


def test_module_off_touches_nothing(approved, fake, monkeypatch):
    _add_n(approved, 2)
    monkeypatch.setattr(settings, "career_enabled", False)
    report = _run(approved)
    assert report.exit_code == 0
    assert report.reason == "career module off"
    assert report.planned == 0
    assert not report.results
    assert fake.titles == []
    assert set(_states(approved)) == {"pending"}


def test_dry_run_plans_but_does_nothing(approved, fake, ai_on, user):
    _add_n(approved, 3)
    ai_on()
    _make_due(approved)
    report = _run(approved, "--dry-run")
    assert report.exit_code == 0
    assert report.planned == 3
    assert not report.results
    assert set(_states(approved)) == {"pending"}
    assert all(i.attempt_count == 0 for i in _items(approved))
    assert _rows(approved, CareerAssessments) == []
    assert fake.titles == []
    assert _rows(approved, CareerUsageLedger) == []


def test_normal_pass_runs_every_due_item(approved, fake, ai_on):
    _add_n(approved, 3)
    ai_on()
    _make_due(approved)
    report = _run(approved)
    assert report.exit_code == 0
    assert report.planned == 3
    assert report.results["assessed"] == 3
    assert set(_states(approved)) == {"completed"}
    assert len(_rows(approved, CareerAssessments)) == 3


def test_max_items_limits_the_pass(approved, fake, ai_on):
    _add_n(approved, 5)
    ai_on()
    _make_due(approved)
    report = _run(approved, "--max-items", "2")
    assert report.planned == 2
    assert report.results["assessed"] == 2
    assert sorted(_states(approved)).count("completed") == 2
    assert len(fake.titles) == 2


def test_round_robin_gives_each_user_a_turn(approved, fake, ai_on):
    admin = _admin_id(approved)
    admin_titles = _add_n(approved, 3, "ADM")
    other = create_user(approved, roles={"career": True})
    login_as(approved, other, roles={"career": True})
    _import_and_approve(approved, "profile")
    _import_and_approve(approved, "policy")
    other_titles = _add_n(approved, 1, "OTH")
    ai_on()
    _make_due(approved)

    report = _run(approved, "--max-items", "2")
    assert report.results["assessed"] == 2
    assert len(fake.titles) == 2
    assert sum(t in admin_titles for t in fake.titles) == 1
    assert fake.titles.count(other_titles[0]) == 1
    assert _states(approved, other) == ["completed"]
    assert sorted(_states(approved, admin)).count("completed") == 1


@pytest.mark.parametrize("how", ["no_role", "locked"])
def test_unauthorised_users_are_skipped(approved, fake, ai_on, how):
    other = create_user(approved, roles={"career": True})
    login_as(approved, other, roles={"career": True})
    _import_and_approve(approved, "profile")
    _import_and_approve(approved, "policy")
    _add_n(approved, 1, "OTH")
    ai_on()
    _make_due(approved)
    values = {"roles": {}} if how == "no_role" else {"is_locked": True}
    approved.portal.call(
        db_ops.execute_one, update(Users).where(Users.pkid == other).values(**values)
    )
    report = _run(approved)
    assert report.skipped_users == 1
    assert report.planned == 0
    assert _states(approved, other) == ["pending"]
    assert fake.titles == []


def test_deadline_starts_nothing(approved, fake, ai_on, monkeypatch):
    _add_n(approved, 2)
    ai_on()
    _make_due(approved)
    monkeypatch.setattr(settings, "career_model_timeout_seconds", 200)
    report = _run(approved, "--max-runtime", "100")
    assert report.results["stopped_at_deadline"] == 1
    assert report.results["assessed"] == 0
    assert fake.titles == []
    assert set(_states(approved)) == {"pending"}


def test_one_unexpected_error_does_not_stop_the_others(
    approved, fake, ai_on, monkeypatch
):
    _add_n(approved, 3)
    ai_on()
    _make_due(approved)
    bad = _items(approved)[0].pkid
    real = work_queue.run_item

    async def flaky(user, item_id):
        if item_id == bad:
            raise RuntimeError("unexpected")
        return await real(user, item_id)

    monkeypatch.setattr(work_queue, "run_item", flaky)
    report = _run(approved)
    assert report.results["error"] == 1
    assert report.results["assessed"] == 2
    states = {i.pkid: i.state for i in _items(approved)}
    assert states[bad] == "pending"
    assert sorted(states.values()).count("completed") == 2


# --- 10-11. crash recovery and concurrency --------------------------------------


def test_crashed_workers_item_is_taken_and_finished_once(approved, fake, ai_on):
    _add(approved)
    item = _items(approved)[0]
    ai_on()
    _set_item(
        approved,
        item.pkid,
        state="leased",
        lease_token="old-crashed-token",
        lease_expires_at=_past(),
        attempt_count=1,
    )
    due = approved.portal.call(work_queue.due_item_ids)
    assert item.pkid in [i for _, i in due]

    report = _run(approved)
    assert report.results["assessed"] == 1
    assert _items(approved)[0].state == "completed"
    assert len(_rows(approved, CareerAssessments)) == 1
    assert len(_rows(approved, CareerNotificationOutbox)) <= 1

    # Nothing left to do, so another pass makes no second assessment.
    _run(approved)
    assert len(_rows(approved, CareerAssessments)) == 1


def test_live_lease_is_not_taken(approved, fake, ai_on):
    _add(approved)
    item = _items(approved)[0]
    ai_on()
    _set_item(
        approved,
        item.pkid,
        state="leased",
        lease_token="live-token",
        lease_expires_at=_now() + timedelta(minutes=4),
        available_at=_past(),
    )
    due = approved.portal.call(work_queue.due_item_ids)
    assert item.pkid not in [i for _, i in due]
    report = _run(approved)
    assert report.planned == 0
    assert fake.titles == []
    row = _items(approved)[0]
    assert row.state == "leased"
    assert row.lease_token == "live-token"


def test_two_runs_at_once_assess_once(approved, fake, ai_on, user):
    _add(approved)
    item = _items(approved)[0]
    ai_on()
    _set_item(approved, item.pkid, available_at=_past())

    async def both():
        return await asyncio.gather(
            work_queue.run_item(user, item.pkid),
            work_queue.run_item(user, item.pkid),
        )

    results = approved.portal.call(both)
    assert sorted(r.value for r in results) == ["assessed", "not_claimed"]
    assert len(_rows(approved, CareerAssessments)) == 1
    assert len(fake.titles) == 1


# --- 12-14. timeouts and backoff ------------------------------------------------


@pytest.mark.parametrize(
    "exc",
    [httpx.ReadTimeout("x"), APITimeoutError("x"), TimeoutError()],
    ids=["httpx", "openai_named", "builtin"],
)
def test_timeout_is_uncertain_still_counted_and_retried(
    approved, fake, ai_on, user, exc
):
    _add(approved)
    item = _items(approved)[0]
    ai_on()
    _set_item(approved, item.pkid, available_at=_past())
    fake.raise_all = exc

    result = approved.portal.call(work_queue.run_item, user, item.pkid)
    assert result == RunResult.RETRYING
    ledger = _rows(approved, CareerUsageLedger)
    assert [r.status for r in ledger] == ["uncertain"]
    assert approved.portal.call(_spent, user.user_id) > 0
    row = _items(approved)[0]
    assert row.state == "retry_wait"
    assert row.last_error_code == "timeout"


def test_plain_error_releases_the_reservation(approved, fake, ai_on, user):
    _add(approved)
    item = _items(approved)[0]
    ai_on()
    _set_item(approved, item.pkid, available_at=_past())
    fake.raise_all = RuntimeError("boom")

    result = approved.portal.call(work_queue.run_item, user, item.pkid)
    assert result == RunResult.RETRYING
    assert [r.status for r in _rows(approved, CareerUsageLedger)] == ["released"]
    assert approved.portal.call(_spent, user.user_id) == 0
    row = _items(approved)[0]
    assert row.state == "retry_wait"
    assert row.last_error_code == "api_error"


@pytest.mark.parametrize(
    ("exc", "expected"),
    [
        (TimeoutError(), True),
        (httpx.ReadTimeout("x"), True),
        (APITimeoutError("x"), True),
        (ValueError(), False),
    ],
)
def test_is_timeout(exc, expected):
    assert work_queue.is_timeout(exc) is expected


@pytest.mark.parametrize(
    ("attempts", "low", "high"),
    [(1, 48, 72), (2, 240, 360), (3, 720, 1080), (9, 720, 1080)],
)
def test_retry_delay_bounds(attempts, low, high):
    for _ in range(50):
        seconds = work_queue.retry_delay(attempts).total_seconds()
        assert low <= seconds <= high


# --- 15-17. CLI exit codes ------------------------------------------------------


def _env(tmp_path):
    return {
        **os.environ,
        "DB_DRIVER": "sqlite",
        "DB_DIRECTORY": str(tmp_path),
        "DB_NAME": "worker",
        "RELEASE_ENV": "test",
        "CAREER_ENABLED": "True",
        "LOGGING_LEVEL": "INFO",
        "PYTHONPATH": str(ROOT),
    }


def _cli(tmp_path, *args, module="src.functions.career.worker"):
    return subprocess.run(
        [sys.executable, "-m", module, *args],
        cwd=ROOT, env=_env(tmp_path), capture_output=True, text=True,
        timeout=120,
    )  # fmt: skip


def _alembic(tmp_path, *args):
    result = _cli(tmp_path, *args, module="alembic")
    assert result.returncode == 0, (args, result.stdout[-800:], result.stderr[-1500:])


def test_cli_dry_run_on_migrated_db_exits_0(tmp_path):
    _alembic(tmp_path, "upgrade", "head")
    result = _cli(tmp_path, "--dry-run")
    assert result.returncode == 0, result.stderr[-1500:]
    assert "career worker: exit=0" in result.stderr


def test_cli_refuses_an_unmigrated_schema_with_exit_2(tmp_path):
    _alembic(tmp_path, "upgrade", "head")
    _alembic(tmp_path, "downgrade", "-1")
    result = _cli(tmp_path, "--dry-run")
    assert result.returncode == 2, result.stderr[-1500:]
    assert "alembic upgrade head" in result.stderr


def test_cli_help_exits_0(tmp_path):
    result = _cli(tmp_path, "--help")
    assert result.returncode == 0
    assert "--max-runtime" in result.stdout
