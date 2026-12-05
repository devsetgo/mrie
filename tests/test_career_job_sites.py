# -*- coding: utf-8 -*-
"""
Job sites without JSON-LD on the page (functions/career/job_sites.py): Oracle
recruiting shells (posting from the pod's JSON API), Dayforce (posting in the
page's __NEXT_DATA__), and Indeed wrapper links.

Synthetic data only; the API is an httpx.MockTransport and DNS is replaced,
so nothing touches the network.
"""

import asyncio
import json
import re

import httpx
import pytest

from src.functions.career import feed_fetch, inbound_email, job_sites, oracle_jobs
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
        job_sites.posting_html(url, html, transport=httpx.MockTransport(api))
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


# --- Indeed wrappers ------------------------------------------------------------

DAYFORCE_URL = "https://jobs.dayforcehcm.com/en-US/exampleco/CANDIDATEPORTAL/jobs/4242"


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (
            "https://apply.indeed.com/indeedapply/confirmemail/viewjob?iaUid=abc"
            "&apiToken=SECRET&next="
            + DAYFORCE_URL.replace(":", "%3A").replace("/", "%2F"),
            DAYFORCE_URL,
        ),
        # No wrapped link: the account tokens are still never kept.
        (
            "https://apply.indeed.com/indeedapply/x?apiToken=SECRET&iaUid=abc",
            "https://apply.indeed.com/indeedapply/x",
        ),
        # Only known wrappers are unwrapped.
        (
            "https://jobs.example.com/careers/1?next=https://other.example/x",
            "https://jobs.example.com/careers/1?next=https%3A%2F%2Fother.example%2Fx",
        ),
    ],
)
def test_wrapped_links_are_unwrapped(raw, expected):
    assert canonical_url(raw) == expected
    assert "SECRET" not in canonical_url(raw)


def test_alert_email_indeed_wrapper_keeps_the_employer_link():
    wrapped = "https://apply.indeed.com/x?apiToken=SECRET&next=" + DAYFORCE_URL
    assert inbound_email.job_link(wrapped) == DAYFORCE_URL


# --- Dayforce -------------------------------------------------------------------


def _dayforce_shell(job=None, client="Example Co (fictional)"):
    job = job or {
        "jobPostingId": 4242,
        "jobReqId": 777,
        "jobTitle": "Director of Widget Software",
        "postingStartTimestampUTC": "2026-12-01T05:00:00+00:00",
        "hasVirtualLocation": True,
        "postingLocations": [],
        "jobPostingContent": {
            "jobDescriptionHeader": "",
            "jobDescription": "<p>"
            + "Lead the fictional widget software group. " * 12
            + "</p>",
            "jobDescriptionFooter": "<p>Equal opportunity employer (fictional).</p>",
        },
    }
    data = {
        "props": {
            "pageProps": {
                "dehydratedState": {
                    "queries": [
                        {
                            "state": {
                                "data": {"candidateCorrespondenceClientName": client}
                            }
                        },
                        {"state": {"data": job}},
                    ]
                }
            }
        }
    }
    return (
        '<html><head><title>Careers</title></head><body><script id="__NEXT_DATA__" '
        f'type="application/json">{json.dumps(data)}</script></body></html>'
    )


def test_dayforce_posting_is_read_from_the_page_data():
    api = Api()
    item, page = _apply(_run(DAYFORCE_URL, _dayforce_shell(), api))
    assert api.requests == []  # everything is on the page
    assert page.posting is not None
    assert item.title == "Director of Widget Software"
    assert item.company == "Example Co (fictional)"
    assert item.requisition_id == "777"
    assert item.remote_mode == "remote"
    assert item.posted_at is not None
    assert item.description.is_adequate
    assert "Lead the fictional widget software group." in item.description.text


def test_dayforce_location_is_kept_and_not_called_remote():
    job = json.loads(re.search(r">(\{.*\})</script>", _dayforce_shell())[1])["props"][
        "pageProps"
    ]["dehydratedState"]["queries"][1]["state"]["data"]
    job["postingLocations"] = [
        {"cityName": "Springfield", "stateCode": "ZZ", "isoCountryCode": "US"}
    ]
    item, _ = _apply(_run(DAYFORCE_URL, _dayforce_shell(job), Api()))
    assert item.location == "Springfield, ZZ, US"
    assert item.remote_mode == "unknown"


@pytest.mark.parametrize(
    ("url", "html"),
    [
        (DAYFORCE_URL.replace("4242", "9999"), _dayforce_shell()),  # another job's data
        (
            "https://jobs.example.com/en-US/exampleco/BOARD/jobs/4242",
            _dayforce_shell(),
        ),  # not Dayforce
        (
            DAYFORCE_URL,
            '<script id="__NEXT_DATA__" type="application/json">{not json</script>',
        ),
        (DAYFORCE_URL, "<html><title>No data</title></html>"),
    ],
)
def test_dayforce_other_pages_are_left_alone(url, html):
    assert job_sites.dayforce_page(url, html) is None


def test_dayforce_identity():
    assert provider_identity(DAYFORCE_URL) == "provider:dayforce:exampleco:4242"
