# -*- coding: utf-8 -*-
"""
Career opportunity import: manual paste, URL import (mocked network),
deduplication, incomplete handling, per-user isolation and safe rendering.

Synthetic data only. No test touches the real network: the address check and
the HTTP transport are both replaced.
"""

import json
import re
import uuid
from datetime import datetime

import httpx
import pytest
from sqlalchemy import Select, insert

from src.db_tables import (
    CareerCompanies,
    CareerJobSnapshots,
    CareerOpportunities,
    CareerOpportunitySources,
    Users,
)
from src.functions.career import opportunity_import
from src.resources import db_ops
from src.settings import settings
from tests.helpers import create_user, login_as

CSRF_RE = re.compile(r'name="csrf_token"[^>]*value="([^"]+)"')
JSON = {"Accept": "application/json"}
NEW = "/career/opportunities/new"
SENTENCE = "You will lead a team that builds fictional widgets for customers. "
LONG = SENTENCE * 8  # well over MIN_DESCRIPTION_CHARS
PUBLIC_IP = "93.184.216.34"


@pytest.fixture
def career_on(monkeypatch):
    monkeypatch.setattr(settings, "career_enabled", True)


def _rows(client, table, user_id):
    return client.portal.call(
        db_ops.read_query, Select(table).where(table.user_id == user_id)
    )


def _admin_id(client):
    users = client.portal.call(
        db_ops.read_query, Select(Users).where(Users.is_admin.is_(True))
    )
    return users[0].pkid


def _token(client):
    return CSRF_RE.search(client.get(NEW).text).group(1)


def _post(client, **fields):
    data = {"source_label": "Company site", "work_mode": "unknown", **fields}
    data["csrf_token"] = _token(client)
    return client.post(NEW, data=data, follow_redirects=False)


def _paste(client, title="Director of Widgets", company="Example Co (fictional)", **kw):
    fields = {"title": title, "company": company, "description": LONG}
    fields.update(kw)
    return _post(client, **fields)


def _opp_id(response, msg="added"):
    assert response.status_code == 303, response.text[:300]
    match = re.fullmatch(
        rf"/career/opportunities/([0-9a-f-]{{36}})\?msg={msg}",
        response.headers["location"],
    )
    assert match, response.headers["location"]
    return match.group(1)


def _opp(client, opp_id, user_id=None):
    rows = _rows(client, CareerOpportunities, user_id or _admin_id(client))
    return next(r for r in rows if r.pkid == opp_id)


# --- network mocking -----------------------------------------------------------


@pytest.fixture
def web(monkeypatch):
    """Mocked page fetching. Set web.handler; web.calls lists requested URLs."""

    class Web:
        def __init__(self):
            self.calls: list[str] = []
            self.handler = lambda request: httpx.Response(404)

        def serve(self, html):
            self.handler = lambda request: httpx.Response(
                200, headers={"content-type": "text/html"}, text=html
            )

    state = Web()
    real = opportunity_import.fetch_html

    def handler(request):
        state.calls.append(str(request.url))
        return state.handler(request)

    async def fetch(url, transport=None):
        return await real(url, transport=httpx.MockTransport(handler))

    monkeypatch.setattr(
        "src.functions.page_fetch.resolve_public_ip", lambda url: PUBLIC_IP
    )
    monkeypatch.setattr(opportunity_import, "fetch_html", fetch)
    return state


def _job_page(
    title="Director of Widgets",
    company="Example Co (fictional)",
    description=None,
    posted="2026-11-20",
    modified="2026-11-25",
):
    ld = {
        "@context": "https://schema.org",
        "@type": "JobPosting",
        "title": title,
        "hiringOrganization": {"@type": "Organization", "name": company},
        "datePosted": posted,
        "dateModified": modified,
        "description": description or f"<p>{LONG}</p>",
    }
    return (
        "<html><head><title>Careers</title>"
        f'<script type="application/ld+json">{json.dumps(ld)}</script>'
        "</head><body><p>Apply now</p></body></html>"
    )


GH = "https://boards.greenhouse.io/exampleco/jobs/4012345"


# --- manual paste --------------------------------------------------------------


def test_paste_creates_complete_opportunity(logged_in_client, career_on):
    client = logged_in_client
    opp_id = _opp_id(_paste(client))
    page = client.get(f"/career/opportunities/{opp_id}?msg=added")
    assert page.status_code == 200
    assert "Director of Widgets" in page.text
    assert "Example Co (fictional)" in page.text
    assert 'id="j1"' in page.text
    row = _opp(client, opp_id)
    assert row.completeness == "complete"
    assert row.posted_at is None
    assert row.first_seen_at is not None
    assert row.user_id == _admin_id(client)


