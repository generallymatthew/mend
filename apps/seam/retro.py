"""Thimble Retro inside the Thimble manager app (codename Loom).

A manager creates a team retro from the "Create a group session" button
and gets a short code. Team members open /join, type the code, and have a
private one-to-one interview with Thimble, driven by
../facilitator-thimble-retro-intake-system-prompt.md. Once at least one
person has confirmed their findings, the manager (and only the manager, by
the owner key returned at creation) can run the team-level pattern report,
driven by ../facilitator-thimble-retro-distillation-system-prompt.md. There
is no team-size minimum: the manager decides when enough people have taken
part. The distill prompt still only reports a point raised by at least two
people, so a one-person retro reports no patterns.

Ported from ../thimble-retro/server.py (the standalone prototype), with the
three gaps that kept it from going live closed:

- A retro is a server-issued code plus a secret owner key, not a free-text
  sprint name, so two teams can't collide and nobody but the creator can
  read the report.
- Confirmed findings are stored in the app's database (cases.db, or the
  in-memory db under SEAM_TEST_MODE), so a retro survives across requests
  and, off test mode, across restarts. Interview chat text is never stored:
  it lives in memory and is dropped after IDLE_TTL_SECONDS, same rule as
  the rest of the app.
- No unauthenticated reset endpoint.

What is stored per retro: its name, code, a hash of the owner key, open and
close times, each contributor's confirmed findings (summaries only, no
names, no chat), and the report once run. Findings are deleted when the
report is generated, so the report is the only thing that outlives it.
"""
import hashlib
import json
import logging
import os
import secrets
import sqlite3
import sys
import time
import uuid
from pathlib import Path
from typing import Callable

from anthropic import Anthropic
from fastapi import APIRouter, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse
from pydantic import BaseModel

ROOT = Path(__file__).parent
sys.path.insert(0, str(ROOT.parent.parent))  # usage_log.py
sys.path.insert(0, str(ROOT.parent))  # mend_intake.py
from mend_intake import call_facilitator, parse_signal_json  # noqa: E402
from usage_log import log_usage  # noqa: E402

INTAKE_PROMPT = (ROOT.parent / "facilitator-thimble-retro-intake-system-prompt.md").read_text()
DISTILL_PROMPT = (ROOT.parent / "facilitator-thimble-retro-distillation-system-prompt.md").read_text()
MODEL = os.environ.get("CLAUDE_MODEL", "claude-sonnet-5")

# No team-size minimum (removed 2026-12-13 at the user's request). The report
# only needs one confirmed interview, since there's nothing to distill from
# zero. Trade-off kept on record in thimble-retro-roadmap.md: with 3 or fewer
# people, a point 2 of them raised can often be traced back by elimination.

# No 0/O, 1/I/L: the code is read aloud and typed by hand.
CODE_ALPHABET = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"
CODE_LENGTH = 6
CLOSE_AFTER_SECONDS = {"3d": 3 * 86400, "7d": 7 * 86400, "manual": None}
IDLE_TTL_SECONDS = 30 * 60

# Public, LLM-backed endpoints (anyone with a code can start an interview),
# so they get their own per-IP cap.
RATE_LIMIT_MAX = int(os.environ.get("RETRO_RATE_LIMIT_MAX", "30"))
RATE_LIMIT_WINDOW = 60

logger = logging.getLogger("mend.loom")
router = APIRouter()
_db: Callable[[], sqlite3.Connection] | None = None
_client: Anthropic | None = None

# session_id -> {code, conversation, recorded, last_seen}. Never persisted.
_interviews: dict[str, dict] = {}
_rate_hits: dict[str, list[float]] = {}


