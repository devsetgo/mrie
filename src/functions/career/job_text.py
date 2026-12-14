# -*- coding: utf-8 -*-
"""
Job posting text: HTML or pasted text -> normalized paragraphs with stable
evidence IDs (j1, j2, ...), plus any JSON-LD JobPosting data on the page.

External HTML is only ever reduced to plain text here. It is never stored
or rendered as HTML (spec section 9.1). Paragraph IDs are positions in an
immutable snapshot, so an assessment citing "j4" always means the same text.

Author:
    Mike Ryan
    MIT Licensed
"""

import hashlib
import html as html_lib
import json
import re
import unicodedata
from dataclasses import dataclass, field
from html.parser import HTMLParser

MAX_DESCRIPTION_CHARS = 60_000  # CAREER_MAX_INPUT_CHARS in the spec
MAX_PARAGRAPH_CHARS = 2_000
MAX_PARAGRAPHS = 400
# Under this much text the posting is "incomplete": usually a sign-in wall,
# a cookie page or a title-only listing, not a description to assess.
MIN_DESCRIPTION_CHARS = 300

_BLOCK_TAGS = {
    "p", "div", "section", "article", "li", "ul", "ol", "br", "tr", "td",
    "h1", "h2", "h3", "h4", "h5", "h6", "dt", "dd", "blockquote", "pre", "hr",
}  # fmt: skip
_SKIP_TAGS = {
    "script", "style", "noscript", "template", "svg", "iframe", "nav",
    "header", "footer", "aside", "form", "button", "select", "head",
}  # fmt: skip


@dataclass(frozen=True)
class Paragraph:
    id: str
    text: str


@dataclass
class JobPostingData:
    """Fields read from a page's JSON-LD JobPosting. Unknown stays None."""

    title: str | None = None
    company: str | None = None
    date_posted: str | None = None  # ISO date as given; never validThrough
    location: str | None = None
    remote: bool = False  # jobLocationType == TELECOMMUTE
    identifier: str | None = None
    description_html: str | None = None


@dataclass
class ParsedPage:
    title: str = ""
    paragraphs: list[str] = field(default_factory=list)
    posting: JobPostingData | None = None


def _normalize(text: str) -> str:
    text = unicodedata.normalize("NFKC", text)
    return re.sub(r"\s+", " ", text).strip()