def test_validation_messages(logged_in_client, career_on):
    client = logged_in_client
    r = _post(client)
    assert r.status_code == 200
    assert "Give a posting URL" in r.text
    r = _post(client, description=LONG, company="Example Co (fictional)")
    assert r.status_code == 200
    assert "job title is needed" in r.text
    r = _post(client, description=LONG, title="Director of Widgets")
    assert r.status_code == 200
    assert "employer is needed" in r.text
    r = _post(client, url="javascript:alert(1)")
    assert r.status_code == 200
    assert "full http(s)" in r.text
    assert _rows(client, CareerOpportunities, _admin_id(client)) == []


def test_confidential_employer_saves(logged_in_client, career_on):
    client = logged_in_client
    r = _post(
        client,
        title="Director of Widgets",
        description=LONG,
        company_confidential="on",
    )
    opp_id = _opp_id(r)
    assert "Hidden by the listing" in client.get(f"/career/opportunities/{opp_id}").text
    assert _opp(client, opp_id).completeness == "complete"


def test_same_paste_twice_is_deduplicated(logged_in_client, career_on):
    client = logged_in_client
    first = _opp_id(_paste(client))
    second = _opp_id(_paste(client), msg="existing")
    assert first == second
    uid = _admin_id(client)
    assert len(_rows(client, CareerOpportunities, uid)) == 1
    assert len(_rows(client, CareerJobSnapshots, uid)) == 1


def test_same_title_different_text_is_possible_duplicate(logged_in_client, career_on):
    client = logged_in_client
    first = _opp_id(_paste(client))
    second = _opp_id(_paste(client, description=LONG + "Plus a different team. "))
    assert first != second
    assert len(_rows(client, CareerOpportunities, _admin_id(client))) == 2
    page = client.get(f"/career/opportunities/{second}").text
    assert "Possibly the same job" in page
    assert f"/career/opportunities/{first}" in page


def test_same_title_other_company_is_not_flagged(logged_in_client, career_on):
    client = logged_in_client
    _opp_id(_paste(client))
    other = _opp_id(_paste(client, company="Other Corp (fictional)"))
    assert (
        "Possibly the same job" not in client.get(f"/career/opportunities/{other}").text
    )


def test_manual_posted_date(logged_in_client, career_on):
    client = logged_in_client
    opp_id = _opp_id(_paste(client, posted_date="2026-11-20"))
    row = _opp(client, opp_id)
    assert row.posted_at == datetime(2026, 11, 20)
    assert row.posted_date_source == "manual"
    page = client.get(f"/career/opportunities/{opp_id}").text
    assert "2026-11-20" in page
    assert "(from you)" in page


# --- URL import ----------------------------------------------------------------


def test_url_import_uses_posting_data(logged_in_client, career_on, web):
    client = logged_in_client
    web.serve(_job_page())
    opp_id = _opp_id(_post(client, url=GH + "?utm_source=newsletter"))
    row = _opp(client, opp_id)
    assert row.completeness == "complete"
    assert row.posted_at == datetime(2026, 11, 20)  # not dateModified (AC-13)
    assert row.posted_date_source == "posting"
    assert "utm_" not in row.canonical_url
    assert len(web.calls) == 1


def test_same_posting_via_other_url_is_existing(logged_in_client, career_on, web):
    client = logged_in_client
    web.serve(_job_page())
    first = _opp_id(_post(client, url=GH))
    second = _opp_id(
        _post(client, url=GH + "/apply?gh_src=abc&utm_source=x"), msg="existing"
    )
    assert first == second
    rows = _rows(client, CareerOpportunities, _admin_id(client))
    assert len(rows) == 1
    assert rows[0].last_seen_at >= rows[0].first_seen_at


def test_form_title_wins_over_page_title(logged_in_client, career_on, web):
    client = logged_in_client
    web.serve(_job_page(title="Page Title"))
    opp_id = _opp_id(_post(client, url=GH, title="My Own Title"))
    assert _opp(client, opp_id).title == "My Own Title"


def test_sign_in_wall_is_incomplete(logged_in_client, career_on, web):
    client = logged_in_client
    web.serve("<html><body><p>Sign in to continue</p></body></html>")
    opp_id = _opp_id(_post(client, url="https://example.com/jobs/wall"))
    assert _opp(client, opp_id).completeness == "incomplete"
    page = client.get(f"/career/opportunities/{opp_id}").text
    assert "Incomplete" in page
    assert "sign-in" in page


