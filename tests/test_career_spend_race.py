# -*- coding: utf-8 -*-
"""
The spend cap under real concurrency: several processes reserving at once
against one WAL file database, which is how production runs (two uvicorn
workers, later the worker CLI). The in-memory test DB can't show this: it
has no file lock for BEGIN IMMEDIATE (see functions/career/spend.py).
"""

import os
import sqlite3
import subprocess
import sys
import textwrap
import uuid
from contextlib import closing
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

WORKER = textwrap.dedent(
    """
    import asyncio, sys
    from src.settings import settings, ModelPrice
    settings.career_ai_enabled = True
    settings.career_qualification_model = "test-model"
    settings.career_model_prices = {
        "test-model": ModelPrice(input_per_mtok=1.0, output_per_mtok=10.0)
    }
    settings.career_max_output_tokens = 1000
    settings.career_daily_ai_budget_usd = 0.044  # exactly 4 reservations
    from src.functions.career import spend
    from src.functions.module_access import ModuleUser

    user = ModuleUser(user_id=sys.argv[1], is_admin=True, timezone=None)

    async def main():
        results = await asyncio.gather(
            *[spend.reserve(user, "qualification", 3000) for _ in range(5)],
            return_exceptions=True,
        )
        unexpected = [
            repr(r) for r in results
            if not isinstance(r, (spend.Reservation, spend.SpendRefused))
        ]
        if unexpected:
            print("UNEXPECTED", unexpected)
            sys.exit(1)

    asyncio.run(main())
    """
)


def test_processes_racing_never_exceed_the_cap(tmp_path):
    env = {
        **os.environ,
        "DB_DRIVER": "sqlite",
        "DB_DIRECTORY": str(tmp_path),
        "DB_NAME": "race",
        "RELEASE_ENV": "test",
        "LOGGING_LEVEL": "ERROR",
        "PYTHONPATH": str(ROOT),
    }
    subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "head"],
        cwd=ROOT, env=env, check=True, capture_output=True,
    )  # fmt: skip
    db = tmp_path / "race.db"
    user_id = str(uuid.uuid4())
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute(
            "INSERT INTO users (pkid, user_name, is_active, is_admin, is_locked) "
            "VALUES (?, 'race', 1, 1, 0)",
            (user_id,),
        )
    script = tmp_path / "worker.py"
    script.write_text(WORKER)

    workers = [
        subprocess.Popen(
            [sys.executable, str(script), user_id],
            cwd=ROOT,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )  # fmt: skip
        for _ in range(4)
    ]
    for worker in workers:
        out, err = worker.communicate(timeout=120)
        assert worker.returncode == 0, (out.decode()[-500:], err.decode()[-1500:])

    with closing(sqlite3.connect(db)) as conn, conn:
        (reserved,) = conn.execute(
            "SELECT COUNT(*) FROM career_usage_ledger WHERE status = 'reserved'"
        ).fetchone()
    # 20 attempts at once, room for exactly 4.
    assert reserved == 4
