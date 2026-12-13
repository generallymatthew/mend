"""Hermetic checks for the team retro flow in ../retro.py.

No model calls: the facilitator and the distill step are stubbed. Runs the
real routes through FastAPI's TestClient against the in-memory test db.

    cd apps/seam && SEAM_TEST_MODE=true .venv/bin/python tests/test_retro.py
"""
import json
import os
import sys
from pathlib import Path

os.environ["SEAM_TEST_MODE"] = "true"
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from fastapi.testclient import TestClient  # noqa: E402

import retro  # noqa: E402
import server  # noqa: E402

calls = {"n": 0}


def fake_facilitator(client, model, prompt, conversation, **kw):
    """First reply opens; any user message containing 'yes' confirms."""
    calls["n"] += 1
    last = conversation[-1]["content"]
    confirmed = "yes" in last.lower()
    signal = {"phase": "done" if confirmed else "open_account",
              "findings": [{"summary": "Reviews were slow", "sentiment": "negative",
                            "likely_cause": "one reviewer", "name": "should be dropped"}],
              "confirmed": confirmed, "escalation_flagged": None}
    conversation.append({"role": "assistant", "content": "ok"})
    return {"reply": "Thanks." if confirmed else "How did it go?", "signal": json.dumps(signal)}


retro.call_facilitator = fake_facilitator
retro.distill_blocking = lambda contributions: f"Report from {len(contributions)} people"
c = TestClient(server.app)


def interview(code: str, confirm: bool = True) -> dict:
    r = c.post(f"/api/join/{code}/start")
    assert r.status_code == 200, r.text
    sid = r.json()["session_id"]
    r = c.post("/api/join/message", json={"session_id": sid, "text": "yes, that's right" if confirm else "it was fine"})
    assert r.status_code == 200, r.text
    return r.json()


# Create
r = c.post("/api/retros", json={"name": "Sprint 14", "close_after": "7d"})
assert r.status_code == 200, r.text
made = r.json()
code, key = made["code"], made["owner_key"]
assert len(code) == 6 and made["contributors"] == 0 and made["open"]
H = {"X-Retro-Key": key}

# Owner-only endpoints refuse without, or with a wrong, key
assert c.get(f"/api/retros/{code}").status_code == 404
assert c.get(f"/api/retros/{code}", headers={"X-Retro-Key": "nope"}).status_code == 404
assert c.post(f"/api/retros/{code}/report").status_code == 404

# Public lookup works with spacing and lower case, and leaks no counts
r = c.get(f"/api/join/{code[:3].lower()} {code[3:]}")
assert r.status_code == 200 and r.json()["name"] == "Sprint 14" and "contributors" not in r.json(), r.text
assert c.get("/api/join/ZZZZZZ").status_code == 404

# Unconfirmed interview records nothing; confirmed ones count once each
assert interview(code, confirm=False)["done"] is False
assert c.get(f"/api/retros/{code}", headers=H).json()["contributors"] == 0

# Report refused only when nobody has confirmed an interview (no team-size minimum)
r = c.post(f"/api/retros/{code}/report", headers=H)
assert r.status_code == 409 and r.json()["contributors"] == 0, r.text
assert "min_contributors" not in c.get(f"/api/retros/{code}", headers=H).json()
for _ in range(3):
    assert interview(code)["done"] is True
assert c.get(f"/api/retros/{code}", headers=H).json()["contributors"] == 3

# Only the allowed finding fields are stored
with server.db() as conn:
    stored = json.loads(conn.execute("SELECT findings_json FROM retro_contributions WHERE code = ?", (code,)).fetchone()[0])
assert set(stored[0]) == {"summary", "sentiment", "likely_cause"}, stored

# With 3 people the report runs, closes the retro, and deletes findings
r = c.post(f"/api/retros/{code}/report", headers=H)
assert r.status_code == 200, r.text
v = r.json()
assert v["report"] == "Report from 3 people" and v["contributors"] == 3 and not v["open"], v
with server.db() as conn:
    assert conn.execute("SELECT COUNT(*) FROM retro_contributions WHERE code = ?", (code,)).fetchone()[0] == 0
assert c.post(f"/api/join/{code}/start").status_code == 410

# A one-person retro can run its report too
r = c.post("/api/retros", json={"name": "Solo", "close_after": "7d"})
code1, key1 = r.json()["code"], r.json()["owner_key"]
interview(code1)
r = c.post(f"/api/retros/{code1}/report", headers={"X-Retro-Key": key1})
assert r.status_code == 200 and r.json()["report"] == "Report from 1 people", r.text

# Manual close stops new interviews
r = c.post("/api/retros", json={"name": "Q3 launch", "close_after": "manual"})
code2, key2 = r.json()["code"], r.json()["owner_key"]
assert r.json()["closes_at"] is None
assert c.post(f"/api/retros/{code2}/close", headers={"X-Retro-Key": key2}).json()["open"] is False
assert c.post(f"/api/join/{code2}/start").status_code == 410

# Bad input
assert c.post("/api/retros", json={"name": "  "}).status_code == 400
assert c.post("/api/retros", json={"name": "x", "close_after": "2y"}).status_code == 400

# Join page is served
assert c.get("/join").status_code == 200

print("all retro checks passed")
