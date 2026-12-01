"""Shared test setup: every test runs against a throwaway DB.

DASHBOARD_DB is exported before any dashboard module is imported (they read
it at import time), and an autouse fixture wipes the tables between tests.
"""
import os
import sys
from pathlib import Path

DASH = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(DASH))

os.environ["DASHBOARD_DB"] = str(DASH / ".test_dashboard.db")

import pytest  # noqa: E402


@pytest.fixture(autouse=True)
def fresh_db():
    import database
    # Recreate from scratch: CREATE TABLE IF NOT EXISTS won't add new columns
    # to a DB file created by an older schema.
    if os.path.exists(os.environ["DASHBOARD_DB"]):
        os.remove(os.environ["DASHBOARD_DB"])
    database.init_db()
    yield
    conn = database.connect()
    try:
        for table in ("agents", "progress", "history", "achievements", "messages", "pings"):
            conn.execute("DELETE FROM %s" % table)
    finally:
        conn.close()
