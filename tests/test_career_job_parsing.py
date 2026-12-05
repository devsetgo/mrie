# -*- coding: utf-8 -*-
"""
Career job posting parsing: canonical URLs, provider identity, JSON-LD and
HTML text extraction, paragraph caps, company-name normalization.

Pure functions only; synthetic data.
"""

import json

import pytest

from src.functions.career.job_text import (
    MAX_PARAGRAPH_CHARS,
    MAX_PARAGRAPHS,
    MIN_DESCRIPTION_CHARS,
    build_description,
    html_to_paragraphs,
    parse_job_page,
    text_to_paragraphs,
)
from src.functions.career.job_urls import canonical_url, provider_identity
from src.functions.career.opportunity_service import normalize_company

# --- canonical_url -------------------------------------------------------------


def test_canonical_lowercases_and_drops_fragment_port_and_userinfo():
    assert (
        canonical_url("HTTPS://Example.COM:443/Jobs/1#apply")
        == "https://example.com/Jobs/1"
    )
    assert (
        canonical_url("https://user:pw@Example.com:8443/a")
        == "https://example.com:8443/a"
    )


@pytest.mark.parametrize(
    "param",
    [
        "utm_source=x",
        "utm_campaign=y",
        "gclid=1",
        "fbclid=1",
        "gh_src=1",
        "lever-source=1",
        "refId=1",
        "trackingId=1",
        "token=1",
    ],
)
def test_canonical_drops_tracking_params(param):
    assert canonical_url(f"https://example.com/job?{param}") == (
        "https://example.com/job"
    )


def test_canonical_drops_jsessionid_path_parameter():
    assert (
        canonical_url("https://example.com/job;jsessionid=ABC123?x=1")
        == "https://example.com/job?x=1"
    )


def test_canonical_keeps_unknown_params():
    out = canonical_url("https://example.com/job?jobId=R-77&utm_source=x")
    assert out == "https://example.com/job?jobId=R-77"


@pytest.mark.parametrize(
    "raw",
    [
        "javascript:alert(1)",
        "ftp://x.com/a",
        "",
        "https://example.com/" + "a" * 2000,
    ],
)
def test_canonical_rejects_unacceptable(raw):
    assert canonical_url(raw) is None


# --- provider_identity ---------------------------------------------------------

LEVER_ID = "0f1e2d3c-4b5a-6978-8a9b-0c1d2e3f4a5b"


@pytest.mark.parametrize(
    "url, expected",
    [
        (
            "https://boards.greenhouse.io/exampleco/jobs/4012345",
            "provider:greenhouse:exampleco:4012345",
        ),
        (
            "https://job-boards.greenhouse.io/exampleco/jobs/4012345?gh_src=x",
            "provider:greenhouse:exampleco:4012345",
        ),
        (
            f"https://jobs.lever.co/example/{LEVER_ID}/apply",
            f"provider:lever:example:{LEVER_ID}",
        ),
        (
            f"https://jobs.ashbyhq.com/example/{LEVER_ID}",
            f"provider:ashby:example:{LEVER_ID}",
        ),
        (
            "https://www.linkedin.com/jobs/view/director-at-example-3912345678/",
            "provider:linkedin:-:3912345678",
        ),
        (
            "https://example.com/careers?gh_jid=555",
            "provider:greenhouse:example.com:555",
        ),
    ],
)
def test_provider_identity(url, expected):
    assert provider_identity(canonical_url(url)) == expected


def test_provider_identity_none_for_plain_employer_url():
    assert provider_identity(canonical_url("https://example.com/careers/42")) is None
    assert provider_identity(None) is None


# --- parse_job_page: JSON-LD ---------------------------------------------------

POSTING = {
    "@type": "JobPosting",
    "title": "Director of Widgets",
    "hiringOrganization": {"@type": "Organization", "name": "Example Co (fictional)"},
    "datePosted": "2026-11-20",
    "dateModified": "2026-11-25",
    "validThrough": "2026-12-31",
    "jobLocationType": "TELECOMMUTE",
    "identifier": {"@type": "PropertyValue", "name": "Example", "value": "REQ-42"},
    "jobLocation": {
        "@type": "Place",
        "address": {
            "@type": "PostalAddress",
            "addressLocality": "Madison",
            "addressRegion": "WI",
            "addressCountry": "US",
        },
    },
    "description": "<p>Lead the widget team.</p><p>Own the roadmap.</p>",
}


def _page(ld, body="<p>Apply now</p>"):
    return (
        "<html><head><title>Careers</title>"
        f'<script type="application/ld+json">{json.dumps(ld)}</script>'
        f"</head><body>{body}</body></html>"
    )


@pytest.mark.parametrize(
    "wrap",
    [
        lambda p: p,
        lambda p: {**p, "@type": ["JobPosting", "Thing"]},
        lambda p: {
            "@context": "https://schema.org",
            "@graph": [{"@type": "WebPage"}, p],
        },
        lambda p: [{"@type": "Organization"}, p],
    ],
    ids=["string-type", "list-type", "graph", "top-level-list"],
)
def test_json_ld_variants(wrap):
    page = parse_job_page(_page(wrap(POSTING)))
    posting = page.posting
    assert posting is not None
    assert posting.title == "Director of Widgets"
    assert posting.company == "Example Co (fictional)"
    assert posting.date_posted == "2026-11-20"
    assert posting.remote is True
    assert posting.identifier == "REQ-42"
    assert posting.location == "Madison, WI, US"


