# -*- coding: utf-8 -*-
"""
AC-33: the career migrations leave existing data alone, in both directions.

A file database is built at the pre-career baseline revision, filled with
synthetic users/notes/links/about rows, upgraded to head, then downgraded
again. Runs `alembic` as a subprocess (as the Docker CMD does), so it
uses the real migration files and a real SQLite file, not the in-memory test DB.
"""

import os
import re
import sqlite3
from contextlib import closing
import subprocess
import sys
import uuid
from pathlib import Path

from src import db_tables

ROOT = Path(__file__).resolve().parents[1]
BASELINE = "93c7e052d8d6"
KEPT = ("users", "notes", "web_links", "about_page")


def _env(tmp_path):
    return {
        **os.environ,
        "DB_DRIVER": "sqlite",
        "DB_DIRECTORY": str(tmp_path),
        "DB_NAME": "upgrade",
        "RELEASE_ENV": "test",
        "LOGGING_LEVEL": "ERROR",
        "PYTHONPATH": str(ROOT),
    }


def _alembic(tmp_path, *args, check=True):
    result = subprocess.run(
        [sys.executable, "-m", "alembic", *args],
        cwd=ROOT, env=_env(tmp_path), capture_output=True, text=True,
        timeout=120,
    )  # fmt: skip
    if check:
        assert result.returncode == 0, (
            args,
            result.stdout[-800:],
            result.stderr[-1500:],
        )
    return result


def _head(tmp_path):
    out = _alembic(tmp_path, "heads").stdout
    found = re.findall(r"^([0-9a-f]{12})\b", out, re.MULTILINE)
    assert len(found) == 1, out
    return found[0]


def _tables(db):
    with closing(sqlite3.connect(db)) as conn, conn:
        return {
            row[0]
            for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }


def _counts(db):
    with closing(sqlite3.connect(db)) as conn, conn:
        return {
            t: conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in KEPT
        }


def _pkids(db):
    with closing(sqlite3.connect(db)) as conn, conn:
        return {
            t: sorted(r[0] for r in conn.execute(f"SELECT pkid FROM {t}")) for t in KEPT
        }


def _seed_baseline(db):
    """Rows for each baseline table; columns are the NOT NULL ones in 93c7e052d8d6."""
    user_id = str(uuid.uuid4())
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute(
            "INSERT INTO users (pkid, user_name, is_active, is_admin, is_locked) "
            "VALUES (?, 'upgrade-user', 1, 1, 0)",
            (user_id,),
        )
        for n in range(2):
            conn.execute(
                "INSERT INTO notes (pkid, _note, user_id) VALUES (?, ?, ?)",
                (str(uuid.uuid4()), b"dummy-encrypted-bytes-%d" % n, user_id),
            )
            conn.execute(
                "INSERT INTO web_links (pkid, title, url, user_id) VALUES (?, ?, ?, ?)",
                (str(uuid.uuid4()), f"Link {n}", f"https://example.com/{n}", user_id),
            )
        conn.execute(
            "INSERT INTO about_page (pkid, content) VALUES (?, 'Synthetic about')",
            (str(uuid.uuid4()),),
        )


def _career_tables():
    return {
        t.name
        for t in db_tables.async_db.Base.metadata.tables.values()
        if t.name.startswith("career_")
    }


def test_upgrade_keeps_existing_data_and_downgrade_removes_career(tmp_path):
    db = tmp_path / "upgrade.db"
    _alembic(tmp_path, "upgrade", BASELINE)
    assert not {t for t in _tables(db) if t.startswith("career_")}
    _seed_baseline(db)
    before_counts, before_ids = _counts(db), _pkids(db)
    assert before_counts == {
        "users": 1, "notes": 2, "web_links": 2, "about_page": 1
    }  # fmt: skip

    _alembic(tmp_path, "upgrade", "head")
    assert _counts(db) == before_counts
    assert _pkids(db) == before_ids
    career = _career_tables()
    assert career
    assert career <= _tables(db)
    with closing(sqlite3.connect(db)) as conn, conn:
        versions = conn.execute("SELECT version_num FROM alembic_version").fetchall()
    assert versions == [(_head(tmp_path),)]
    assert _alembic(tmp_path, "check", check=False).returncode == 0

    _alembic(tmp_path, "downgrade", BASELINE)
    assert not {t for t in _tables(db) if t.startswith("career_")}
    assert _counts(db) == before_counts
    assert _pkids(db) == before_ids


def test_upgrading_a_database_already_at_head_is_a_no_op(tmp_path):
    db = tmp_path / "upgrade.db"
    _alembic(tmp_path, "upgrade", BASELINE)
    _seed_baseline(db)
    _alembic(tmp_path, "upgrade", "head")
    counts, ids, tables = _counts(db), _pkids(db), _tables(db)

    again = _alembic(tmp_path, "upgrade", "head")
    assert again.returncode == 0
    assert _counts(db) == counts
    assert _pkids(db) == ids
    assert _tables(db) == tables