def test_fetch_error_status_is_incomplete(logged_in_client, career_on, web):
    client = logged_in_client
    web.handler = lambda request: httpx.Response(500)
    opp_id = _opp_id(_post(client, url="https://example.com/jobs/broken"))
    assert _opp(client, opp_id).completeness == "incomplete"
    page = client.get(f"/career/opportunities/{opp_id}").text
    assert "couldn&#39;t be fetched" in page or "couldn't be fetched" in page
    sources = _rows(client, CareerOpportunitySources, _admin_id(client))
    assert [s.fetch_status for s in sources] == ["failed"]


def test_unsafe_address_is_never_contacted(
    logged_in_client, career_on, web, monkeypatch
):
    client = logged_in_client
    monkeypatch.setattr("src.functions.page_fetch.resolve_public_ip", lambda url: None)
    web.serve(_job_page())
    opp_id = _opp_id(_post(client, url="https://internal.example.com/jobs/1"))
    assert web.calls == []  # AC-21
    assert _opp(client, opp_id).completeness == "incomplete"
    page = client.get(f"/career/opportunities/{opp_id}").text
    assert "fetched" in page
    sources = _rows(client, CareerOpportunitySources, _admin_id(client))
    assert [s.fetch_status for s in sources] == ["failed"]


def test_redirect_to_unsafe_address_is_not_followed(
    logged_in_client, career_on, web, monkeypatch
):
    client = logged_in_client
    metadata = "http://169.254.169.254/latest/meta-data/"
    monkeypatch.setattr(
        "src.functions.page_fetch.resolve_public_ip",
        lambda url: None if "169.254.169.254" in url else PUBLIC_IP,
    )
    web.handler = lambda request: httpx.Response(302, headers={"location": metadata})
    opp_id = _opp_id(_post(client, url="https://example.com/jobs/redirect"))
    assert _opp(client, opp_id).completeness == "incomplete"
    assert len(web.calls) == 1
    assert not any("169.254.169.254" in c for c in web.calls)


# --- completing an incomplete opportunity --------------------------------------


def _incomplete(client):
    """A paste with a title and employer but too little text."""
    return _opp_id(_paste(client, description="Too short."))


def _describe(client, opp_id, **fields):
    token = CSRF_RE.search(client.get(f"/career/opportunities/{opp_id}").text).group(1)
    return client.post(
        f"/career/opportunities/{opp_id}/description",
        data={"csrf_token": token, **fields},
        follow_redirects=False,
    )


def test_add_description_completes(logged_in_client, career_on):
    client = logged_in_client
    opp_id = _incomplete(client)
    assert _opp(client, opp_id).completeness == "incomplete"
    r = _describe(client, opp_id, description=LONG)
    assert r.status_code == 303
    assert r.headers["location"].endswith(
        f"/career/opportunities/{opp_id}?msg=described"
    )
    assert _opp(client, opp_id).completeness == "complete"


def test_add_description_empty_form_rejected(logged_in_client, career_on):
    client = logged_in_client
    opp_id = _incomplete(client)
    r = _describe(client, opp_id)
    assert r.status_code == 200
    assert "at least one of the fields" in r.text
    assert _opp(client, opp_id).completeness == "incomplete"


def test_add_description_never_changes_known_title(logged_in_client, career_on):
    client = logged_in_client
    opp_id = _incomplete(client)
    _describe(client, opp_id, title="Something Else", description=LONG)
    assert _opp(client, opp_id).title == "Director of Widgets"


# --- isolation and security ----------------------------------------------------


def _second_user(client):
    uid = create_user(client, roles={"career": True})
    login_as(client, uid, roles={"career": True})
    return uid


def _back_to_admin(client):
    login_as(client, _admin_id(client), is_admin=True)


def test_other_user_cannot_see_or_change(logged_in_client, career_on):
    client = logged_in_client
    opp_id = _opp_id(_paste(client, title="Admin Only Role"))
    before = _opp(client, opp_id)
    _second_user(client)
    token = _token(client)
    assert (
        client.get(f"/career/opportunities/{opp_id}", headers=JSON).status_code == 404
    )
    r = client.post(
        f"/career/opportunities/{opp_id}/description",
        data={"csrf_token": token, "title": "Hijacked", "description": LONG},
        headers=JSON,
        follow_redirects=False,
    )
    assert r.status_code == 404
    assert "Admin Only Role" not in client.get("/career/opportunities").text
    _back_to_admin(client)
    after = _opp(client, opp_id)
    assert (after.title, after.completeness, after.company_id) == (
        before.title,
        before.completeness,
        before.company_id,
    )
    assert len(_rows(client, CareerJobSnapshots, _admin_id(client))) == 1


