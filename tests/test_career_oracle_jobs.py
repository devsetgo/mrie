# -*- coding: utf-8 -*-
"""
Oracle recruiting job pages (functions/career/oracle_jobs.py): the shell page
names the pod and site, and the posting comes from the pod's JSON API.

Synthetic data only; the API is an httpx.MockTransport and DNS is replaced,
so nothing touches the network.
"""

import asyncio

import httpx
import pytest

from src.functions.career import feed_fetch, inbound_email, oracle_jobs
from src.functions.career.job_urls import canonical_url, provider_identity
from src.functions.career.opportunity_import import apply_page
from src.functions.career.opportunity_service import ImportInput

PUBLIC_IP = "93.184.216.34"
POD = "exampleco.fa.us9.oraclecloud.com"
JOB_URL = "https://careers.example.com/en/sites/jobsearch/job/123456/"
SHELL = (
    "<html><head><title>Example Co (fictional)</title>"
    f'<link rel="icon" href="https://{POD}/hcmRestApi/CandidateExperience/'
    'siteFavicon/favicon.png?siteNumber=CX_777&amp;size=16x16"></head>'
    '<body><div id="app"></div></body></html>'
)
ITEM = {
    "Id": "123456",
    "Title": "Director of Widget Reliability",
    "ExternalPostedStartDate": "2026-11-12T15:01:20+00:00",
    "PrimaryLocation": "Springfield, ZZ, United States",
    "WorkplaceType": "Remote",
    "ExternalResponsibilitiesStr": "<p>Lead the widget reliability team.</p>"
    + "<ul><li>Own the widget uptime targets across all regions.</li></ul>" * 5,
    "ExternalDescriptionStr": "<p>"
    + "We build fictional widgets at scale. " * 8
    + "</p>",
    "ExternalQualificationsStr": "<p>Ten years running fictional widget fleets.</p>",
    "CorporateDescriptionStr": "<p>BOILERPLATE ABOUT US</p>",
}


@pytest.fixture(autouse=True)
def public_dns(monkeypatch):
    monkeypatch.setattr(feed_fetch, "resolve_public_ip", lambda url: PUBLIC_IP)


class Api:
    def __init__(self, respond=None):
        self.requests: list[httpx.Request] = []
        self.respond = respond or (
            lambda r: httpx.Response(200, json={"items": [ITEM]})
        )

    def __call__(self, request):
        self.requests.append(request)
        return self.respond(request)


def _run(url, html, api):
    return asyncio.run(
        oracle_jobs.posting_html(url, html, transport=httpx.MockTransport(api))
    )


def _apply(html):
    item = ImportInput(
        source_type="pasted",
        source_label="test",
        title=None,
        company=None,
        canonical_url=JOB_URL,
    )
    return item, apply_page(item, html)


# --- recognising the URL --------------------------------------------------------


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        (JOB_URL, ("jobsearch", "123456")),
        (
            "https://careers.example.com/en/sites/jobsearch/job/123456",
            ("jobsearch", "123456"),
        ),
        (
            f"https://{POD}/hcmUI/CandidateExperience/en/sites/CX_777/job/42",
            ("CX_777", "42"),
        ),
        ("https://careers.example.com/en/sites/jobsearch/jobs?keyword=x", None),
        ("https://careers.example.com/en/sites/jobsearch/job/abc", None),
        ("https://jobs.example.com/careers/123456", None),
    ],
)
def test_job_id(url, expected):
    assert oracle_jobs.job_id(url) == expected


def test_provider_identity_includes_the_host():
    tracked = canonical_url(JOB_URL + "?utm_medium=career+site&utm_source=job+alert")
    assert provider_identity(tracked) == (
        "provider:oracle:careers.example.com/jobsearch:123456"
    )
    other = provider_identity(
        "https://careers.other.example/en/sites/jobsearch/job/123456"
    )
    assert other != provider_identity(tracked)


# --- reading the posting --------------------------------------------------------


def test_posting_is_read_from_the_pod_api():
    api = Api()
    item, page = _apply(_run(JOB_URL, SHELL, api))

    (request,) = api.requests
    assert request.headers["host"] == POD
    assert request.url.path == (
        "/hcmRestApi/resources/latest/recruitingCEJobRequisitionDetails"
    )
    assert 'finder=ById;Id="123456",siteNumber=CX_777' in str(
        httpx.URL(str(request.url))
    ).replace("%22", '"')
    assert page.posting is not None
    assert item.title == "Director of Widget Reliability"
    assert item.company == "Example Co (fictional)"
    assert item.location == "Springfield, ZZ, United States"
    assert item.requisition_id == "123456"
    assert item.remote_mode == "remote"
    assert item.posted_at is not None
    assert item.description.is_adequate
    text = item.description.text
    assert "Lead the widget reliability team." in text
    assert "Ten years running fictional widget fleets." in text
    assert "BOILERPLATE" not in text


def test_pod_url_is_used_directly():
    api = Api()
    url = f"https://{POD}/hcmUI/CandidateExperience/en/sites/CX_777/job/123456"
    _run(url, "<html><title>Example Co (fictional)</title></html>", api)
    (request,) = api.requests
    assert request.headers["host"] == POD


@pytest.mark.parametrize(
    ("url", "html"),
    [
        ("https://jobs.example.com/careers/123456", SHELL),  # not an Oracle page
        (JOB_URL, "<html><title>No pod named</title></html>"),
        (JOB_URL, SHELL.replace(POD, "evil.example.com")),  # not an oraclecloud host
    ],
)
def test_other_pages_are_left_alone(url, html):
    api = Api()
    assert _run(url, html, api) == html
    assert api.requests == []


@pytest.mark.parametrize(
    "respond",
    [
        lambda r: httpx.Response(500),
        lambda r: httpx.Response(200, json={"items": []}),
        lambda r: httpx.Response(200, json={"items": [{"Id": "1"}]}),  # no title
        lambda r: httpx.Response(200, text="not json"),
        # A redirect off the pod is refused (only that host is allowed).
        lambda r: httpx.Response(
            302, headers={"location": "https://evil.example.com/x"}
        ),
    ],
)
def test_api_failures_keep_the_shell(respond):
    api = Api(respond)
    assert _run(JOB_URL, SHELL, api) == SHELL


def test_script_end_in_the_posting_cannot_break_out():
    item = dict(ITEM, Title="Lead </script><script>alert(1)</script>")
    html = oracle_jobs.as_page(item, "Example Co (fictional)")
    assert html.count("</script>") == 1
    parsed, page = _apply(html)
    assert parsed.title == "Lead </script><script>alert(1)</script>"


# --- alert emails: list links aren't jobs ---------------------------------------


def test_see_all_jobs_links_are_dropped():
    html = (
        '<a href="https://careers.example.com/en/sites/jobsearch/job/1">Widget Lead</a>'
        '<a href="https://careers.example.com/en/sites/jobsearch/jobs?k=w">See all jobs</a>'
        '<a href="https://careers.example.com/careers/search">View more jobs</a>'
    )
    assert inbound_email.extract_links(html, None) == [
        ["https://careers.example.com/en/sites/jobsearch/job/1", "Widget Lead"]
    ]
