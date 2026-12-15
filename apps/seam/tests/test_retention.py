"""Hermetic checks that nothing from a conversation outlives its session.

No model calls. Runs the real routes against the in-memory test db, plus a
backup of a throwaway db file.

    cd apps/seam && SEAM_TEST_MODE=true .venv/bin/python tests/test_retention.py
"""
import os
import sqlite3
import sys
import tempfile
import time
from pathlib import Path

os.environ["SEAM_TEST_MODE"] = "true"
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from fastapi.testclient import TestClient  # noqa: E402

import server  # noqa: E402

c = TestClient(server.app)
CONTENT_TABLES = ("cases", "case_sessions", "plan_steps", "meeting_sessions", "written_sessions")
BASE = {"conflict": "cases", "coaching": "cases", "meeting": "meeting-sessions", "written": "written-sessions"}
TURNS = [{"role": "user", "content": "SECRET about a report"}]


def rows() -> dict:
    with server.db() as conn:
        return {t: conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in CONTENT_TABLES}


def start(kind: str) -> str:
    r = c.post("/api/resolve-general", json={"type": kind, "turns": TURNS})
    assert r.status_code == 200, r.text
    id_ = r.json()["id"]
    if BASE[kind] == "cases":
        assert c.post(f"/api/cases/{id_}/plan", json={"text": "SECRET step"}).status_code == 200
    return id_


def assert_gone(kind: str, id_: str) -> None:
    assert c.get(f"/api/{BASE[kind]}/{id_}").status_code == 404
    assert c.post(f"/api/{BASE[kind]}/{id_}/messages", json={"content": "hi"}).status_code == 404
    assert not any(id_ in d for d in (server.CONVERSATIONS, server.MEETING_CONVERSATIONS,
                                      server.WRITTEN_CONVERSATIONS, server._LAST_TOUCHED))


# Ending a session deletes its text and rows, and leaves other sessions alone
for kind in BASE:
    ended, other = start(kind), start(kind)
    assert c.post(f"/api/{BASE[kind]}/{ended}/end").status_code == 200
    assert_gone(kind, ended)
    assert c.get(f"/api/{BASE[kind]}/{other}").status_code == 200
    c.post(f"/api/{BASE[kind]}/{other}/end")
assert not any(rows().values()), rows()

# The idle sweep deletes a session that never got a message or an /end call
for kind in BASE:
    idle, fresh = start(kind), start(kind)
    server._LAST_TOUCHED[idle] = time.time() - server.IDLE_TTL_SECONDS - 1
    server.purge_idle_conversations()
    assert_gone(kind, idle)
    assert c.get(f"/api/{BASE[kind]}/{fresh}").status_code == 200
    server.forget_conversation(fresh)
assert not any(rows().values()), rows()

# Event counts are kept
with server.db() as conn:
    assert conn.execute("SELECT COUNT(*) FROM session_events").fetchone()[0] == 16

# A backup taken mid-session carries none of it
with tempfile.TemporaryDirectory() as tmp:
    server.TEST_MODE, server.DB_FILE, server.BACKUP_DIR = False, Path(tmp) / "t.db", Path(tmp) / "b"
    server.init_db()
    live = start("conflict")
    dest = server.backup_db_once()
    assert b"SECRET" not in dest.read_bytes()
    assert b"SECRET" in server.DB_FILE.read_bytes()
    conn = sqlite3.connect(dest)
    assert conn.execute("SELECT COUNT(*) FROM session_events").fetchone()[0] == 1
    conn.close()
    server.forget_conversation(live)
    assert b"SECRET" not in server.DB_FILE.read_bytes()

print("test_retention: all passed")
