# -*- coding: utf-8 -*-
"""
Job URLs: canonical form (spec section 9.1 step 3) and provider identity
(section 9.2 rule (a)).

Canonicalizing lowercases the scheme and host, drops the fragment, default
port and userinfo, and removes only query parameters known to be tracking
or session-only. Unknown parameters stay: some carry the requisition (e.g.
`?gh_jid=`, `?jobId=`), and dropping them could merge different jobs.

Author:
    Mike Ryan
    MIT Licensed
"""

import re
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from ..page_fetch import normalize_link_url

MAX_URL_CHARS = 2000

# Tracking- or session-only parameters (lowercase). Never persisted.
_DROP_PARAMS = {
    "fbclid", "gclid", "dclid", "msclkid", "igshid", "mc_cid", "mc_eid",
    "_hsenc", "_hsmi", "trk", "trackingid", "refid", "ref", "src", "source",
    "lipi", "midtoken", "midsig", "eid", "sessionid", "jsessionid", "sid",
    "sessiontoken", "token", "access_token", "auth", "otptoken", "gh_src",
    "lever-source", "lever-origin", "ashby_src", "apitoken", "iauid",
}  # fmt: skip
_DROP_PREFIXES = ("utm_", "_ga", "hsa_", "pk_")

# Job-board wrappers that carry the real posting in a parameter, e.g. Indeed's
# apply links (apply.indeed.com/...?apiToken=...&next=<employer job URL>).
# The wrapper itself holds account tokens, so it's never fetched or stored.
_WRAPPER_HOSTS = re.compile(r"(^|\.)indeed\.com$")
_WRAPPED_PARAMS = ("next", "url", "dest", "destination", "redirect", "target")


def unwrap_link(raw: str) -> str:
    """The link a known wrapper points at (a few levels deep), else raw unchanged."""
    url = raw
    for _ in range(3):
        parts = urlsplit(url)
        if not _WRAPPER_HOSTS.search((parts.hostname or "").lower()):
            return url
        params = {
            k.lower(): v
            for k, v in parse_qsl(parts.query)
            if k.lower() in _WRAPPED_PARAMS
        }
        inner = next(
            (
                params[k]
                for k in _WRAPPED_PARAMS
                if params.get(k, "").lower().startswith(("http://", "https://"))
            ),
            None,
        )
        if inner is None:
            return url
        url = inner
    return url


def canonical_url(raw: object) -> str | None:
    """The canonical http(s) URL, or None if it isn't an acceptable one."""
    url = normalize_link_url(raw)
    if url is not None:
        url = normalize_link_url(unwrap_link(url))
    if url is None or len(url) > MAX_URL_CHARS:
        return None
    parts = urlsplit(url)
    host = (parts.hostname or "").lower().rstrip(".")
    if not host:
        return None
    scheme = parts.scheme.lower()
    port = parts.port
    default_port = 80 if scheme == "http" else 443
    netloc = host if port in (None, default_port) else f"{host}:{port}"
    # ;jsessionid=... path parameters are session state too.
    path = re.sub(r";jsessionid=[^/?#]*", "", parts.path, flags=re.IGNORECASE) or "/"
    query = [
        (key, value)
        for key, value in parse_qsl(parts.query, keep_blank_values=True)
        if key.lower() not in _DROP_PARAMS
        and not key.lower().startswith(_DROP_PREFIXES)
    ]
    return urlunsplit((scheme, netloc, path, urlencode(query), ""))


# (provider, host pattern, path pattern) -> board and job id groups.
_PROVIDERS = [
    (
        "greenhouse",
        re.compile(r"^(boards|job-boards)(\.eu)?\.greenhouse\.io$"),
        re.compile(r"^/(?P<board>[\w-]+)/jobs/(?P<id>\d+)"),
    ),
    (
        "lever",
        re.compile(r"^jobs(\.eu)?\.lever\.co$"),
        re.compile(r"^/(?P<board>[\w.-]+)/(?P<id>[0-9a-f-]{36})", re.IGNORECASE),
    ),
    (
        "ashby",
        re.compile(r"^jobs\.ashbyhq\.com$"),
        re.compile(r"^/(?P<board>[\w.%-]+)/(?P<id>[0-9a-f-]{36})", re.IGNORECASE),
    ),
    (
        "linkedin",
        re.compile(r"^(www\.)?linkedin\.com$"),
        re.compile(r"^/jobs/view/(?:[\w-]*?-)?(?P<id>\d{6,})"),
    ),
]


# Oracle recruiting job pages: /<lang>/sites/<site>/job/<id>, optionally
# under /hcmUI/CandidateExperience (oracle_jobs reads their posting API).
ORACLE_JOB_PATH = re.compile(
    r"^(?:/hcmUI/CandidateExperience)?/[a-z]{2}(?:[-_][a-z]{2,4})?"
    r"/sites/(?P<site>[\w-]+)/job/(?P<id>\d{1,20})/?$",
    re.IGNORECASE,
)

# Dayforce career sites: /<lang>/<client>/<board>/jobs/<id> (job_sites reads them).
DAYFORCE_JOB_PATH = re.compile(
    r"^/[a-z]{2}(?:-[a-z]{2,4})?/(?P<client>[\w-]+)/[\w-]+/jobs/(?P<id>\d{1,20})/?$",
    re.IGNORECASE,
)


def provider_identity(canonical: str | None) -> str | None:
    """
    "provider:<name>:<board>:<id>" for a known job board's posting URL,
    else None. The same posting reached by different URLs (with or without
    /apply, a different query string) gives the same identity.
    """
    if not canonical:
        return None
    parts = urlsplit(canonical)
    host = parts.hostname or ""
    for name, host_re, path_re in _PROVIDERS:
        if not host_re.match(host):
            continue
        match = path_re.match(parts.path)
        if match:
            board = (match.groupdict().get("board") or "-").lower()
            return f"provider:{name}:{board}:{match['id'].lower()}"
    # Oracle recruiting sites (careers.oracle.com and employers' own hosts):
    # /<lang>/sites/<site>/job/<id>. The host is part of the board, since the
    # same site number means nothing across employers.
    oracle = ORACLE_JOB_PATH.match(parts.path)
    if oracle:
        return f"provider:oracle:{host}/{oracle['site'].lower()}:{oracle['id']}"
    dayforce = DAYFORCE_JOB_PATH.match(parts.path)
    if dayforce and (host == "dayforcehcm.com" or host.endswith(".dayforcehcm.com")):
        return f"provider:dayforce:{dayforce['client'].lower()}:{dayforce['id']}"
    # Greenhouse's embedded boards on employer sites: ?gh_jid=<id>.
    for key, value in parse_qsl(parts.query):
        if key == "gh_jid" and value.isdigit():
            return f"provider:greenhouse:{host}:{value}"
    return None