def init(db_fn: Callable[[], sqlite3.Connection]) -> None:
    """Called once by server.py with its db() factory."""
    global _db
    _db = db_fn
    with _db() as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS retros (
                code TEXT PRIMARY KEY,
                owner_key_hash TEXT NOT NULL,
                name TEXT NOT NULL,
                created_at REAL NOT NULL,
                closes_at REAL,
                closed_at REAL,
                report TEXT,
                report_contributors INTEGER
            )""")
        conn.execute("""
            CREATE TABLE IF NOT EXISTS retro_contributions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                code TEXT NOT NULL,
                findings_json TEXT NOT NULL,
                created_at REAL NOT NULL
            )""")


def client() -> Anthropic | None:
    global _client
    if _client is None and os.environ.get("ANTHROPIC_API_KEY"):
        _client = Anthropic()
    return _client


def normalize_code(raw: str | None) -> str:
    return "".join(ch for ch in (raw or "").upper() if ch.isalnum())


def hash_key(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()


def new_code(conn: sqlite3.Connection) -> str:
    while True:
        code = "".join(secrets.choice(CODE_ALPHABET) for _ in range(CODE_LENGTH))
        if not conn.execute("SELECT 1 FROM retros WHERE code = ?", (code,)).fetchone():
            return code


def is_open(row: sqlite3.Row) -> bool:
    if row["closed_at"] is not None:
        return False
    return row["closes_at"] is None or time.time() < row["closes_at"]


def contributor_count(conn: sqlite3.Connection, code: str) -> int:
    return conn.execute("SELECT COUNT(*) FROM retro_contributions WHERE code = ?", (code,)).fetchone()[0]


def get_retro(conn: sqlite3.Connection, code: str) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM retros WHERE code = ?", (normalize_code(code),)).fetchone()


def owner_row(conn: sqlite3.Connection, code: str, request: Request) -> sqlite3.Row | None:
    """The retro, only if the request carries its owner key."""
    row = get_retro(conn, code)
    key = request.headers.get("x-retro-key", "")
    if row is None or not key or not secrets.compare_digest(row["owner_key_hash"], hash_key(key)):
        return None
    return row


def owner_view(conn: sqlite3.Connection, row: sqlite3.Row) -> dict:
    count = row["report_contributors"] if row["report"] is not None else contributor_count(conn, row["code"])
    return {
        "code": row["code"],
        "name": row["name"],
        "created_at": row["created_at"],
        "closes_at": row["closes_at"],
        "open": is_open(row),
        "contributors": count,
        "report": row["report"],
    }


def rate_limited(request: Request) -> JSONResponse | None:
    ip = request.client.host if request.client else "unknown"
    now = time.time()
    hits = [t for t in _rate_hits.get(ip, []) if now - t < RATE_LIMIT_WINDOW]
    if len(hits) >= RATE_LIMIT_MAX:
        return JSONResponse({"error": "Too many requests. Wait a minute and try again."}, status_code=429)
    hits.append(now)
    _rate_hits[ip] = hits
    return None


def purge_idle_interviews() -> None:
    cutoff = time.time() - IDLE_TTL_SECONDS
    for sid in [s for s, v in _interviews.items() if v["last_seen"] < cutoff]:
        _interviews.pop(sid, None)


# --- Manager side ---------------------------------------------------------

class RetroCreate(BaseModel):
    name: str
    close_after: str = "7d"


@router.post("/api/retros")
async def create_retro(body: RetroCreate):
    name = body.name.strip()[:80]
    if not name:
        return JSONResponse({"error": "Give the retro a name."}, status_code=400)
    if body.close_after not in CLOSE_AFTER_SECONDS:
        return JSONResponse({"error": "close_after must be 3d, 7d or manual"}, status_code=400)
    now = time.time()
    span = CLOSE_AFTER_SECONDS[body.close_after]
    owner_key = secrets.token_urlsafe(24)
    with _db() as conn:
        code = new_code(conn)
        conn.execute(
            "INSERT INTO retros (code, owner_key_hash, name, created_at, closes_at) VALUES (?, ?, ?, ?, ?)",
            (code, hash_key(owner_key), name, now, now + span if span else None),
        )
        row = get_retro(conn, code)
        return {**owner_view(conn, row), "owner_key": owner_key}


@router.get("/api/retros/{code}")
async def retro_status(code: str, request: Request):
    with _db() as conn:
        row = owner_row(conn, code, request)
        if row is None:
            return JSONResponse({"error": "not found"}, status_code=404)
        return owner_view(conn, row)


@router.post("/api/retros/{code}/close")
async def close_retro(code: str, request: Request):
    with _db() as conn:
        row = owner_row(conn, code, request)
        if row is None:
            return JSONResponse({"error": "not found"}, status_code=404)
        if row["closed_at"] is None:
            conn.execute("UPDATE retros SET closed_at = ? WHERE code = ?", (time.time(), row["code"]))
        return owner_view(conn, get_retro(conn, row["code"]))


@router.post("/api/retros/{code}/report")
async def run_report(code: str, request: Request):
    with _db() as conn:
        row = owner_row(conn, code, request)
        if row is None:
            return JSONResponse({"error": "not found"}, status_code=404)
        if row["report"] is not None:
            return owner_view(conn, row)
        contributions = [
            json.loads(r["findings_json"])
            for r in conn.execute("SELECT findings_json FROM retro_contributions WHERE code = ? ORDER BY id", (row["code"],))
        ]
    if not contributions:
        return JSONResponse({
            "error": "Nobody has finished an interview yet, so there's nothing to report.",
            "contributors": 0,
        }, status_code=409)
    report = await run_in_threadpool(distill_blocking, contributions)
    if report is None:
        return JSONResponse({"error": "The report couldn't be generated. Try again in a moment."}, status_code=502)
    with _db() as conn:
        # The report replaces the raw findings: once it exists, nothing
        # per-contributor is kept. Running it also closes the retro, so the
        # report can't later be diffed against a re-run to isolate one person.
        conn.execute(
            "UPDATE retros SET report = ?, report_contributors = ?, closed_at = COALESCE(closed_at, ?) WHERE code = ?",
            (report, len(contributions), time.time(), row["code"]),
        )
        conn.execute("DELETE FROM retro_contributions WHERE code = ?", (row["code"],))
        return owner_view(conn, get_retro(conn, row["code"]))


def distill_blocking(contributions: list[list[dict]]) -> str | None:
    c = client()
    if c is None:
        return None
    lines = []
    for i, findings in enumerate(contributions, start=1):
        lines.append(f"Contributor {i}:")
        for f in findings:
            lines.append(f"- ({f.get('sentiment', 'neutral')}) {f.get('summary', '')}"
                         + (f" [likely cause: {f.get('likely_cause')}]" if f.get("likely_cause") else ""))
    prompt = "\n".join(lines) + "\n\nProduce the team-level pattern report now, per your instructions."
    try:
        response = c.messages.create(model=MODEL, max_tokens=2048, system=DISTILL_PROMPT,
                                     messages=[{"role": "user", "content": prompt}])
    except Exception as e:
        print(f"[retro] distill failed: {e!r}", flush=True)
        return None
    log_usage("loom", "anthropic", MODEL, "distill_blocking",
              input_tokens=response.usage.input_tokens, output_tokens=response.usage.output_tokens)
    text = "".join(b.text for b in response.content if b.type == "text").strip()
    return text or None


# --- Team member side (public: exempt from the access gate) ---------------

@router.get("/api/join/{code}")
async def join_lookup(code: str, request: Request):
    if (limited := rate_limited(request)):
        return limited
    with _db() as conn:
        row = get_retro(conn, code)
    if row is None:
        return JSONResponse({"error": "That code doesn't match a session. Check it and try again."}, status_code=404)
    return {"code": row["code"], "kind": "retro", "name": row["name"], "open": is_open(row)}


@router.post("/api/join/{code}/start")
async def join_start(code: str, request: Request):
    if (limited := rate_limited(request)):
        return limited
    purge_idle_interviews()
    with _db() as conn:
        row = get_retro(conn, code)
    if row is None:
        return JSONResponse({"error": "That code doesn't match a session."}, status_code=404)
    if not is_open(row):
        return JSONResponse({"error": "This retro has closed."}, status_code=410)
    sid = uuid.uuid4().hex
    interview = {"code": row["code"], "conversation": [], "recorded": False, "last_seen": time.time()}
    _interviews[sid] = interview
    interview["conversation"].append({
        "role": "user",
        "content": f"(Begin the retro interview now, per your instructions. The sprint/project is: {row['name']}.)",
    })
    result = await run_in_threadpool(interview_turn, sid, interview)
    return {"session_id": sid, "name": row["name"], **result}


class JoinMessage(BaseModel):
    session_id: str
    text: str


@router.post("/api/join/message")
async def join_message(body: JoinMessage, request: Request):
    if (limited := rate_limited(request)):
        return limited
    interview = _interviews.get(body.session_id)
    if interview is None:
        return JSONResponse({"error": "This interview has expired. Start again with the code."}, status_code=404)
    text = body.text.strip()[:4000]
    if not text:
        return JSONResponse({"error": "empty message"}, status_code=400)
    interview["conversation"].append({"role": "user", "content": text})
    return await run_in_threadpool(interview_turn, body.session_id, interview)


def interview_turn(sid: str, interview: dict) -> dict:
    interview["last_seen"] = time.time()
    result = call_facilitator(client(), MODEL, INTAKE_PROMPT, interview["conversation"],
                              tag="loom_signal", app="loom", reply_kind="facilitator_reply", max_tokens=4096)
    parsed = parse_signal_json(result["signal"]) or {}
    done = False
    # Only findings the person explicitly confirmed are recorded (Phase 3
    # of the intake prompt); phase == "done" alone is not enough.
    if parsed.get("confirmed") is True and not interview["recorded"]:
        findings = [
            {k: f.get(k) for k in ("summary", "sentiment", "likely_cause")}
            for f in (parsed.get("findings") or []) if isinstance(f, dict)
        ]
        with _db() as conn:
            row = get_retro(conn, interview["code"])
            if row is not None and is_open(row):
                conn.execute(
                    "INSERT INTO retro_contributions (code, findings_json, created_at) VALUES (?, ?, ?)",
                    (interview["code"], json.dumps(findings), time.time()),
                )
        interview["recorded"] = True
    if interview["recorded"]:
        done = True
    # Never folded into findings, never reaches the report. Logged so an
    # operator can see it; there's no operator UI yet.
    escalation = parsed.get("escalation_flagged")
    if escalation and not interview.get("escalation_logged"):
        logger.warning("Retro escalation flagged, code=%s reason=%s", interview["code"],
                       (escalation or {}).get("reason") if isinstance(escalation, dict) else escalation)
        print(f"[retro] escalation flagged on {interview['code']}", flush=True)
        interview["escalation_logged"] = True
    if done:
        # Chat text isn't needed once findings are saved; drop it now
        # rather than waiting for the idle sweep.
        interview["conversation"] = interview["conversation"][-2:]
    return {"reply": result["reply"], "done": done}