def test_json_ld_description_beats_page_text():
    page = parse_job_page(_page(POSTING))
    assert page.paragraphs == ["Lead the widget team.", "Own the roadmap."]
    assert "Apply now" not in " ".join(page.paragraphs)


def test_json_ld_modified_and_valid_through_never_become_date_posted():
    ld = {k: v for k, v in POSTING.items() if k != "datePosted"}
    posting = parse_job_page(_page(ld)).posting
    assert posting is not None
    assert posting.date_posted is None


def test_malformed_json_ld_is_ignored_and_page_text_used():
    html = (
        '<html><body><script type="application/ld+json">{not json</script>'
        "<p>Visible description text.</p></body></html>"
    )
    page = parse_job_page(html)
    assert page.posting is None
    assert page.paragraphs == ["Visible description text."]


# --- HTML -> paragraphs --------------------------------------------------------


def test_script_and_nav_text_never_appear():
    html = (
        "<nav>Menu items</nav><script>var secret = 1;</script>"
        "<style>.x{}</style><p>Real text</p>"
    )
    paragraphs = html_to_paragraphs(html)
    assert paragraphs == ["Real text"]


def test_block_tags_split_paragraphs():
    html = "<h2>Role</h2><p>One</p><ul><li>Two</li><li>Three</li></ul>Four<br>Five"
    assert html_to_paragraphs(html) == ["Role", "One", "Two", "Three", "Four", "Five"]


def test_text_to_paragraphs_bullets_and_blocks():
    text = "Responsibilities:\n- Lead teams\n- Own roadmap\n\nAbout us\nWe build."
    assert text_to_paragraphs(text) == [
        "Responsibilities:",
        "- Lead teams",
        "- Own roadmap",
        "About us We build.",
    ]


# --- build_description ---------------------------------------------------------


def test_build_description_ids_and_hash():
    d = build_description(["First", "Second", "Third"])
    assert [p.id for p in d.paragraphs] == ["j1", "j2", "j3"]
    assert d.truncated is False
    assert (
        build_description(["First", "Second", "Third"]).content_hash == d.content_hash
    )
    assert build_description(["First", "Second"]).content_hash != d.content_hash


def test_long_paragraph_is_split_between_sentences_not_cut():
    sentences = [
        f"Sentence number {i} about fictional widget duties." for i in range(120)
    ]
    d = build_description([" ".join(sentences)])
    assert d.truncated is False
    assert len(d.paragraphs) > 1
    assert all(len(p.text) <= MAX_PARAGRAPH_CHARS for p in d.paragraphs)
    assert all(p.text.endswith(".") for p in d.paragraphs)
    assert d.text.replace("\n\n", " ") == " ".join(sentences)


def test_one_very_long_sentence_is_split_at_spaces():
    words = ["widget"] * 1000  # 6,999 chars, no sentence end
    d = build_description([" ".join(words)])
    assert d.truncated is False
    assert all(len(p.text) <= MAX_PARAGRAPH_CHARS for p in d.paragraphs)
    assert " ".join(p.text for p in d.paragraphs) == " ".join(words)


def test_unbroken_text_is_still_kept_whole():
    d = build_description(["x" * (MAX_PARAGRAPH_CHARS + 500)])
    assert [len(p.text) for p in d.paragraphs] == [MAX_PARAGRAPH_CHARS, 500]
    assert d.truncated is False


def test_short_paragraphs_are_unchanged():
    d = build_description(["First.", "Second.", "Third."])
    assert [p.text for p in d.paragraphs] == ["First.", "Second.", "Third."]


def test_pasted_page_text_without_blank_lines_keeps_every_line():
    lines = (
        ["About the role"]
        + [
            f"Line {i}: lead fictional widget teams and own delivery outcomes."
            for i in range(60)
        ]
        + ["Qualifications", "Ten years of fictional widget leadership."]
    )
    paragraphs = text_to_paragraphs("\n".join(lines))
    assert paragraphs == lines
    d = build_description(paragraphs)
    assert d.truncated is False
    assert d.paragraphs[-1].text == "Ten years of fictional widget leadership."


def test_too_many_paragraphs_stops():
    d = build_description([f"Paragraph {i}" for i in range(MAX_PARAGRAPHS + 10)])
    assert len(d.paragraphs) == MAX_PARAGRAPHS
    assert d.truncated is True


def test_total_size_cap_stops():
    d = build_description(["y" * 1900] * 40)  # 76,000 chars
    assert d.truncated is True
    assert len(d.text.replace("\n\n", "")) <= 60_000
    assert len(d.paragraphs) < 40


def test_is_adequate_threshold():
    assert build_description(["z" * (MIN_DESCRIPTION_CHARS - 1)]).is_adequate is False
    assert build_description(["z" * MIN_DESCRIPTION_CHARS]).is_adequate is True


# --- normalize_company ---------------------------------------------------------


def test_normalize_company():
    assert normalize_company("Example Co., Inc.") == "example"
    assert normalize_company("example co") == "example"
    assert normalize_company("Example Holdings") == "example holdings"
    assert normalize_company("Co") == "co"