def test_dedup_and_companies_are_per_user(logged_in_client, career_on):
    client = logged_in_client
    admin_opp = _opp_id(_paste(client))
    admin = _admin_id(client)
    other = _second_user(client)
    other_opp = _opp_id(_paste(client))  # "added", not "existing"
    assert other_opp != admin_opp
    assert [r.pkid for r in _rows(client, CareerOpportunities, admin)] == [admin_opp]
    assert [r.pkid for r in _rows(client, CareerOpportunities, other)] == [other_opp]
    assert len(_rows(client, CareerCompanies, admin)) == 1
    assert len(_rows(client, CareerCompanies, other)) == 1


def test_user_without_career_role_gets_404(logged_in_client, career_on):
    client = logged_in_client
    opp_id = _opp_id(_paste(client))
    uid = create_user(client, roles={})
    login_as(client, uid, roles={})
    for url in ("/career/opportunities", NEW, f"/career/opportunities/{opp_id}"):
        assert client.get(url, headers=JSON).status_code == 404, url


def test_posts_without_csrf_are_forbidden(logged_in_client, career_on):
    client = logged_in_client
    opp_id = _incomplete(client)
    r = client.post(NEW, data={"title": "x", "description": LONG}, headers=JSON)
    assert r.status_code == 403
    r = client.post(
        f"/career/opportunities/{opp_id}/description",
        data={"description": LONG},
        headers=JSON,
    )
    assert r.status_code == 403
    assert _opp(client, opp_id).completeness == "incomplete"


def test_posting_link_uses_safe_href(logged_in_client, career_on):
    client = logged_in_client
    opp_id = str(uuid.uuid4())
    now = datetime(2026, 11, 20)
    client.portal.call(
        db_ops.execute_one,
        insert(CareerOpportunities).values(
            pkid=opp_id,
            user_id=_admin_id(client),
            company_confidential=True,
            title="Hostile Link Role",
            normalized_title="hostile link role",
            canonical_url="javascript:alert(1)",
            remote_mode="unknown",
            first_seen_at=now,
            last_seen_at=now,
            availability_state="unverified",
            review_state="new",
            completeness="incomplete",
        ),
    )
    page = client.get(f"/career/opportunities/{opp_id}")
    assert page.status_code == 200
    assert 'href="javascript:' not in page.text


def test_external_html_is_never_rendered(logged_in_client, career_on, web):
    client = logged_in_client
    web.serve(
        _job_page(
            description=f"<p>{LONG}</p><script>alert(1)</script><b>bold</b>",
        )
    )
    opp_id = _opp_id(_post(client, url=GH))
    page = client.get(f"/career/opportunities/{opp_id}").text
    assert "<script>alert" not in page
    assert "<b>bold</b>" not in page


def test_dashboard_lists_imported_title(logged_in_client, career_on):
    client = logged_in_client
    _opp_id(_paste(client, title="Dashboard Visible Role"))
    page = client.get("/career")
    assert page.status_code == 200
    assert "Dashboard Visible Role" in page.text


def test_truncated_posting_offers_the_full_paste(logged_in_client, career_on):
    """A cut-off posting (too many paragraphs here) can be pasted again in full."""
    client = logged_in_client
    many = "\n".join(f"Duty {i}: run fictional widget operations." for i in range(450))
    opp_id = _opp_id(_paste(client, description=many))
    assert _opp(client, opp_id).completeness == "complete"
    page = client.get(f"/career/opportunities/{opp_id}").text
    assert "Paste the full description" in page
    assert "Only the first part of this posting was kept." in page

    r = _describe(client, opp_id, description=LONG)
    assert r.headers["location"].endswith(
        f"/career/opportunities/{opp_id}?msg=described"
    )
    snapshots = _rows(client, CareerJobSnapshots, _admin_id(client))
    assert len(snapshots) == 2
    page = client.get(f"/career/opportunities/{opp_id}").text
    assert "Paste the full description" not in page


def test_complete_posting_has_no_paste_form(logged_in_client, career_on):
    client = logged_in_client
    opp_id = _opp_id(_paste(client))
    page = client.get(f"/career/opportunities/{opp_id}").text
    assert "Paste the full description" not in page
    assert "Add the missing details" not in page