class _JobHTMLParser(HTMLParser):
    """Text split at block elements; JSON-LD blocks collected separately."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.title = ""
        self.blocks: list[str] = []
        self.json_ld: list[str] = []
        self._current: list[str] = []
        self._skip = 0
        self._in_title = False
        self._in_json_ld = False
        self._json_chunks: list[str] = []

    def _flush(self):
        text = _normalize("".join(self._current))
        if text:
            self.blocks.append(text)
        self._current = []

    def handle_starttag(self, tag, attrs):
        if tag == "script" and (dict(attrs).get("type") or "").lower() == (
            "application/ld+json"
        ):
            self._in_json_ld = True
            self._json_chunks = []
            return
        if tag == "title":
            self._in_title = True
        if tag in _SKIP_TAGS:
            self._skip += 1
        elif tag in _BLOCK_TAGS:
            self._flush()

    def handle_startendtag(self, tag, attrs):
        if tag in _BLOCK_TAGS and not self._skip:
            self._flush()

    def handle_endtag(self, tag):
        if tag == "script" and self._in_json_ld:
            self._in_json_ld = False
            self.json_ld.append("".join(self._json_chunks))
            return
        if tag == "title":
            self._in_title = False
        if tag in _SKIP_TAGS and self._skip:
            self._skip -= 1
        elif tag in _BLOCK_TAGS:
            self._flush()

    def handle_data(self, data):
        if self._in_json_ld:
            self._json_chunks.append(data)
        elif self._in_title:
            self.title += data
        elif not self._skip:
            self._current.append(data)

    def close(self):
        super().close()
        self._flush()


def html_to_paragraphs(html: str) -> list[str]:
    parser = _JobHTMLParser()
    parser.feed(html)
    parser.close()
    return parser.blocks


def _first(value):
    return value[0] if isinstance(value, list) and value else value


def _text_of(value) -> str | None:
    if isinstance(value, str):
        return _normalize(value) or None
    return None


def _job_posting(node) -> dict | None:
    """Finds a JobPosting object in a JSON-LD document (top level, list or @graph)."""
    if isinstance(node, list):
        for item in node:
            found = _job_posting(item)
            if found:
                return found
    elif isinstance(node, dict):
        kind = node.get("@type")
        kinds = kind if isinstance(kind, list) else [kind]
        if "JobPosting" in kinds:
            return node
        if "@graph" in node:
            return _job_posting(node["@graph"])
    return None


def _posting_location(node: dict) -> str | None:
    place = _first(node.get("jobLocation"))
    if not isinstance(place, dict):
        return None
    address = place.get("address")
    if isinstance(address, str):
        return _text_of(address)
    if not isinstance(address, dict):
        return None
    parts = [
        _text_of(address.get(k))
        for k in ("addressLocality", "addressRegion", "addressCountry")
    ]
    joined = ", ".join(p for p in parts if p)
    return joined or None


def parse_job_posting(json_ld_blocks: list[str]) -> JobPostingData | None:
    for raw in json_ld_blocks:
        try:
            node = _job_posting(json.loads(raw))
        except ValueError, RecursionError:
            continue
        if not node:
            continue
        org = _first(node.get("hiringOrganization"))
        identifier = node.get("identifier")
        if isinstance(identifier, dict):
            identifier = identifier.get("value")
        location_type = _first(node.get("jobLocationType"))
        return JobPostingData(
            title=_text_of(node.get("title")),
            company=_text_of(org.get("name"))
            if isinstance(org, dict)
            else _text_of(org),
            date_posted=_text_of(node.get("datePosted")),
            location=_posting_location(node),
            remote=isinstance(location_type, str)
            and location_type.upper() == "TELECOMMUTE",
            identifier=_text_of(str(identifier)) if identifier is not None else None,
            description_html=node.get("description")
            if isinstance(node.get("description"), str)
            else None,
        )
    return None


def parse_job_page(html: str) -> ParsedPage:
    """
    The page's paragraphs and JSON-LD JobPosting data. When the JSON-LD has
    a description with any text, its paragraphs are used instead of the
    page's: it's the posting itself, without navigation and boilerplate.
    """
    parser = _JobHTMLParser()
    parser.feed(html)
    parser.close()
    posting = parse_job_posting(parser.json_ld)
    paragraphs = parser.blocks
    if posting and posting.description_html:
        # Even a short one beats the page body, which is mostly chrome.
        from_posting = html_to_paragraphs(posting.description_html)
        if from_posting:
            paragraphs = from_posting
    return ParsedPage(
        title=_normalize(parser.title), paragraphs=paragraphs, posting=posting
    )


def text_to_paragraphs(text: str) -> list[str]:
    """Pasted text: a paragraph per blank-line-separated block or bullet line."""
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    paragraphs = []
    for block in re.split(r"\n\s*\n", text):
        lines = [line for line in block.split("\n") if line.strip()]
        bullet = re.compile(r"^\s*([-*•·▪◦]|\d+[.)])\s+")
        if lines and all(bullet.match(line) for line in lines[1:]):
            # A heading followed by bullets, or a list: one paragraph each.
            paragraphs.extend(_normalize(line) for line in lines)
        elif sum(len(line) for line in lines) > MAX_PARAGRAPH_CHARS:
            # Text copied from a web page has single line breaks and no blank
            # lines: joined, the whole posting would be one paragraph.
            paragraphs.extend(_normalize(line) for line in lines)
        else:
            paragraphs.append(_normalize(" ".join(lines)))
    return [p for p in paragraphs if p]


@dataclass(frozen=True)
class Description:
    paragraphs: tuple[Paragraph, ...]
    truncated: bool
    content_hash: str

    @property
    def text(self) -> str:
        return "\n\n".join(p.text for p in self.paragraphs)

    @property
    def is_adequate(self) -> bool:
        return len(self.text) >= MIN_DESCRIPTION_CHARS


_SENTENCE_END = re.compile(r"(?<=[.!?;:])\s+")


def _cut_long_sentence(sentence: str) -> tuple[list[str], str]:
    """
    Cuts a sentence over MAX_PARAGRAPH_CHARS at a space (or hard, if there is
    none in its second half); returns the full-size pieces and what is left.
    """
    heads: list[str] = []
    while len(sentence) > MAX_PARAGRAPH_CHARS:
        cut = sentence.rfind(" ", 0, MAX_PARAGRAPH_CHARS + 1)
        cut = cut if cut > MAX_PARAGRAPH_CHARS // 2 else MAX_PARAGRAPH_CHARS
        heads.append(sentence[:cut].strip())
        sentence = sentence[cut:].strip()
    return heads, sentence


def _split_long(text: str) -> list[str]:
    """
    A paragraph over MAX_PARAGRAPH_CHARS as several, split between sentences
    (or at a space, for one very long sentence), so none of it is lost.
    """
    if len(text) <= MAX_PARAGRAPH_CHARS:
        return [text]
    pieces: list[str] = []
    current = ""
    for sentence in _SENTENCE_END.split(text):
        heads, sentence = _cut_long_sentence(sentence)
        if heads and current:
            pieces.append(current)
            current = ""
        pieces.extend(heads)
        if current and len(current) + 1 + len(sentence) > MAX_PARAGRAPH_CHARS:
            pieces.append(current)
            current = sentence
        else:
            current = f"{current} {sentence}" if current else sentence
    if current:
        pieces.append(current)
    return [p for p in pieces if p]


def build_description(paragraphs: list[str]) -> Description:
    """
    Numbers the paragraphs, splitting any over MAX_PARAGRAPH_CHARS between
    sentences rather than cutting it, and stops at MAX_PARAGRAPHS or
    MAX_DESCRIPTION_CHARS (then `truncated`).
    The hash is of the normalized text, so the same posting pasted or fetched
    twice gives the same snapshot.
    """
    kept: list[Paragraph] = []
    total = 0
    truncated = False
    pieces = (
        piece
        for raw in paragraphs
        if (text := _normalize(raw))
        for piece in _split_long(text)
    )
    for text in pieces:
        if len(kept) >= MAX_PARAGRAPHS or total + len(text) > MAX_DESCRIPTION_CHARS:
            truncated = True
            break
        kept.append(Paragraph(id=f"j{len(kept) + 1}", text=text))
        total += len(text)
    joined = "\n\n".join(p.text for p in kept)
    return Description(
        paragraphs=tuple(kept),
        truncated=truncated,
        content_hash=hashlib.sha256(joined.encode("utf-8")).hexdigest(),
    )


def posting_page(
    *,
    title: str,
    description: str,
    identifier: str | None = None,
    date_posted: str | None = None,
    company: str | None = None,
    location: str | None = None,
    remote: bool = False,
) -> str:
    """
    A minimal HTML page carrying one JSON-LD JobPosting, for sites whose job
    data isn't in the page as JSON-LD (oracle_jobs, job_sites): apply_page()
    then reads it like any other posting.
    """
    posting = {
        "@context": "https://schema.org",
        "@type": "JobPosting",
        "title": title,
        "description": description,
        "identifier": identifier,
        "datePosted": date_posted,
    }
    if company:
        posting["hiringOrganization"] = {"name": company}
    if location:
        posting["jobLocation"] = {"address": location}
    if remote:
        posting["jobLocationType"] = "TELECOMMUTE"
    # "</" can't end the script block early: JSON allows "<\\/".
    data = json.dumps(posting).replace("</", "<\\/")
    return (
        f"<html><head><title>{html_lib.escape(title)}</title>"
        f'<script type="application/ld+json">{data}</script></head><body></body></html>'
    )
