# -*- coding: utf-8 -*-
"""
Résumé check and worklist for gap-review facts (E9d,
docs/career/E9_RESUME_GAPS.md). No AI.

A fact added through gap review (E9c: source_ref "gap:<theme id>" in the
approved profile) counts as "on résumé" when every distinctive term of its
theme's label appears in the default approved résumé's extracted text.
Terms are lower-cased words with stop words and the gap-kind prefixes
("Weak fit:", ...) dropped, compared as whole words with a plural "s"
ignored, so "Java" doesn't match "JavaScript". The rule is deliberately
simple; the owner overrides it ("it's there, worded differently").

The check is computed on every page load, like the gap items themselves, so
uploading a résumé or changing the default re-checks with nothing to keep in
step. Only overrides are stored (CareerGapResumeOverrides), each for one
résumé: a new default résumé is checked again from scratch.
"""

import re
import uuid
from dataclasses import dataclass, field

from sqlalchemy import Select, delete
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from ...db_init import async_db
from ...db_tables import CareerGapResumeOverrides
from ..encrypt import decrypt_text
from . import resume_service
from .gap_facts import role_label
from .gap_service import GapReport, _themes
from .profile_service import profile_store

REF_PREFIX = "gap:"
_WORD = re.compile(r"[a-z0-9][a-z0-9+#]*")
_PREFIXES = ("weak fit:", "not enough evidence:", "education:")
STOP_WORDS = frozenset(
    """
    a an and any are as at be by for from has have in into is it its of on or
    our the their to with within experience experienced knowledge skills skill
    ability strong proven demonstrated years year working work using use plus
    preferred required equivalent including etc level
    """.split()
)


def _stem(word: str) -> str:
    if len(word) > 3 and word.endswith("s") and not word.endswith("ss"):
        return word[:-1]
    return word


def words(text: str) -> set[str]:
    return {_stem(w) for w in _WORD.findall(text.casefold())}


def terms(label: str) -> dict[str, str]:
    """
    The distinctive terms of a theme label: compared form -> the word as
    written, in order, without repeats.
    """
    text = label.casefold().strip()
    for prefix in _PREFIXES:
        if text.startswith(prefix):
            text = text[len(prefix) :]
            break
    found: dict[str, str] = {}
    for word in _WORD.findall(text):
        if word not in STOP_WORDS and len(word) > 1:
            found.setdefault(_stem(word), word)
    return found


def missing_terms(label: str, resume_words: set[str]) -> list[str] | None:
    """Words the résumé lacks; None when the label has no distinctive term."""
    wanted = terms(label)
    if not wanted:
        return None
    return [word for stem, word in wanted.items() if stem not in resume_words]


@dataclass(frozen=True)
class CheckedFact:
    fact_id: str
    role: str
    statement: str
    theme_label: str
    job_count: int
    missing: tuple[str, ...]  # terms not found; empty = found
    checkable: bool  # the label has terms to look for
    overridden: bool

    @property
    def on_resume(self) -> bool:
        return self.overridden or (self.checkable and not self.missing)


@dataclass
class Worklist:
    resume_label: str | None  # the default résumé checked against
    facts: list[CheckedFact] = field(default_factory=list)

    @property
    def todo(self) -> list[CheckedFact]:
        return [f for f in self.facts if not f.on_resume]

    @property
    def done(self) -> list[CheckedFact]:
        return [f for f in self.facts if f.on_resume]

    def todo_by_role(self) -> list[tuple[str, list[CheckedFact]]]:
        """Roles with the most-asked-for fact first; facts the same way."""
        by_role: dict[str, list[CheckedFact]] = {}
        for fact in sorted(self.todo, key=lambda f: -f.job_count):
            by_role.setdefault(fact.role, []).append(fact)
        return list(by_role.items())


async def _default_resume(user_id: str):
    summary = next(
        (r for r in await resume_service.list_resumes(user_id) if r.is_default), None
    )
    if summary is None:
        return None
    return await resume_service.get_resume(user_id, summary.pkid)


async def _overrides(user_id: str, resume_id: str) -> set[str]:
    async with async_db.get_db_session() as session:
        result = await session.execute(
            Select(CareerGapResumeOverrides.fact_id).where(
                CareerGapResumeOverrides.user_id == user_id,
                CareerGapResumeOverrides.resume_id == resume_id,
            )
        )
        return set(result.scalars().all())


def _gap_facts(profile) -> list[tuple[str, str, object]]:
    """(theme id, role label, fact) for each gap-review fact."""
    return [
        (fact.source_ref[len(REF_PREFIX) :], role_label(role), fact)
        for role in profile.employment
        for fact in role.facts
        if fact.source_ref and fact.source_ref.startswith(REF_PREFIX)
    ]


async def worklist(user_id: str, report: GapReport) -> Worklist:
    resume = await _default_resume(user_id)
    active = await profile_store.active_version(user_id)
    if resume is None:
        return Worklist(resume_label=None)
    result = Worklist(resume_label=resume.version_label)
    if active is None:
        return result
    resume_words = words(resume.extracted_text)
    overridden = await _overrides(user_id, resume.pkid)
    _, themes = await _themes(user_id)
    counts = {g.theme_id: g.job_count for g in report.groups if g.theme_id}
    for theme_id, role, fact in _gap_facts(active[1]):
        theme = themes.get(theme_id)
        # A theme merged away since: the fact's own words are what's left.
        label = decrypt_text(theme.encrypted_label) if theme else fact.statement
        missing = missing_terms(label, resume_words)
        result.facts.append(
            CheckedFact(
                fact_id=fact.id,
                role=role,
                statement=fact.statement,
                theme_label=label,
                job_count=counts.get(theme_id, 0),
                missing=tuple(missing or ()),
                checkable=missing is not None,
                overridden=fact.id in overridden,
            )
        )
    return result


async def set_override(user_id: str, fact_id: str, on: bool) -> bool:
    """
    Marks (or unmarks) a gap-review fact as covered by the default résumé.
    False when there is no default résumé or no such fact in the approved
    profile, so the route can 404.
    """
    resume = await _default_resume(user_id)
    active = await profile_store.active_version(user_id)
    if resume is None or active is None:
        return False
    if fact_id not in {fact.id for _, _, fact in _gap_facts(active[1])}:
        return False
    async with async_db.get_db_session() as session:
        if on:
            await session.execute(
                sqlite_insert(CareerGapResumeOverrides)
                .values(
                    pkid=str(uuid.uuid4()),
                    user_id=user_id,
                    fact_id=fact_id,
                    resume_id=resume.pkid,
                )
                .on_conflict_do_nothing(
                    index_elements=["user_id", "fact_id", "resume_id"]
                )
            )
        else:
            await session.execute(
                delete(CareerGapResumeOverrides).where(
                    CareerGapResumeOverrides.user_id == user_id,
                    CareerGapResumeOverrides.fact_id == fact_id,
                    CareerGapResumeOverrides.resume_id == resume.pkid,
                )
            )
        await session.commit()
    return True
