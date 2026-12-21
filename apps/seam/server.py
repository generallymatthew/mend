#!/usr/bin/env python3
"""
Local prototype of the Mend seam conversation: a manager thinking
through a specific conflict case involving their direct report(s), driven by
../facilitator-case-plan-system-prompt.md ("Thimble"). Text only, no voice --
see ../thimble for the voice-memo + TTS pattern if voice gets added here
later.

Nothing about a conversation outlives its session. The chat text lives only
in this process's memory (`CONVERSATIONS`, keyed by case id). What Thimble
derives from it (the case summary, plan steps, meeting strategy, written
title/preview) is held in SQLite while the session is open, then deleted
together with the chat text by forget_conversation(): when the session is
ended, when the tab closes, or after 30 idle minutes. Only content-free event
counts (session_events) are kept longer.

On disk (SEAM_TEST_MODE off), a crash or restart mid-session leaves that
session's rows in cases.db, because the idle sweep tracks ids in memory.
Production runs with SEAM_TEST_MODE=true, where a restart clears everything.

With SEAM_TEST_MODE=true, that case/plan storage moves off disk entirely:
the "cases.db" above becomes a SQLite database that lives only in this
process's RAM (a shared-cache `:memory:` database), so restarting the
process -- or a redeploy -- drops every case and plan step along with the
conversation text. Used for the tester round, where testers are told
nothing they enter is kept.

Run:
    pip install -r requirements.txt
    export ANTHROPIC_API_KEY=...   # your own key, set in your shell/.env, never pasted into chat
    uvicorn server:app --reload --port 8426
"""
import asyncio
import json
import os
import re
import secrets
import smtplib
import sqlite3
import tempfile
import threading
import time
import traceback
import uuid
from email.message import EmailMessage
from pathlib import Path

import gspread
import httpx
from anthropic import Anthropic
from dotenv import load_dotenv
from fastapi import FastAPI, Request, UploadFile
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from google.auth.transport.requests import AuthorizedSession
from google.oauth2.service_account import Credentials as GoogleCredentials
from pydantic import BaseModel

ROOT = Path(__file__).parent
load_dotenv(ROOT / ".env")
SYSTEM_PROMPT_FILE = ROOT.parent / (
    "facilitator-case-plan-system-prompt-minimal.md"
    if os.environ.get("SEAM_MINIMAL_PROMPT", "").lower() in ("1", "true", "yes")
    else "facilitator-case-plan-system-prompt.md"
)
GENERAL_SYSTEM_PROMPT_FILE = ROOT.parent / "facilitator-general-system-prompt.md"
COACHING_SYSTEM_PROMPT_FILE = ROOT.parent / "facilitator-manager-coaching-system-prompt.md"
TONE_CHECK_SYSTEM_PROMPT_FILE = ROOT.parent / "facilitator-tone-check-system-prompt.md"
MEETING_STRATEGY_SYSTEM_PROMPT_FILE = ROOT.parent / "facilitator-meeting-strategy-system-prompt.md"
FIRST_REPLY_SYSTEM_PROMPT_FILE = ROOT.parent / "facilitator-first-reply-system-prompt.md"
DB_FILE = ROOT / "cases.db"
TEST_MODE = os.environ.get("SEAM_TEST_MODE", "").lower() in ("1", "true", "yes")
# Shared-cache in-memory DB: every sqlite3.connect() to this name within the
# process sees the same data, as long as at least one connection stays open
# (hence _TEST_DB_KEEPALIVE below) -- nothing ever touches disk.
TEST_DB_URI = "file:seam_test_db?mode=memory&cache=shared"
MODEL = "claude-sonnet-5"
JOINT_SESSION_BASE_URL = os.environ.get("JOINT_SESSION_BASE_URL", "http://localhost:8421")

client = Anthropic() if os.environ.get("ANTHROPIC_API_KEY") else None

# Push-to-talk dictation for text entries -- local Whisper only, one-shot
# (record, release, transcribe, drop text into the field; never auto-sent).
# Deliberately not the full live-conversation pipeline apps/thimble
# built (VAD, partial/streaming transcripts, Deepgram): this just needs to
# turn one short clip into text. See thimble/server.py's own
# get_whisper/transcribe_file for the pattern this mirrors.
WHISPER_MODEL_NAME = os.environ.get("WHISPER_MODEL", "tiny.en")
WHISPER_CPU_THREADS = int(os.environ.get("WHISPER_CPU_THREADS", str(os.cpu_count() or 4)))
_whisper_model = None


def get_whisper():
    global _whisper_model
    if _whisper_model is None:
        from faster_whisper import WhisperModel
        _whisper_model = WhisperModel(
            WHISPER_MODEL_NAME, device="cpu", compute_type="int8", cpu_threads=WHISPER_CPU_THREADS,
        )
    return _whisper_model


def transcribe_file(path: str) -> str:
    """Synchronous, CPU-bound -- always call via run_in_threadpool from a
    route handler, never directly."""
    model = get_whisper()
    segments, _info = model.transcribe(path, beam_size=1)
    return " ".join(seg.text.strip() for seg in segments).strip()


def load_system_prompt(path: Path) -> str:
    text = path.read_text()
    match = re.search(r"```\n(.*?)\n```", text, re.S)
    if not match:
        raise RuntimeError(f"couldn't find fenced system prompt in {path}")
    return match.group(1)


SYSTEM_PROMPT = load_system_prompt(SYSTEM_PROMPT_FILE)
GENERAL_SYSTEM_PROMPT = load_system_prompt(GENERAL_SYSTEM_PROMPT_FILE)
COACHING_SYSTEM_PROMPT = load_system_prompt(COACHING_SYSTEM_PROMPT_FILE)
TONE_CHECK_SYSTEM_PROMPT = load_system_prompt(TONE_CHECK_SYSTEM_PROMPT_FILE)
MEETING_STRATEGY_SYSTEM_PROMPT = load_system_prompt(MEETING_STRATEGY_SYSTEM_PROMPT_FILE)
FIRST_REPLY_SYSTEM_PROMPT = load_system_prompt(FIRST_REPLY_SYSTEM_PROMPT_FILE)

# The tone-check track can only answer inside its JSON block, so it needs
# telling where the read goes.
WRITTEN_FIRST_REPLY_NOTE = """

In this track, your whole answer is still the single <tone_check> block, except for the serious situations described above. The read and the question go in `feedback`, and the message they can send goes in `rewrite`. Skip the question if the rewrite works without the answer. If they pasted a message they received, read the person who sent it. If they pasted their own draft, read the person who will receive it, and still say how the draft comes across. `rewrite` must be ready to send: no blanks or placeholders like [Name], and nothing about what happened that the manager didn't tell you. If they only said "it wasn't decided," the rewrite can say "I don't think this was decided"; it can't say they checked the thread, raised it as a question, or discussed options."""


MEETING_FIRST_REPLY_NOTE = """

In this track, if they've named who will be in the meeting and that those people want different things, that is enough: give the read of what the sides are protecting now, then ask your one question. Only ask first if you don't know who is involved or what the meeting is about."""


def with_first_reply(system_prompt: str, conversation: list[dict], extra: str = "") -> str:
    """Adds the first-reply instructions while the manager is on their first
    or second message. Two, not one, because a first message can be too thin
    to say anything useful about (see the prompt file)."""
    user_turns = sum(1 for m in conversation if m["role"] == "user" and not m.get("hidden"))
    if user_turns > 2:
        return system_prompt
    return f"{system_prompt}\n\n{FIRST_REPLY_SYSTEM_PROMPT}{extra}"

# Which system prompt a "cases" row's conversation uses, keyed by its kind
# column -- "conflict" rows (adjacent dispute, case-plan prompt, can offer a
# peer hand-off) and "coaching" rows (manager rehearsing a conversation with
# their own report, manager-coaching prompt, never a hand-off) share the same
# table/endpoints/control-block schema, they just load different personas.
CASE_SYSTEM_PROMPTS = {"conflict": SYSTEM_PROMPT, "coaching": COACHING_SYSTEM_PROMPT}

# A router, not a facilitator persona, so it stays inline here rather than
# in its own reviewable prompt file like the ones above.
CLASSIFY_SYSTEM_PROMPT = """Decide which one of four kinds of help the manager is asking for, from what they've said so far. Reply with exactly one lowercase word, nothing else:
conflict -- tension or friction involving their direct report and someone else (a peer, another team, or another of their reports), OR a more diffuse sense that something's off with the team or a relationship even before any specific incident or person is named -- the manager is adjudicating or trying to understand friction or distance between people, not delivering feedback themselves. A manager describing specific observed behavior (people going quiet, less openness, a shift in how the team acts around them) is enough to classify this as conflict even with no named person or incident yet; don't require a clean two-party dispute before routing here.
coaching -- a hard conversation the manager themselves needs to have, with anyone: a performance or conduct conversation with one of their reports, addressing their whole team about something difficult (people worried about layoffs, a reorg, bad news, morale dropping), or raising something hard with their own boss. They are the one who has to say something difficult, not mediate between others. Team-wide worry driven by outside pressure like layoffs goes here, not under conflict, even when it shows up as an off feeling in team meetings.
meeting -- preparing strategy or approach for a meeting they're walking into (a planning meeting, a negotiation, a cross-team sync), where the hard part is the meeting's dynamics rather than delivering difficult news themselves.
written -- help answering or drafting a specific message, email, or reply.
unsure -- genuinely can't tell yet from what they've said."""

# In-memory conversation text per case id -- a prototype, not a persistence
# layer. See module docstring: only the anchor + plan (below, in SQLite)
# survive a restart.
CONVERSATIONS: dict[str, list[dict]] = {}

# Same "chat text never persists" treatment, for meeting-strategy sessions.
# The strategy_text itself (meeting_sessions table) lasts as long as the
# session does; see forget_conversation.
MEETING_CONVERSATIONS: dict[str, list[dict]] = {}

# Same treatment again, for written (tone-check) sessions, whose short
# title/preview (written_sessions table) goes when the session does. A session's row isn't written until
# its first exchange completes -- see post_written_message -- so a draft
# abandoned before any reply never shows up anywhere.
WRITTEN_CONVERSATIONS: dict[str, list[dict]] = {}

# In-memory per-case name roster (name.lower() -> {"name", "slot", "descriptor"}),
# same "never touches disk" treatment as CONVERSATIONS -- a real name the
# manager types is exactly the kind of thing that must never reach cases.db.
# Used only to redact the manager's own messages for display (see
# redact_names below); never consulted when building what the model itself
# sees, which still gets the raw conversation for real continuity.
ROSTERS: dict[str, dict[str, dict]] = {}

# Last-activity timestamp per id, shared across the three conversation dicts
# above (ids are uuid4, so no collision risk between a case/meeting/written
# session). Backs the idle purge below -- the safety net for when a tab
# crashes or the manager just walks away without the pagehide beacon
# (see /api/cases/{case_id}/end) ever firing.
_LAST_TOUCHED: dict[str, float] = {}

IDLE_TTL_SECONDS = 30 * 60


def touch(id_: str) -> None:
    _LAST_TOUCHED[id_] = time.time()


def forget_conversation(id_: str) -> None:
    """Delete everything held for one id: the conversation text, its name
    roster (if any), and the rows derived from it (case summary, plan steps,
    meeting strategy, written title/preview). Used both by the idle sweep and
    by the explicit end-of-session beacon. session_events rows stay: they
    are counts and never contain what anyone said."""
    CONVERSATIONS.pop(id_, None)
    MEETING_CONVERSATIONS.pop(id_, None)
    WRITTEN_CONVERSATIONS.pop(id_, None)
    ROSTERS.pop(id_, None)
    with db() as conn:
        conn.execute("DELETE FROM plan_steps WHERE case_id = ?", (id_,))
        conn.execute("DELETE FROM case_sessions WHERE case_id = ?", (id_,))
        conn.execute("DELETE FROM cases WHERE id = ?", (id_,))
        conn.execute("DELETE FROM meeting_sessions WHERE id = ?", (id_,))
        conn.execute("DELETE FROM written_sessions WHERE id = ?", (id_,))
    # Last, so a failed delete is retried by the next sweep.
    _LAST_TOUCHED.pop(id_, None)


def purge_idle_conversations() -> None:
    """Evict any id that's been idle past IDLE_TTL_SECONDS. Runs on each
    incoming message and once a minute (idle_sweep_loop), so the limit holds
    even when nobody else is using the app. Covers the case where the browser never
    gets to send the end-of-session beacon (crash, dead wifi, abandoned
    tab)."""
    now = time.time()
    stale = [id_ for id_, last in _LAST_TOUCHED.items() if now - last > IDLE_TTL_SECONDS]
    for id_ in stale:
        forget_conversation(id_)


async def idle_sweep_loop() -> None:
    while True:
        await asyncio.sleep(60)
        try:
            purge_idle_conversations()
        except Exception:
            print("[idle-sweep] failed, will retry:", flush=True)
            traceback.print_exc()


def merge_names(case_id: str, names: list[dict] | None) -> None:
    if not names:
        return
    roster = ROSTERS.setdefault(case_id, {})
    for entry in names:
        name = (entry.get("name") or "").strip()
        slot = entry.get("slot")
        if not name or not slot:
            continue
        key = name.lower()
        existing = roster.get(key)
        if existing:
            # Slot is sticky once assigned -- even if the model wobbles on
            # which letter a name gets later, the display stays consistent.
            if entry.get("descriptor"):
                existing["descriptor"] = entry["descriptor"]
        else:
            roster[key] = {"name": name, "slot": slot, "descriptor": entry.get("descriptor") or ""}


def redact_names(text: str, case_id: str) -> str:
    roster = ROSTERS.get(case_id)
    if not roster or not text:
        return text
    # Longest name first so e.g. "Dave" doesn't get replaced inside "Dave Jr."
    # before the longer form has a chance to match.
    for key in sorted(roster, key=len, reverse=True):
        info = roster[key]
        pattern = re.compile(r"\b" + re.escape(info["name"]) + r"\b", re.IGNORECASE)
        text = pattern.sub(f"Employee {info['slot']}", text)
    return text


def roster_for_case(case_id: str) -> dict:
    return {f"Employee {info['slot']}": info["descriptor"] for info in ROSTERS.get(case_id, {}).values()}


# --- Storage ---------------------------------------------------------------

BACKUP_DIR = ROOT / "backups"
BACKUP_INTERVAL_SECONDS = 6 * 60 * 60
BACKUP_KEEP = 28  # ~1 week at the 6h interval
# Never copied into a backup: these hold what people talked about, and a
# backup would outlive the deletion the app promises.
BACKUP_EXCLUDED_TABLES = (
    "plan_steps", "case_sessions", "cases", "meeting_sessions",
    "written_sessions",
)


def backup_db_once() -> Path | None:
    """Copy cases.db to backups/ via sqlite3's own backup API (safe to run
    against a live db, unlike a plain file copy) and prune to BACKUP_KEEP.
    No-op in TEST_MODE, where cases.db is an in-memory db with nothing on
    disk to copy."""
    if TEST_MODE or not DB_FILE.exists():
        return None
    BACKUP_DIR.mkdir(exist_ok=True)
    dest = BACKUP_DIR / f"cases_{time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())}.db"
    src_conn = sqlite3.connect(DB_FILE)
    try:
        dest_conn = sqlite3.connect(dest)
        try:
            src_conn.backup(dest_conn)
            for table in BACKUP_EXCLUDED_TABLES:
                dest_conn.execute(f"DELETE FROM {table}")
            dest_conn.commit()
            dest_conn.execute("VACUUM")  # deleted rows stay readable in the file otherwise
        finally:
            dest_conn.close()
    finally:
        src_conn.close()
    for old in sorted(BACKUP_DIR.glob("cases_*.db"))[:-BACKUP_KEEP]:
        old.unlink()
    return dest


async def run_backup_cycle() -> None:
    """Local backup, then (independently -- one failing shouldn't block the
    other) a copy of it up to Drive, since Render's own disk is wiped on
    redeploy and a local-only backup wouldn't survive that."""
    dest = None
    try:
        dest = await run_in_threadpool(backup_db_once)
    except Exception:
        print("[backup] local cases.db backup failed:", flush=True)
        traceback.print_exc()
    if dest is not None:
        try:
            await run_in_threadpool(upload_backup_to_drive, dest)
        except Exception:
            print("[backup] Drive upload failed:", flush=True)
            traceback.print_exc()


async def backup_db_loop() -> None:
    while True:
        await asyncio.sleep(BACKUP_INTERVAL_SECONDS)
        await run_backup_cycle()


def db() -> sqlite3.Connection:
    if TEST_MODE:
        conn = sqlite3.connect(TEST_DB_URI, uri=True)
    else:
        conn = sqlite3.connect(DB_FILE)
        conn.execute("PRAGMA secure_delete = ON")  # overwrite deleted rows on disk
    conn.row_factory = sqlite3.Row
    return conn


# Keeps the shared-cache in-memory DB alive between requests -- if the last
# connection to it closed, the data would vanish. Never closed on purpose.
_TEST_DB_KEEPALIVE = db() if TEST_MODE else None


def init_db():
    with db() as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS cases (
                id TEXT PRIMARY KEY,
                status TEXT NOT NULL DEFAULT 'open',
                kind TEXT NOT NULL DEFAULT 'conflict',
                stage TEXT,
                title TEXT,
                tension_summary TEXT,
                last_action TEXT,
                next_action TEXT,
                floor_triggered TEXT,
                handoff_ready INTEGER NOT NULL DEFAULT 0,
                handoff_code TEXT,
                closing_check_result TEXT,
                closing_check_want TEXT,
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL
            )
        """)
        existing_cols = {row["name"] for row in conn.execute("PRAGMA table_info(cases)")}
        if "kind" not in existing_cols:
            conn.execute("ALTER TABLE cases ADD COLUMN kind TEXT NOT NULL DEFAULT 'conflict'")
        if "handoff_ready" not in existing_cols:
            conn.execute("ALTER TABLE cases ADD COLUMN handoff_ready INTEGER NOT NULL DEFAULT 0")
        if "handoff_code" not in existing_cols:
            conn.execute("ALTER TABLE cases ADD COLUMN handoff_code TEXT")
        if "title" not in existing_cols:
            conn.execute("ALTER TABLE cases ADD COLUMN title TEXT")
        if "closing_check_result" not in existing_cols:
            conn.execute("ALTER TABLE cases ADD COLUMN closing_check_result TEXT")
        if "closing_check_want" not in existing_cols:
            conn.execute("ALTER TABLE cases ADD COLUMN closing_check_want TEXT")
        # A case is a recurring arc (a pairing, or a team's retro/critique
        # cadence); a case_sessions row is one discrete live session inside
        # it -- see IDEAS.md's 2026-11-11 "Suture/Loom convergence..." entry.
        # Deliberately additive, not a move: `cases`' own tension_summary/
        # last_action/next_action/closing_check_* columns above are left in
        # place and keep being written exactly as before (facilitator_reply
        # mirrors the same update into both), so nothing that already reads
        # a case's fields directly breaks. `current_session_id` is the only
        # new column on `cases` itself.
        if "current_session_id" not in existing_cols:
            conn.execute("ALTER TABLE cases ADD COLUMN current_session_id TEXT")
        conn.execute("""
            CREATE TABLE IF NOT EXISTS case_sessions (
                id TEXT PRIMARY KEY,
                case_id TEXT NOT NULL REFERENCES cases(id),
                status TEXT NOT NULL DEFAULT 'open',
                tension_summary TEXT,
                last_action TEXT,
                next_action TEXT,
                closing_check_result TEXT,
                closing_check_want TEXT,
                started_at REAL NOT NULL,
                ended_at REAL,
                updated_at REAL NOT NULL
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS plan_steps (
                id TEXT PRIMARY KEY,
                case_id TEXT NOT NULL REFERENCES cases(id),
                text TEXT NOT NULL,
                done INTEGER NOT NULL DEFAULT 0,
                note TEXT,
                position INTEGER NOT NULL,
                added_by TEXT NOT NULL DEFAULT 'user',
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL
            )
        """)
        existing_step_cols = {row["name"] for row in conn.execute("PRAGMA table_info(plan_steps)")}
        if "added_by" not in existing_step_cols:
            conn.execute("ALTER TABLE plan_steps ADD COLUMN added_by TEXT NOT NULL DEFAULT 'user'")
        if "session_id" not in existing_step_cols:
            conn.execute("ALTER TABLE plan_steps ADD COLUMN session_id TEXT REFERENCES case_sessions(id)")
        conn.execute("""
            CREATE TABLE IF NOT EXISTS meeting_sessions (
                id TEXT PRIMARY KEY,
                title TEXT,
                goal_summary TEXT,
                strategy_text TEXT,
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS written_sessions (
                id TEXT PRIMARY KEY,
                title TEXT,
                preview TEXT,
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS session_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                session_id TEXT NOT NULL,
                mode TEXT NOT NULL,
                event_type TEXT NOT NULL,
                turn_number INTEGER,
                ts REAL NOT NULL
            )
        """)


def backfill_case_sessions():
    """One-time migration, run once at startup, idempotent: any case that
    predates case_sessions (current_session_id IS NULL) gets one implicit
    session created for it, snapshotting whatever's currently on the case
    row, and its existing plan_steps are attributed to that session. Never
    touches a case that already has a current_session_id."""
    with db() as conn:
        rows = conn.execute("SELECT * FROM cases WHERE current_session_id IS NULL").fetchall()
        for row in rows:
            case = case_row_to_dict(row)
            session_id = str(uuid.uuid4())
            conn.execute(
                "INSERT INTO case_sessions (id, case_id, status, tension_summary, last_action, "
                "next_action, closing_check_result, closing_check_want, started_at, ended_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    session_id, case["id"], case["status"], case["tension_summary"], case["last_action"],
                    case["next_action"], case["closing_check_result"], case["closing_check_want"],
                    case["created_at"], case["updated_at"] if case["status"] == "closed" else None,
                    case["updated_at"],
                ),
            )
            conn.execute("UPDATE cases SET current_session_id = ? WHERE id = ?", (session_id, case["id"]))
            conn.execute(
                "UPDATE plan_steps SET session_id = ? WHERE case_id = ? AND session_id IS NULL",
                (session_id, case["id"]),
            )


def log_event(conn: sqlite3.Connection, session_id: str, mode: str, event_type: str, turn_number: int | None = None) -> None:
    """Pilot-eval instrumentation: one row per session_start/turn/output_generated.
    See docs/pitch-strategy/25_SEAM_SOLO_MANAGER_COHORT_AND_OUTREACH_STRATEGY.md for
    the metrics (turn count, duration, completion rate, re-open rate) this feeds."""
    conn.execute(
        "INSERT INTO session_events (session_id, mode, event_type, turn_number, ts) VALUES (?, ?, ?, ?, ?)",
        (session_id, mode, event_type, turn_number, time.time()),
    )


def case_row_to_dict(row: sqlite3.Row) -> dict:
    return {
        "id": row["id"],
        "status": row["status"],
        "kind": row["kind"],
        "stage": row["stage"],
        "title": row["title"],
        "tension_summary": row["tension_summary"],
        "last_action": row["last_action"],
        "next_action": row["next_action"],
        "floor_triggered": row["floor_triggered"],
        "handoff_ready": bool(row["handoff_ready"]),
        "handoff_code": row["handoff_code"],
        "closing_check_result": row["closing_check_result"],
        "closing_check_want": row["closing_check_want"],
        "current_session_id": row["current_session_id"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def get_case(conn: sqlite3.Connection, case_id: str) -> dict | None:
    row = conn.execute("SELECT * FROM cases WHERE id = ?", (case_id,)).fetchone()
    return case_row_to_dict(row) if row else None


init_db()
backfill_case_sessions()


def get_plan_steps(conn: sqlite3.Connection, case_id: str) -> list[dict]:
    rows = conn.execute(
        "SELECT * FROM plan_steps WHERE case_id = ? ORDER BY position ASC",
        (case_id,),
    ).fetchall()
    return [
        {
            "id": r["id"],
            "text": r["text"],
            "done": bool(r["done"]),
            "note": r["note"],
            "position": r["position"],
            "added_by": r["added_by"],
            "session_id": r["session_id"],
        }
        for r in rows
    ]


def insert_plan_step(conn: sqlite3.Connection, case_id: str, text: str, added_by: str = "user") -> None:
    row = conn.execute(
        "SELECT COALESCE(MAX(position), -1) + 1 AS next_pos FROM plan_steps WHERE case_id = ?",
        (case_id,),
    ).fetchone()
    # Stamped with whichever session is current on the case right now, for
    # provenance -- a step still belongs to the case as a whole (the plan
    # stays one flat accumulating list, position is still case-scoped, see
    # get_plan_steps), this is purely "which session surfaced this."
    session_row = conn.execute("SELECT current_session_id FROM cases WHERE id = ?", (case_id,)).fetchone()
    session_id = session_row["current_session_id"] if session_row else None
    now = time.time()
    conn.execute(
        "INSERT INTO plan_steps (id, case_id, text, done, note, position, added_by, session_id, created_at, updated_at) "
        "VALUES (?, ?, ?, 0, NULL, ?, ?, ?, ?, ?)",
        (str(uuid.uuid4()), case_id, text, row["next_pos"], added_by, session_id, now, now),
    )
    conn.execute("UPDATE cases SET updated_at = ? WHERE id = ?", (now, case_id))


def add_seam_plan_steps(conn: sqlite3.Connection, case_id: str, texts: list[str] | None) -> None:
    """Lets the facilitator itself contribute plan steps (see the signal's
    `plan_steps_to_add`), not just the manager typing into the "+ add a
    step" row. De-duplicated by exact trimmed/lowercased text against what's
    already on the case, since the model isn't shown the current plan list
    mid-conversation and can otherwise repeat a step it already added."""
    if not texts:
        return
    existing = {
        r["text"].strip().lower()
        for r in conn.execute("SELECT text FROM plan_steps WHERE case_id = ?", (case_id,))
    }
    for text in texts:
        text = (text or "").strip()
        if not text or text.lower() in existing:
            continue
        insert_plan_step(conn, case_id, text, added_by="seam")
        existing.add(text.lower())


def start_new_session_row(conn: sqlite3.Connection, case_id: str) -> str:
    """Creates a fresh case_sessions row for an existing case and points
    cases.current_session_id at it. Used both at case creation and by
    POST /api/cases/{case_id}/sessions (an explicit new session on an
    arc that already has one, e.g. the next sprint's retro, or a
    follow-up conflict conversation)."""
    now = time.time()
    session_id = str(uuid.uuid4())
    conn.execute(
        "INSERT INTO case_sessions (id, case_id, status, started_at, updated_at) "
        "VALUES (?, ?, 'open', ?, ?)",
        (session_id, case_id, now, now),
    )
    conn.execute("UPDATE cases SET current_session_id = ?, updated_at = ? WHERE id = ?",
                 (session_id, now, case_id))
    return session_id


def get_case_sessions(conn: sqlite3.Connection, case_id: str) -> list[dict]:
    rows = conn.execute(
        "SELECT * FROM case_sessions WHERE case_id = ? ORDER BY started_at ASC",
        (case_id,),
    ).fetchall()
    return [
        {
            "id": r["id"],
            "status": r["status"],
            "tension_summary": r["tension_summary"],
            "last_action": r["last_action"],
            "next_action": r["next_action"],
            "closing_check_result": r["closing_check_result"],
            "closing_check_want": r["closing_check_want"],
            "started_at": r["started_at"],
            "ended_at": r["ended_at"],
            "updated_at": r["updated_at"],
        }
        for r in rows
    ]


# --- App ---------------------------------------------------------------

app = FastAPI()


@app.on_event("startup")
async def warm_whisper_model():
    # get_whisper() used to lazy-load on the first /api/voice call, which
    # meant whichever tester happened to be first after a deploy ate the
    # ~20s model-instantiation cost live, with nothing in the UI to explain
    # the wait. Loading it here instead pays that cost once at boot, before
    # Render routes any traffic to this container.
    await run_in_threadpool(get_whisper)
    await run_backup_cycle()
    asyncio.create_task(backup_db_loop())
    asyncio.create_task(idle_sweep_loop())
    # Loaded before serving, so a paying company's code works on the first
    # request after a deploy, not only after the first timed refresh.
    await run_in_threadpool(refresh_stripe_codes)
    asyncio.create_task(stripe_refresh_loop())


@app.exception_handler(Exception)
async def log_unhandled_exception(request: Request, exc: Exception):
    # Render only captures stdout/stderr as logs (see deploy/start.sh) -- an
    # unhandled exception here would otherwise surface to a tester as a bare
    # 500 with zero trace anywhere a human could find it.
    print(f"[error] unhandled exception on {request.method} {request.url.path}: {exc!r}", flush=True)
    traceback.print_exc()
    return JSONResponse(status_code=500, content={"detail": "internal error"})


@app.get("/health")
async def health():
    checks = {"anthropic_key": client is not None}
    try:
        with db() as conn:
            conn.execute("SELECT 1")
        checks["db"] = True
    except Exception as e:
        checks["db"] = False
        checks["db_error"] = str(e)
    healthy = checks["anthropic_key"] and checks["db"]
    return JSONResponse(status_code=200 if healthy else 503, content={"ok": healthy, **checks})


@app.get("/")
async def index():
    return FileResponse(ROOT / "static" / "index.html")


@app.get("/survey")
async def survey_page():
    return FileResponse(ROOT / "static" / "survey.html")


@app.get("/survey/post")
async def survey_post_page():
    return FileResponse(ROOT / "static" / "survey-after.html")


@app.get("/sw.js")
async def service_worker():
    # Served at root, not /static/sw.js, so its default scope covers the
    # whole app -- a service worker's scope is its own path by default.
    return FileResponse(
        ROOT / "static" / "sw.js",
        media_type="application/javascript",
        headers={"Cache-Control": "no-store"},
    )


app.mount("/static", StaticFiles(directory=ROOT / "static"), name="static")

# Serves the repo-root "Mend Pitch" explainer videos (self-contained
# dc.html docs, same ones pitch/microsite/videos.html already iframes) so
# "Create peer session" can show the Session Opening video in a modal
# instead of generating real handoff links -- manager test builds only
# have one tester, so the actual two-person joint session can't run.
app.mount("/pitch-assets", StaticFiles(directory=ROOT.parent.parent / "Mend Pitch"), name="pitch-assets")


# No explicit Cache-Control meant browsers could serve a stale cached copy
# of index.html/static/* on an ordinary reload instead of revalidating with
# the server -- this app changes multiple times a day right now (same bug,
# same fix already shipped in ../thimble/server.py), so no caching at
# all is the right default during active development.
@app.middleware("http")
async def no_cache_static(request: Request, call_next):
    response = await call_next(request)
    if request.url.path in ("/", "/survey", "/survey/post") or request.url.path.startswith("/static/"):
        response.headers["Cache-Control"] = "no-store"
    return response


# --- Access codes ------------------------------------------------------------
# One code per paying company, so a leaked or revoked code doesn't affect any
# other customer. No accounts, ever (see
# docs/pitch-strategy/03_TECHNICAL_ARCHITECTURE_AND_WATCHER.md): the code is
# the whole wall. Same scheme as ../thimble-resolve/server.py.
#
# ACCESS_CODES is one JSON env var, so adding/revoking a company's code is an
# env var edit + one restart. Each value is either the company name on its
# own (no usage cap) or {"company": "<name>", "monthly_sessions": <expected
# new conversations per month>} to turn the usage cap below on for that code.
# Unset (local dev) means no gate at all.
def _load_access_codes() -> tuple[dict[str, str], dict[str, int]]:
    raw = os.environ.get("ACCESS_CODES", "")
    if not raw:
        return {}, {}
    try:
        codes = json.loads(raw)
    except json.JSONDecodeError as e:
        print(f"[access] ACCESS_CODES isn't valid JSON ({e}) -- ignoring it", flush=True)
        return {}, {}
    if not isinstance(codes, dict):
        print("[access] ACCESS_CODES is set but isn't a JSON object -- ignoring it", flush=True)
        return {}, {}
    names: dict[str, str] = {}
    expected: dict[str, int] = {}
    for code, value in codes.items():
        code = code.strip().upper()
        if isinstance(value, str):
            names[code] = value
        elif isinstance(value, dict) and isinstance(value.get("company"), str):
            names[code] = value["company"]
            monthly = value.get("monthly_sessions")
            if isinstance(monthly, int) and monthly > 0:
                expected[code] = monthly
        else:
            print("[access] an ACCESS_CODES entry isn't a company name or {company, monthly_sessions} -- skipping it", flush=True)
    return names, expected


ACCESS_CODES, ACCESS_EXPECTED_MONTHLY = _load_access_codes()
ACCESS_COOKIE = "thimble_access"
# The gate page and its own submit endpoint must stay reachable with no
# cookie yet, or nobody could ever pass the gate. /health is Render's. The
# two Stripe endpoints are called by Stripe and by the thank-you page on
# the marketing site, neither of which has a code.
ACCESS_EXEMPT_PATHS = {"/gate", "/api/access", "/sw.js", "/health", "/api/stripe/webhook", "/api/stripe/checkout-code"}

# Codes for paying companies come from their Stripe subscriptions (see
# stripe_codes.py); ACCESS_CODES above stays for pilots and testers given a
# code by hand. Imported here, not at the top, because it reads its env
# vars at import and .env is only loaded above.
import stripe_codes  # noqa: E402

# {code: (company, expected monthly)} for every paid-up subscription.
# Refreshed at startup, every STRIPE_REFRESH_SECONDS, and on every
# subscription webhook. A failed refresh keeps the last good copy, so a
# Stripe outage never locks out companies that are paying.
_stripe_codes: dict[str, tuple[str, int]] = {}
STRIPE_REFRESH_SECONDS = 300


def refresh_stripe_codes() -> None:
    global _stripe_codes
    if not stripe_codes.STRIPE_ENABLED:
        return
    try:
        _stripe_codes = stripe_codes.load_live_codes()
        print(f"[access] loaded {len(_stripe_codes)} access code(s) from Stripe", flush=True)
    except Exception as e:
        print(f"[access] couldn't refresh codes from Stripe, keeping the last {len(_stripe_codes)}: {e!r}", flush=True)


async def stripe_refresh_loop() -> None:
    while True:
        await asyncio.sleep(STRIPE_REFRESH_SECONDS)
        await run_in_threadpool(refresh_stripe_codes)


# The gate is off by default for now, so anyone can open the app without a
# code. Set ACCESS_GATE=on (on Render, then restart) to require codes again;
# Stripe purchases keep creating codes either way, so nothing is lost while
# it's off.
ACCESS_GATE_ON = os.environ.get("ACCESS_GATE", "off").strip().lower() == "on"


def gate_enabled() -> bool:
    if not ACCESS_GATE_ON:
        return False
    return bool(ACCESS_CODES) or stripe_codes.STRIPE_ENABLED


def normalize_code(code: str | None) -> str:
    return (code or "").strip().upper()


def company_for_code(code: str | None) -> str | None:
    code = normalize_code(code)
    if code in ACCESS_CODES:
        return ACCESS_CODES[code]
    if code in _stripe_codes:
        return _stripe_codes[code][0]
    return None


def expected_for_code(code: str | None) -> int | None:
    code = normalize_code(code)
    if code in ACCESS_CODES:
        return ACCESS_EXPECTED_MONTHLY.get(code)
    if code in _stripe_codes:
        return _stripe_codes[code][1]
    return None

# --- Usage cap per code -------------------------------------------------------
# Abuse of a leaked code is bounded by how many new conversations it starts
# in a month, not by seats: with no accounts there's no way to tell a
# returning manager from a new one. Two thresholds, both multiples of the
# company's expected monthly count:
#   - warn (default 2x): logs and emails ACCESS_ALERT_EMAIL once that month,
#     so the founder can push the company a new code before anyone's locked
#     out.
#   - cap (default 3x): new conversations on that code are refused until the
#     UTC month rolls over. Conversations already underway keep going.
# Rotation itself stays manual: swap the code in ACCESS_CODES, restart, email
# the company.
#
# Only a count per code per month is kept, never a case id or anything about
# who started it. ACCESS_USAGE_FILE survives a restart but not a Render
# redeploy, so the cap is a bill backstop, not an audit record.
ACCESS_WARN_MULTIPLE = float(os.environ.get("ACCESS_WARN_MULTIPLE", "2"))
ACCESS_CAP_MULTIPLE = float(os.environ.get("ACCESS_CAP_MULTIPLE", "3"))
ACCESS_ALERT_EMAIL = os.environ.get("ACCESS_ALERT_EMAIL", "")
ACCESS_USAGE_FILE = ROOT / "access_usage.json"
CODE_LIMIT_ERROR = "code_limit"
SMTP_HOST = os.environ.get("SMTP_HOST", "")
SMTP_PORT = int(os.environ.get("SMTP_PORT", "587"))
SMTP_USER = os.environ.get("SMTP_USER", "")
SMTP_PASS = os.environ.get("SMTP_PASS", "")
MAIL_FROM = os.environ.get("MAIL_FROM", SMTP_USER)


def _load_access_usage() -> dict:
    try:
        data = json.loads(ACCESS_USAGE_FILE.read_text())
        if isinstance(data, dict) and isinstance(data.get("counts"), dict):
            data.setdefault("warned", [])
            return data
    except (OSError, json.JSONDecodeError):
        pass
    return {"month": "", "counts": {}, "warned": []}


_access_usage = _load_access_usage()


def _current_usage() -> dict:
    month = time.strftime("%Y-%m", time.gmtime())
    if _access_usage.get("month") != month:
        _access_usage.update({"month": month, "counts": {}, "warned": []})
    return _access_usage


def _save_access_usage() -> None:
    try:
        ACCESS_USAGE_FILE.write_text(json.dumps(_access_usage))
    except OSError as e:
        print(f"[access] couldn't save usage counts, keeping them in memory only: {e!r}", flush=True)


def code_over_cap(code: str | None) -> bool:
    expected = expected_for_code(code)
    if not expected:
        return False
    return _current_usage()["counts"].get(normalize_code(code), 0) >= expected * ACCESS_CAP_MULTIPLE


def _send_usage_warning(company: str, count: int, expected: int) -> None:
    """Logs always, emails only if SMTP is configured. Runs on its own
    thread so a slow mail server never holds up the request that tipped
    the count over."""
    print(f"[access] usage warning: {company} code at {count} new conversations this month (expected ~{expected})", flush=True)
    if not (ACCESS_ALERT_EMAIL and SMTP_HOST and SMTP_USER and SMTP_PASS):
        return
    try:
        msg = EmailMessage()
        msg["Subject"] = f"Thimble: {company}'s access code may have leaked"
        msg["From"] = MAIL_FROM
        msg["To"] = ACCESS_ALERT_EMAIL
        msg.set_content(
            f"{company}'s access code has started {count} conversations this month, against roughly "
            f"{expected} expected.\n\n"
            f"At {int(expected * ACCESS_CAP_MULTIPLE)} the code stops starting new conversations "
            "until next month. To avoid locking their managers out, send the company a new code "
            "now and swap it into ACCESS_CODES (the old code stops working on restart).\n"
        )
        with smtplib.SMTP(SMTP_HOST, SMTP_PORT) as s:
            s.starttls()
            s.login(SMTP_USER, SMTP_PASS)
            s.send_message(msg)
    except Exception as e:
        print(f"[access] usage warning email failed, logged above only: {e!r}", flush=True)


def count_new_conversation(request: Request) -> JSONResponse | None:
    """Call once when a request starts a brand-new conversation. Returns a
    429 to send back if this code is over its cap; otherwise counts it
    (firing the warning once if this one crossed the warn threshold) and
    returns None."""
    code = normalize_code(request.cookies.get(ACCESS_COOKIE))
    expected = expected_for_code(code)
    if not expected:
        return None
    if code_over_cap(code):
        return JSONResponse({"error": CODE_LIMIT_ERROR}, status_code=429)
    usage = _current_usage()
    count = usage["counts"].get(code, 0) + 1
    usage["counts"][code] = count
    if count >= expected * ACCESS_WARN_MULTIPLE and code not in usage["warned"]:
        usage["warned"].append(code)
        threading.Thread(target=_send_usage_warning, args=(company_for_code(code), count, expected), daemon=True).start()
    _save_access_usage()
    return None


def _relative_to_app(path: str, target: str) -> str:
    """Redirect target relative to the app root, so it still lands right
    when Caddy serves this app under /app/ with the prefix stripped (the
    server never sees /app, so an absolute /gate would leave the app)."""
    return "../" * max(path.count("/") - 1, 0) + target


@app.middleware("http")
async def access_gate(request: Request, call_next):
    if not gate_enabled():
        return await call_next(request)
    path = request.url.path
    if path in ACCESS_EXEMPT_PATHS or path.startswith("/static/"):
        return await call_next(request)
    code = request.cookies.get(ACCESS_COOKIE)
    if company_for_code(code):
        # A capped code still lets API calls through so a conversation
        # already underway can finish; only new ones are refused, by
        # count_new_conversation. Page loads go to the gate's explanation.
        if code_over_cap(code) and not path.startswith("/api/"):
            return RedirectResponse(url=_relative_to_app(path, "gate?limit=1"))
        return await call_next(request)
    if path.startswith("/api/"):
        return JSONResponse({"error": "access code required"}, status_code=401)
    return RedirectResponse(url=_relative_to_app(path, "gate?next=" + path.lstrip("/")))


@app.get("/gate")
async def gate_page():
    return FileResponse(ROOT / "static" / "gate.html", headers={"Cache-Control": "no-store"})


@app.post("/api/access")
async def submit_access(request: Request):
    data = await request.json()
    code = normalize_code(str(data.get("code") or ""))
    if not company_for_code(code):
        return JSONResponse({"error": "wrong code"}, status_code=403)
    if code_over_cap(code):
        return JSONResponse({"error": CODE_LIMIT_ERROR}, status_code=429)
    resp = JSONResponse({"ok": True})
    # httponly: the page never reads it, only sends it back automatically.
    # Holds the code itself, so which company a request belongs to is a
    # dict lookup, not a database row.
    resp.set_cookie(ACCESS_COOKIE, code, max_age=60 * 60 * 24 * 30, httponly=True, samesite="lax")
    return resp


@app.post("/api/stripe/webhook")
async def stripe_webhook(request: Request):
    """A new subscription gets its code here, the moment Stripe confirms
    the checkout; any change to a subscription (cancelled, quantity
    changed, code rotated) reloads the live codes so it takes effect now
    rather than at the next timed refresh."""
    payload = await request.body()
    if not stripe_codes.verify_webhook(payload, request.headers.get("stripe-signature", "")):
        return JSONResponse({"error": "bad signature"}, status_code=400)
    event = json.loads(payload)
    kind = event.get("type", "")
    obj = (event.get("data") or {}).get("object") or {}
    try:
        if kind == "checkout.session.completed" and obj.get("mode") == "subscription" and obj.get("subscription"):
            await run_in_threadpool(stripe_codes.ensure_code, obj["subscription"], stripe_codes.company_from_checkout(obj))
            await run_in_threadpool(refresh_stripe_codes)
        elif kind.startswith("customer.subscription."):
            await run_in_threadpool(refresh_stripe_codes)
    except Exception as e:
        # A non-2xx makes Stripe retry the event later, which is what we
        # want if Stripe's own API was briefly unreachable.
        print(f"[stripe] webhook {kind} failed, Stripe will retry: {e!r}", flush=True)
        return JSONResponse({"error": "temporary failure"}, status_code=500)
    return {"ok": True}


@app.get("/api/stripe/checkout-code")
async def stripe_checkout_code(session_id: str = ""):
    """Called by buy-thanks.html with the checkout session id Stripe puts
    in the redirect URL, so the buyer sees their code right away. The id is
    long and random and only the buyer's browser has it. Creates the code
    itself if the webhook hasn't landed yet (ensure_code is idempotent)."""
    if not stripe_codes.STRIPE_ENABLED or not session_id.startswith("cs_"):
        return JSONResponse({"error": "not found"}, status_code=404)
    try:
        result = await run_in_threadpool(stripe_codes.code_for_checkout, session_id)
    except Exception as e:
        print(f"[stripe] checkout-code lookup failed: {e!r}", flush=True)
        return JSONResponse({"error": "lookup failed"}, status_code=502)
    if result is None:
        return JSONResponse({"error": "not found"}, status_code=404)
    await run_in_threadpool(refresh_stripe_codes)
    return {"code": result["code"], "company": result["company"]}


class ClassifyRequest(BaseModel):
    messages: list[str]


@app.post("/api/classify")
async def classify(body: ClassifyRequest, request: Request):
    """Stateless router for the unified composer: given the manager's
    pending opening turn(s), before any real case/meeting/written session
    exists yet, decide which of the three it is. Never touches CONVERSATIONS
    or the DB -- the caller creates the real session itself once it has a
    concrete answer and replays these same turns into it for real."""
    # A single pending turn is the start of a brand-new conversation, so
    # this is where a code's monthly usage is counted (and refused once
    # it's over its cap). resolve-general later turns it into a real case
    # without counting it again.
    if len(body.messages) == 1:
        refused = count_new_conversation(request)
        if refused:
            return refused
    if client is None:
        return {"type": "unsure"}
    try:
        response = client.messages.create(
            model=MODEL,
            # Not just "conflict"/"meeting"/"written"/"unsure" worth of
            # tokens -- claude-sonnet-5 emits a thinking block ahead of the
            # one-word answer, and 10 tokens was consumed entirely by that
            # preamble, leaving no text block at all (every call silently
            # fell through to "unsure" below, regardless of input).
            max_tokens=300,
            system=CLASSIFY_SYSTEM_PROMPT,
            messages=[{"role": "user", "content": "\n\n".join(body.messages)}],
        )
    except Exception:
        return {"type": "unsure"}
    raw = "".join(block.text for block in response.content if block.type == "text").strip().lower()
    if raw not in ("conflict", "coaching", "meeting", "written"):
        return {"type": "unsure"}
    return {"type": raw}


class GeneralReplyRequest(BaseModel):
    turns: list[dict]  # [{"role": "user"|"assistant", "content": str}, ...]


@app.post("/api/general-reply")
async def general_reply(body: GeneralReplyRequest):
    """Real reply for the turns before classify can confidently place the
    conversation in one of the four tracks -- same 'stateless, nothing
    persisted' contract as /api/classify above, just producing an actual
    response instead of a type label. The caller keeps calling classify
    in parallel each turn; once that resolves, /api/resolve-general below
    creates the real case/session and seeds its history directly with
    this exchange, rather than replaying it through the specialized
    track's own model and generating a second, different reply to turns
    the manager already got a real answer to."""
    if client is None:
        return {"reply": "Tell me more about what's going on."}
    try:
        response = client.messages.create(
            model=MODEL,
            max_tokens=1024,
            system=with_first_reply(GENERAL_SYSTEM_PROMPT, body.turns),
            messages=[{"role": t["role"], "content": t["content"]} for t in body.turns],
        )
    except Exception:
        return {"reply": "Tell me more about what's going on."}
    text = "".join(block.text for block in response.content if block.type == "text").strip()
    return {"reply": text or "Tell me more about what's going on."}


class ResolveGeneralRequest(BaseModel):
    type: str
    turns: list[dict]  # the general-mode exchange so far, already shown to the manager


@app.post("/api/resolve-general")
async def resolve_general(body: ResolveGeneralRequest):
    """Converts a general-mode conversation into a real case/session once
    classify has confidently placed it, seeding that session's history
    directly from the exchange already shown to the manager instead of
    replaying it through the specialized track's model (which would
    produce a second, different reply to turns already answered -- see
    general_reply's docstring above)."""
    if body.type not in ("conflict", "coaching", "meeting", "written"):
        return JSONResponse({"error": f"unknown type {body.type!r}"}, status_code=400)
    seeded = [{"role": t["role"], "content": t["content"], "hidden": False} for t in body.turns]
    for m in seeded:
        if m["role"] == "assistant":
            m["visible"] = m["content"]

    if body.type in ("conflict", "coaching"):
        obj = await create_case(CaseCreate(kind=body.type))
        CONVERSATIONS[obj["id"]] = seeded
    elif body.type == "meeting":
        obj = await create_meeting_session()
        MEETING_CONVERSATIONS[obj["id"]] = seeded
    else:
        obj = await create_written_session()
        WRITTEN_CONVERSATIONS[obj["id"]] = seeded
    return obj


# No list endpoints for cases, meeting sessions or written sessions: they
# returned every row to any visitor. The app now looks up only the
# conversations started in its own tab, by id (see loadConversations in
# static/index.html).


class CaseCreate(BaseModel):
    kind: str = "conflict"


@app.post("/api/cases")
async def create_case(body: CaseCreate = CaseCreate(), request: Request = None):
    if body.kind not in CASE_SYSTEM_PROMPTS:
        return JSONResponse({"error": f"kind must be one of {sorted(CASE_SYSTEM_PROMPTS)}"}, status_code=400)
    # request is None when resolve_general calls this directly (already
    # counted at classify); a direct POST is a new conversation of its own.
    if request is not None and (refused := count_new_conversation(request)):
        return refused
    now = time.time()
    case_id = str(uuid.uuid4())
    with db() as conn:
        conn.execute(
            "INSERT INTO cases (id, status, kind, stage, created_at, updated_at) VALUES (?, 'open', ?, NULL, ?, ?)",
            (case_id, body.kind, now, now),
        )
        start_new_session_row(conn, case_id)
        log_event(conn, case_id, body.kind, "session_start")
        case = get_case(conn, case_id)
    CONVERSATIONS[case_id] = []
    touch(case_id)
    return case


@app.get("/api/cases/{case_id}")
async def get_case_detail(case_id: str):
    with db() as conn:
        case = get_case(conn, case_id)
        if case is None:
            return JSONResponse({"error": "no such case"}, status_code=404)
        plan = get_plan_steps(conn, case_id)
    messages = [
        {"role": m["role"], "content": redact_names(m.get("visible", m["content"]), case_id)}
        for m in CONVERSATIONS.get(case_id, [])
        if not m.get("hidden")
    ]
    case["roster"] = roster_for_case(case_id)
    return {"case": case, "plan": plan, "messages": messages}


class StatusUpdate(BaseModel):
    status: str


@app.patch("/api/cases/{case_id}")
async def update_case_status(case_id: str, body: StatusUpdate):
    if body.status not in ("open", "closed"):
        return JSONResponse({"error": "status must be 'open' or 'closed'"}, status_code=400)
    with db() as conn:
        case = get_case(conn, case_id)
        if case is None:
            return JSONResponse({"error": "no such case"}, status_code=404)
        now = time.time()
        conn.execute(
            "UPDATE cases SET status = ?, updated_at = ? WHERE id = ?",
            (body.status, now, case_id),
        )
        # Closing the case also closes whichever session is currently open
        # on it -- reopening (status back to "open") does NOT reopen that
        # session; it's left closed, a fresh one starts the next time
        # /sessions is called, same as the plain "continue this arc" flow.
        if body.status == "closed" and case["current_session_id"]:
            conn.execute(
                "UPDATE case_sessions SET status = 'closed', ended_at = ?, updated_at = ? WHERE id = ?",
                (now, now, case["current_session_id"]),
            )
        return get_case(conn, case_id)


@app.get("/api/cases/{case_id}/sessions")
async def list_case_sessions(case_id: str):
    with db() as conn:
        if get_case(conn, case_id) is None:
            return JSONResponse({"error": "no such case"}, status_code=404)
        return get_case_sessions(conn, case_id)


@app.post("/api/cases/{case_id}/sessions")
async def create_case_session(case_id: str):
    """Starts a new session on an existing case/arc -- the next sprint's
    retro, or a follow-up conflict conversation -- instead of creating a
    whole new case. Closes whatever session is currently open first (if
    any), same as closing the case does, then opens a fresh one. Does not
    touch CONVERSATIONS -- the in-memory conversation thread keyed by case
    id is unaffected; this only starts a new durable history row for
    tension_summary/last_action/next_action/closing_check_* to accumulate
    into going forward."""
    with db() as conn:
        case = get_case(conn, case_id)
        if case is None:
            return JSONResponse({"error": "no such case"}, status_code=404)
        now = time.time()
        if case["current_session_id"]:
            conn.execute(
                "UPDATE case_sessions SET status = 'closed', ended_at = ?, updated_at = ? WHERE id = ? AND status != 'closed'",
                (now, now, case["current_session_id"]),
            )
        new_session_id = start_new_session_row(conn, case_id)
        return {"session_id": new_session_id, "case": get_case(conn, case_id)}


def strip_signal(reply_text: str) -> tuple[str, dict | None]:
    match = re.search(r"<mend_signal>(.*?)</mend_signal>", reply_text, re.S)
    visible = re.sub(r"<mend_signal>.*?</mend_signal>", "", reply_text, flags=re.S).strip()
    if not match:
        return visible, None
    try:
        return visible, json.loads(match.group(1).strip())
    except json.JSONDecodeError:
        return visible, None


def seed_context_message(case: dict, plan: list[dict]) -> str | None:
    """A hidden user-role turn reminding the model what's on file for this
    case, used when a conversation starts fresh (new case, or this case's
    in-memory history was lost to a server restart)."""
    parts = []
    if case["tension_summary"]:
        parts.append(f"The tension so far: {case['tension_summary']}")
    if case["last_action"]:
        parts.append(f"Last action taken: {case['last_action']}")
    if case["next_action"]:
        parts.append(f"Agreed next action: {case['next_action']}")
    if plan:
        step_lines = "\n".join(
            f"- [{'done' if s['done'] else 'pending'}] {s['text']}" + (f" (note: {s['note']})" if s["note"] else "")
            for s in plan
        )
        parts.append(f"Plan steps on file:\n{step_lines}")
    if not parts:
        return None
    return (
        "(System note, not from the manager: resuming an existing case. "
        "Here's what's on file so far, from the last session -- pick back up naturally, "
        "don't re-ask things already established here.)\n\n" + "\n".join(parts)
    )


def alternating(conversation: list[dict]) -> list[dict]:
    """The conversation as Claude's API takes it: roles strictly alternating
    and starting with the manager. A spoken stretch (live_voice.py) can leave
    two turns in a row from one side, e.g. the manager talking over Thimble
    before it said anything, so those are joined into one."""
    out: list[dict] = []
    for m in conversation:
        if out and out[-1]["role"] == m["role"]:
            out[-1]["content"] += "\n\n" + m["content"]
        else:
            out.append({"role": m["role"], "content": m["content"]})
    if out and out[0]["role"] == "assistant":
        out.insert(0, {"role": "user", "content": "(The manager opened the app.)"})
    return out


def apply_case_signal(conn: sqlite3.Connection, case_id: str, signal: dict) -> None:
    """Writes what a reply's <mend_signal> says onto the case: title,
    summary, actions, floor, names to redact, plan steps. Shared by typed
    replies (facilitator_reply) and spoken ones (live_voice.py), so a
    case updates the same way however the manager talks to Thimble."""
    fields = {}
    for key in ("stage", "tension_summary", "last_action", "next_action", "floor_triggered", "closing_check_result", "closing_check_want"):
        if signal.get(key) is not None:
            fields[key] = signal[key]
    if signal.get("case_title"):
        fields["title"] = signal["case_title"]
    if signal.get("handoff_ready") is not None:
        fields["handoff_ready"] = int(bool(signal["handoff_ready"]))
    if fields:
        set_clause = ", ".join(f"{k} = ?" for k in fields)
        conn.execute(
            f"UPDATE cases SET {set_clause}, updated_at = ? WHERE id = ?",
            (*fields.values(), time.time(), case_id),
        )
    else:
        conn.execute("UPDATE cases SET updated_at = ? WHERE id = ?", (time.time(), case_id))
    # Mirror the per-session subset of those same fields onto the case's
    # *current* session row -- `cases` stays the live snapshot nothing
    # else has to change to keep reading (see case_sessions' own comment
    # in init_db), case_sessions is what accumulates real history across
    # sessions over time.
    session_fields = {k: v for k, v in fields.items() if k in
                       ("tension_summary", "last_action", "next_action", "closing_check_result", "closing_check_want")}
    if session_fields:
        current_session_id = conn.execute(
            "SELECT current_session_id FROM cases WHERE id = ?", (case_id,)
        ).fetchone()["current_session_id"]
        if current_session_id:
            set_clause = ", ".join(f"{k} = ?" for k in session_fields)
            conn.execute(
                f"UPDATE case_sessions SET {set_clause}, updated_at = ? WHERE id = ?",
                (*session_fields.values(), time.time(), current_session_id),
            )
    merge_names(case_id, signal.get("names"))
    add_seam_plan_steps(conn, case_id, signal.get("plan_steps_to_add"))


def facilitator_reply(case_id: str, conn: sqlite3.Connection, kind: str = "conflict") -> dict:
    """Assumes the latest turn just appended to CONVERSATIONS[case_id] is the
    user's. On failure, rolls that turn back off so the conversation always
    ends on an assistant turn (Anthropic's API rejects consecutive same-role
    turns). `kind` selects which of CASE_SYSTEM_PROMPTS drives this case's
    conversation -- same control-block schema either way, see
    CASE_SYSTEM_PROMPTS' own comment."""
    conversation = CONVERSATIONS[case_id]
    if client is None:
        conversation.pop()
        return {"reply": "(server error: ANTHROPIC_API_KEY is not set in this shell)", "signal": None}
    visible_history = alternating(conversation)
    try:
        response = client.messages.create(
            model=MODEL,
            max_tokens=4096,
            system=with_first_reply(CASE_SYSTEM_PROMPTS.get(kind, SYSTEM_PROMPT), conversation),
            messages=visible_history,
        )
    except Exception as e:
        conversation.pop()
        return {"reply": f"(server error calling Claude: {e})", "signal": None}
    raw = "".join(block.text for block in response.content if block.type == "text")
    if not raw:
        conversation.pop()
        return {"reply": "(server error: empty response from Claude, try again)", "signal": None}
    visible, signal = strip_signal(raw)
    conversation.append({"role": "assistant", "content": raw, "visible": visible, "hidden": False})

    if signal:
        apply_case_signal(conn, case_id, signal)
    # Defense in depth: the prompt already tells the model never to use a
    # real name in its own reply text, but redact here too in case a name
    # slips through (as it occasionally does) -- same safety net applied to
    # historical messages on reload (see get_case_detail).
    return {"reply": redact_names(visible, case_id), "signal": signal}


class Message(BaseModel):
    content: str


@app.post("/api/cases/{case_id}/messages")
async def post_message(case_id: str, body: Message):
    purge_idle_conversations()
    with db() as conn:
        case = get_case(conn, case_id)
        if case is None:
            return JSONResponse({"error": "no such case"}, status_code=404)
        plan = get_plan_steps(conn, case_id)

        touch(case_id)
        if case_id not in CONVERSATIONS:
            CONVERSATIONS[case_id] = []
            seed = seed_context_message(case, plan)
            if seed:
                CONVERSATIONS[case_id].append({"role": "user", "content": seed, "hidden": True})
                CONVERSATIONS[case_id].append({
                    "role": "assistant",
                    "content": "Got it, picking this back up.",
                    "hidden": True,
                })

        CONVERSATIONS[case_id].append({"role": "user", "content": body.content, "hidden": False})
        turn_number = sum(1 for m in CONVERSATIONS[case_id] if m["role"] == "user" and not m.get("hidden"))
        log_event(conn, case_id, case["kind"], "turn", turn_number)
        result = facilitator_reply(case_id, conn, case["kind"])
        case = get_case(conn, case_id)
        if case["handoff_ready"]:
            log_event(conn, case_id, case["kind"], "output_generated", turn_number)
        case["roster"] = roster_for_case(case_id)
        plan = get_plan_steps(conn, case_id)
    return {
        "reply": result["reply"],
        "case": case,
        "plan": plan,
        "user_message_redacted": redact_names(body.content, case_id),
    }


@app.post("/api/cases/{case_id}/end")
async def end_conversation(case_id: str):
    """Fired by the browser as the tab closes (see the pagehide beacon in
    static/index.html) so the conversation and its plan are gone the moment
    the manager is actually done, not just eventually on an idle timeout or
    a server restart."""
    forget_conversation(case_id)
    return JSONResponse({"ok": True})


@app.post("/api/cases/{case_id}/handoff")
async def create_handoff(case_id: str):
    """Mints a fresh suture room code for this case's peer hand-off.
    Carries no case context across -- per WORKFLOW.md, the peer session starts
    with zero knowledge of the manager's notes, just two anonymous role links.
    Idempotent per case: calling it again returns the same links rather than
    minting a new room each time the manager reopens the banner."""
    with db() as conn:
        case = get_case(conn, case_id)
        if case is None:
            return JSONResponse({"error": "no such case"}, status_code=404)
        if case["kind"] != "conflict":
            return JSONResponse({"error": "hand-off only applies to conflict cases"}, status_code=400)
        code = case["handoff_code"]
        if not code:
            code = secrets.token_urlsafe(8)
            conn.execute(
                "UPDATE cases SET handoff_code = ?, updated_at = ? WHERE id = ?",
                (code, time.time(), case_id),
            )
    return {
        "role_a_url": f"{JOINT_SESSION_BASE_URL}/?code={code}&role=a",
        "role_b_url": f"{JOINT_SESSION_BASE_URL}/?code={code}&role=b",
    }


@app.post("/api/cases/{case_id}/start")
async def start_case(case_id: str):
    """Kicks off a brand-new case's first message. Only meaningful when the
    case has no messages yet; harmless (just gets a reply) otherwise."""
    with db() as conn:
        case = get_case(conn, case_id)
        if case is None:
            return JSONResponse({"error": "no such case"}, status_code=404)
        plan = get_plan_steps(conn, case_id)
        if case_id not in CONVERSATIONS:
            CONVERSATIONS[case_id] = []
            seed = seed_context_message(case, plan)
            if seed:
                CONVERSATIONS[case_id].append({"role": "user", "content": seed, "hidden": True})
                CONVERSATIONS[case_id].append({
                    "role": "assistant",
                    "content": "Got it, picking this back up.",
                    "hidden": True,
                })
        CONVERSATIONS[case_id].append({
            "role": "user",
            "content": "(The manager just opened this case. Begin with your opening line.)",
            "hidden": True,
        })
        result = facilitator_reply(case_id, conn, case["kind"])
        case = get_case(conn, case_id)
        case["roster"] = roster_for_case(case_id)
        plan = get_plan_steps(conn, case_id)
    return {"reply": result["reply"], "case": case, "plan": plan}


class PlanStepCreate(BaseModel):
    text: str


@app.post("/api/cases/{case_id}/plan")
async def add_plan_step(case_id: str, body: PlanStepCreate):
    with db() as conn:
        if get_case(conn, case_id) is None:
            return JSONResponse({"error": "no such case"}, status_code=404)
        touch(case_id)
        insert_plan_step(conn, case_id, body.text, added_by="user")
        return get_plan_steps(conn, case_id)


class PlanStepUpdate(BaseModel):
    text: str | None = None
    done: bool | None = None
    note: str | None = None


@app.patch("/api/cases/{case_id}/plan/{step_id}")
async def update_plan_step(case_id: str, step_id: str, body: PlanStepUpdate):
    with db() as conn:
        row = conn.execute(
            "SELECT * FROM plan_steps WHERE id = ? AND case_id = ?", (step_id, case_id)
        ).fetchone()
        if row is None:
            return JSONResponse({"error": "no such plan step"}, status_code=404)
        touch(case_id)
        fields = {}
        if body.text is not None:
            fields["text"] = body.text
        if body.done is not None:
            fields["done"] = int(body.done)
        if body.note is not None:
            fields["note"] = body.note
        if fields:
            set_clause = ", ".join(f"{k} = ?" for k in fields)
            now = time.time()
            conn.execute(
                f"UPDATE plan_steps SET {set_clause}, updated_at = ? WHERE id = ?",
                (*fields.values(), now, step_id),
            )
            conn.execute("UPDATE cases SET updated_at = ? WHERE id = ?", (now, case_id))
        return get_plan_steps(conn, case_id)


@app.delete("/api/cases/{case_id}/plan/{step_id}")
async def delete_plan_step(case_id: str, step_id: str):
    with db() as conn:
        conn.execute("DELETE FROM plan_steps WHERE id = ? AND case_id = ?", (step_id, case_id))
        conn.execute("UPDATE cases SET updated_at = ? WHERE id = ?", (time.time(), case_id))
        return get_plan_steps(conn, case_id)


def strip_tone_check(reply_text: str) -> dict | None:
    match = re.search(r"<tone_check>(.*?)</tone_check>", reply_text, re.S)
    if not match:
        return None
    try:
        return json.loads(match.group(1).strip())
    except json.JSONDecodeError:
        return None


def truncate(text: str, n: int) -> str:
    text = " ".join(text.split())
    return text if len(text) <= n else text[: n - 1].rstrip() + "…"


# Thimble's spoken voice, ported from apps/thimble-resolve/server.py
# (/api/speak, synthesize_speech_openai): same OpenAI TTS model and voice
# defaults. One difference: the mp3 goes straight back in the response and
# is never written to disk, where Resolve saves a file and returns its URL.
# The frontend starts muted and only calls this once someone turns the
# speaker on, so each spoken reply is a paid call only for people who want it.
OPENAI_API_KEY = os.environ.get("OPENAI_API_KEY")
OPENAI_TTS_VOICE = os.environ.get("OPENAI_TTS_VOICE", "alloy")
OPENAI_TTS_MODEL = os.environ.get("OPENAI_TTS_MODEL", "tts-1")
_openai_http_client = httpx.Client(timeout=30)


def synthesize_speech_openai(text: str) -> bytes | None:
    """Synchronous -- call via run_in_threadpool. Returns mp3 bytes, or None
    on any failure (logged to stdout, visible in Render's Logs tab)."""
    if not OPENAI_API_KEY:
        print("[synthesize_speech_openai] OPENAI_API_KEY not set", flush=True)
        return None
    try:
        resp = _openai_http_client.post(
            "https://api.openai.com/v1/audio/speech",
            headers={"Authorization": f"Bearer {OPENAI_API_KEY}"},
            json={"model": OPENAI_TTS_MODEL, "voice": OPENAI_TTS_VOICE, "input": text},
        )
        resp.raise_for_status()
    except httpx.HTTPError as e:
        body = getattr(e, "response", None)
        print(f"[synthesize_speech_openai] failed: {e!r}" + (f" body={body.text[:300]!r}" if body is not None else ""), flush=True)
        return None
    return resp.content


@app.post("/api/speak")
async def speak(payload: dict):
    """Stateless: speaks whatever text it's handed, returns audio/mpeg."""
    text = (payload.get("text") or "").strip()[:4000]
    if not text:
        return JSONResponse({"error": "empty text"}, status_code=400)
    audio = await run_in_threadpool(synthesize_speech_openai, text)
    if audio is None:
        return JSONResponse({"error": "speech unavailable"}, status_code=503)
    return Response(content=audio, media_type="audio/mpeg", headers={"Cache-Control": "no-store"})


@app.post("/api/voice")
async def post_voice(file: UploadFile):
    """Transcription only, no persistence: the clip is written to a temp
    file for the length of this request and discarded after. Returns the
    transcript text for the frontend to drop into whichever text field the
    manager was dictating into; never calls the facilitator itself."""
    with tempfile.NamedTemporaryFile(suffix=".webm", delete=True) as tmp:
        body = await file.read()
        tmp.write(body)
        tmp.flush()
        try:
            transcript = await run_in_threadpool(transcribe_file, tmp.name)
        except Exception:
            transcript = ""
    if not transcript:
        return JSONResponse({"error": "couldn't transcribe audio"}, status_code=400)
    return {"transcript": transcript}


# --- Meeting Strategy --------------------------------------------------

def meeting_session_row_to_dict(row: sqlite3.Row) -> dict:
    return {
        "id": row["id"],
        "title": row["title"],
        "goal_summary": row["goal_summary"],
        "strategy_text": row["strategy_text"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def get_meeting_session(conn: sqlite3.Connection, session_id: str) -> dict | None:
    row = conn.execute("SELECT * FROM meeting_sessions WHERE id = ?", (session_id,)).fetchone()
    return meeting_session_row_to_dict(row) if row else None


def strip_meeting_signal(reply_text: str) -> tuple[str, dict | None]:
    match = re.search(r"<meeting_strategy_signal>(.*?)</meeting_strategy_signal>", reply_text, re.S)
    visible = re.sub(r"<meeting_strategy_signal>.*?</meeting_strategy_signal>", "", reply_text, flags=re.S).strip()
    if not match:
        return visible, None
    try:
        return visible, json.loads(match.group(1).strip())
    except json.JSONDecodeError:
        return visible, None


@app.post("/api/meeting-sessions")
async def create_meeting_session(request: Request = None):
    if request is not None and (refused := count_new_conversation(request)):
        return refused
    now = time.time()
    session_id = str(uuid.uuid4())
    with db() as conn:
        conn.execute(
            "INSERT INTO meeting_sessions (id, title, goal_summary, strategy_text, created_at, updated_at) "
            "VALUES (?, NULL, NULL, NULL, ?, ?)",
            (session_id, now, now),
        )
        log_event(conn, session_id, "meeting", "session_start")
        session = get_meeting_session(conn, session_id)
    MEETING_CONVERSATIONS[session_id] = []
    touch(session_id)
    return session


@app.get("/api/meeting-sessions/{session_id}")
async def get_meeting_session_detail(session_id: str):
    with db() as conn:
        session = get_meeting_session(conn, session_id)
        if session is None:
            return JSONResponse({"error": "no such meeting session"}, status_code=404)
    messages = [
        {"role": m["role"], "content": m["content"]}
        for m in MEETING_CONVERSATIONS.get(session_id, [])
        if not m.get("hidden")
    ]
    return {"session": session, "messages": messages}


@app.post("/api/meeting-sessions/{session_id}/end")
async def end_meeting_conversation(session_id: str):
    """Same tab-close contract as /api/cases/{case_id}/end, for meeting-
    strategy threads: deletes the conversation and its strategy immediately
    instead of waiting on the idle-TTL sweep."""
    forget_conversation(session_id)
    return JSONResponse({"ok": True})


def meeting_strategy_reply(session_id: str, conn: sqlite3.Connection) -> dict:
    """Same shape as facilitator_reply, for the meeting-strategy prompt and
    conversation store instead of the case-plan ones."""
    conversation = MEETING_CONVERSATIONS[session_id]
    if client is None:
        conversation.pop()
        return {"reply": "(server error: ANTHROPIC_API_KEY is not set in this shell)", "signal": None}
    visible_history = alternating(conversation)
    try:
        response = client.messages.create(
            model=MODEL,
            max_tokens=4096,
            system=with_first_reply(MEETING_STRATEGY_SYSTEM_PROMPT, conversation, MEETING_FIRST_REPLY_NOTE),
            messages=visible_history,
        )
    except Exception as e:
        conversation.pop()
        return {"reply": f"(server error calling Claude: {e})", "signal": None}
    raw = "".join(block.text for block in response.content if block.type == "text")
    if not raw:
        conversation.pop()
        return {"reply": "(server error: empty response from Claude, try again)", "signal": None}
    visible, signal = strip_meeting_signal(raw)
    conversation.append({"role": "assistant", "content": raw, "hidden": False})
    return {"reply": visible, "signal": signal}


@app.post("/api/meeting-sessions/{session_id}/messages")
async def post_meeting_message(session_id: str, body: Message):
    purge_idle_conversations()
    with db() as conn:
        session = get_meeting_session(conn, session_id)
        if session is None:
            return JSONResponse({"error": "no such meeting session"}, status_code=404)

        touch(session_id)
        if session_id not in MEETING_CONVERSATIONS:
            MEETING_CONVERSATIONS[session_id] = []

        MEETING_CONVERSATIONS[session_id].append({"role": "user", "content": body.content, "hidden": False})
        turn_number = sum(1 for m in MEETING_CONVERSATIONS[session_id] if m["role"] == "user" and not m.get("hidden"))
        log_event(conn, session_id, "meeting", "turn", turn_number)
        result = meeting_strategy_reply(session_id, conn)

        signal = result["signal"]
        if signal:
            fields = {}
            if signal.get("title"):
                fields["title"] = signal["title"]
            if signal.get("goal_summary"):
                fields["goal_summary"] = signal["goal_summary"]
            if signal.get("strategy_ready") and signal.get("strategy_text"):
                fields["strategy_text"] = signal["strategy_text"]
                log_event(conn, session_id, "meeting", "output_generated", turn_number)
            if fields:
                set_clause = ", ".join(f"{k} = ?" for k in fields)
                conn.execute(
                    f"UPDATE meeting_sessions SET {set_clause}, updated_at = ? WHERE id = ?",
                    (*fields.values(), time.time(), session_id),
                )
            else:
                conn.execute("UPDATE meeting_sessions SET updated_at = ? WHERE id = ?", (time.time(), session_id))
        session = get_meeting_session(conn, session_id)
    return {"reply": result["reply"], "session": session}


# --- Written (tone-check, chat) -----------------------------------------
#
# A chat UI like Conflicts/Meetings, not the old single draft-box-plus-card:
# the manager pastes a draft, Thimble replies in the same thread, and they
# can paste another one right after. Two things set it apart from those two:
#
# - Launch state is always a blank, ready-to-type thread (see
#   createWrittenSession in index.html, called the moment the section is
#   first opened) -- never the last session reopened, for speed.
# - A session's row in written_sessions isn't created until its first
#   exchange actually completes (see post_written_message below), and
#   the app's sidebar only shows sessions with a preview. A draft typed
#   and abandoned never becomes a list item; one that got a reply does.

def written_session_row_to_dict(row: sqlite3.Row) -> dict:
    return {
        "id": row["id"],
        "title": row["title"],
        "preview": row["preview"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def get_written_session(conn: sqlite3.Connection, session_id: str) -> dict | None:
    row = conn.execute("SELECT * FROM written_sessions WHERE id = ?", (session_id,)).fetchone()
    return written_session_row_to_dict(row) if row else None


@app.post("/api/written-sessions")
async def create_written_session(request: Request = None):
    if request is not None and (refused := count_new_conversation(request)):
        return refused
    now = time.time()
    session_id = str(uuid.uuid4())
    with db() as conn:
        conn.execute(
            "INSERT INTO written_sessions (id, title, preview, created_at, updated_at) VALUES (?, NULL, NULL, ?, ?)",
            (session_id, now, now),
        )
        log_event(conn, session_id, "written", "session_start")
        session = get_written_session(conn, session_id)
    WRITTEN_CONVERSATIONS[session_id] = []
    touch(session_id)
    return session


@app.get("/api/written-sessions/{session_id}")
async def get_written_session_detail(session_id: str):
    with db() as conn:
        session = get_written_session(conn, session_id)
        if session is None:
            return JSONResponse({"error": "no such written session"}, status_code=404)
    messages = [
        {"role": m["role"], "content": m.get("visible", m["content"])}
        for m in WRITTEN_CONVERSATIONS.get(session_id, [])
        if not m.get("hidden")
    ]
    return {"session": session, "messages": messages}


@app.post("/api/written-sessions/{session_id}/end")
async def end_written_conversation(session_id: str):
    """Same tab-close contract as /api/cases/{case_id}/end, for written
    (tone-check) threads: deletes the drafts, feedback and title/preview
    immediately instead of waiting on the idle-TTL sweep."""
    forget_conversation(session_id)
    return JSONResponse({"ok": True})


def written_facilitator_reply(session_id: str, conn: sqlite3.Connection) -> dict:
    """Same shape as facilitator_reply/meeting_strategy_reply, for the
    tone-check prompt. Each user turn is still graded as its own draft per
    TONE_CHECK_SYSTEM_PROMPT (it always answers in the same <tone_check>
    block), but now sits in a real back-and-forth thread instead of a
    single stateless call."""
    conversation = WRITTEN_CONVERSATIONS[session_id]
    if client is None:
        conversation.pop()
        return {"reply": "(server error: ANTHROPIC_API_KEY is not set in this shell)", "feedback": None}
    visible_history = alternating(conversation)
    try:
        response = client.messages.create(
            model=MODEL,
            max_tokens=2048,
            system=with_first_reply(TONE_CHECK_SYSTEM_PROMPT, conversation, WRITTEN_FIRST_REPLY_NOTE),
            messages=visible_history,
        )
    except Exception as e:
        conversation.pop()
        return {"reply": f"(server error calling Claude: {e})", "feedback": None}
    raw = "".join(block.text for block in response.content if block.type == "text")
    if not raw:
        conversation.pop()
        return {"reply": "(server error: empty response from Claude, try again)", "feedback": None}
    result = strip_tone_check(raw)
    if result is None and "<tone_check>" not in raw:
        # Answered in plain words instead of reviewing a message: what the
        # prompt asks for when someone describes harassment, retaliation or
        # a threat. Show it rather than a parse error.
        reply = raw.strip()
        conversation.append({"role": "assistant", "content": raw, "visible": reply, "hidden": False})
        return {"reply": reply, "feedback": None}
    if result is None or "feedback" not in result or "rewrite" not in result:
        conversation.pop()
        return {"reply": "(couldn't parse a tone-check response, try again)", "feedback": None}
    display = f"{result['feedback']}\n\nTry this instead:\n{result['rewrite']}"
    conversation.append({"role": "assistant", "content": raw, "visible": display, "hidden": False})
    return {"reply": display, "feedback": result["feedback"]}


@app.post("/api/written-sessions/{session_id}/messages")
async def post_written_message(session_id: str, body: Message):
    purge_idle_conversations()
    with db() as conn:
        session = get_written_session(conn, session_id)
        if session is None:
            return JSONResponse({"error": "no such written session"}, status_code=404)
        touch(session_id)
        if session_id not in WRITTEN_CONVERSATIONS:
            WRITTEN_CONVERSATIONS[session_id] = []
        WRITTEN_CONVERSATIONS[session_id].append({"role": "user", "content": body.content, "hidden": False})
        turn_number = sum(1 for m in WRITTEN_CONVERSATIONS[session_id] if m["role"] == "user" and not m.get("hidden"))
        log_event(conn, session_id, "written", "turn", turn_number)
        result = written_facilitator_reply(session_id, conn)
        if result["feedback"] is not None:
            fields = {"preview": truncate(result["feedback"], 70)}
            if not session["title"]:
                fields["title"] = truncate(body.content, 50)
            set_clause = ", ".join(f"{k} = ?" for k in fields)
            conn.execute(
                f"UPDATE written_sessions SET {set_clause}, updated_at = ? WHERE id = ?",
                (*fields.values(), time.time(), session_id),
            )
        session = get_written_session(conn, session_id)
    return {"reply": result["reply"], "session": session}


# Two surveys, deliberately separate instruments, not one form reused twice:
# the pre-use one (static/survey.html, below) is a discovery/outreach
# instrument sent to prospective manager testers to gauge their existing
# conflict-management pressures and interest in Seam's 3 offerings BEFORE
# they've used the app at all -- answers have to be uncontaminated by
# having just seen Seam work, or "how confident do you feel handling this"
# would be measuring the demo, not their actual baseline. The second one
# (static/survey-after.html, /api/survey/post further down) is post-use
# feedback on a specific case they just worked, the Seam equivalent of
# ../thimble's /api/survey ("how did that go"). Same "nothing about a real
# case/conversation is recorded" boundary as the rest of this file applies
# to both -- these are the tester's own opinions, not case content.
#
# Shares the same Google Sheet (GOOGLE_SHEET_ID) as ../thimble's survey, on
# its own "Seam" worksheet tab rather than a separate spreadsheet, per
# explicit request -- same service account
# (GOOGLE_SERVICE_ACCOUNT_JSON), copied into this app's own .env from
# ../thimble/.env since each app loads its env independently. In
# production, Render's dashboard needs both vars added to Seam's own
# service the same way they're already set on Thimble's -- not something
# this session can do from here.
SURVEY_FILE = ROOT / "survey_responses.jsonl"
GOOGLE_SHEET_ID = os.environ.get("GOOGLE_SHEET_ID", "")
GOOGLE_SERVICE_ACCOUNT_JSON = os.environ.get("GOOGLE_SERVICE_ACCOUNT_JSON", "")
# Separate from the Sheet above: cases.db backups (see backup_db_once() up
# in the Storage section) are a real SQLite file, not tabular rows, so they
# go to a Drive folder instead of a Sheet. Same service account, narrower
# "drive.file" scope (only files/folders this app itself created or was
# handed), since nothing else here needs broader Drive access. One-time
# setup: create a Drive folder, share it with the service account's
# client_email as Editor (same as the Sheet above), then set
# GOOGLE_DRIVE_BACKUP_FOLDER_ID to that folder's id (the segment after
# /folders/ in its URL) in Render's env and in this app's own .env.
GOOGLE_DRIVE_BACKUP_FOLDER_ID = os.environ.get("GOOGLE_DRIVE_BACKUP_FOLDER_ID", "")
SURVEY_WORKSHEET_TITLE = "Seam"
SURVEY_SHEET_HEADER = [
    "Timestamp", "Conflict frequency", "First move", "Confidence (1-5)",
    "Feels judged", "Pressure source", "How managed",
    "Useful: Conflicts (1-5)", "Would use: Conflicts",
    "Useful: Written (1-5)", "Would use: Written",
    "Useful: Meetings (1-5)", "Would use: Meetings",
    "Team size", "Overall interest (1-5)", "Email", "Comments", "Test",
]
_sheet = None
_sheet_init_failed = False


def get_survey_sheet():
    """Returns the "Seam" worksheet of GOOGLE_SHEET_ID (the same spreadsheet
    ../thimble's survey writes to, its own tab), authenticated via the same
    service account. Creates the worksheet with its header row on first use
    if it doesn't exist yet. Returns None, logging why, if either env var is
    unset or auth fails -- a survey submission still succeeds either way,
    falling back to SURVEY_FILE/stdout below. See ../thimble/server.py's
    own get_survey_sheet() for the one-time Google Cloud Console setup
    steps (already done once for that service account/sheet)."""
    global _sheet, _sheet_init_failed
    if _sheet is not None or _sheet_init_failed:
        return _sheet
    if not GOOGLE_SHEET_ID or not GOOGLE_SERVICE_ACCOUNT_JSON:
        _sheet_init_failed = True
        return None
    try:
        info = json.loads(GOOGLE_SERVICE_ACCOUNT_JSON)
        creds = GoogleCredentials.from_service_account_info(
            info, scopes=["https://www.googleapis.com/auth/spreadsheets"]
        )
        spreadsheet = gspread.authorize(creds).open_by_key(GOOGLE_SHEET_ID)
        try:
            _sheet = spreadsheet.worksheet(SURVEY_WORKSHEET_TITLE)
        except gspread.WorksheetNotFound:
            _sheet = spreadsheet.add_worksheet(
                title=SURVEY_WORKSHEET_TITLE, rows=1000, cols=len(SURVEY_SHEET_HEADER)
            )
            _sheet.append_row(SURVEY_SHEET_HEADER, table_range="A1")
    except Exception as e:
        print(f"[survey] Google Sheets auth/open failed, falling back to local log: {e}", flush=True)
        _sheet_init_failed = True
        return None
    return _sheet


def _drive_session() -> AuthorizedSession | None:
    if not GOOGLE_DRIVE_BACKUP_FOLDER_ID or not GOOGLE_SERVICE_ACCOUNT_JSON:
        return None
    info = json.loads(GOOGLE_SERVICE_ACCOUNT_JSON)
    creds = GoogleCredentials.from_service_account_info(
        info, scopes=["https://www.googleapis.com/auth/drive.file"]
    )
    return AuthorizedSession(creds)


def upload_backup_to_drive(path: Path) -> None:
    """Uploads one cases.db backup file to GOOGLE_DRIVE_BACKUP_FOLDER_ID, then
    prunes that folder to BACKUP_KEEP -- the Drive-side mirror of what
    backup_db_once() already does to apps/seam/backups/ on local disk, so a
    Render redeploy (which wipes local disk, see STATUS.md) doesn't also
    wipe the only copy of recent backups."""
    session = _drive_session()
    if session is None:
        return
    metadata = {"name": path.name, "parents": [GOOGLE_DRIVE_BACKUP_FOLDER_ID]}
    resp = session.post(
        "https://www.googleapis.com/upload/drive/v3/files?uploadType=multipart",
        files={
            "metadata": (None, json.dumps(metadata), "application/json"),
            "file": (path.name, path.read_bytes(), "application/x-sqlite3"),
        },
    )
    resp.raise_for_status()

    listing = session.get(
        "https://www.googleapis.com/drive/v3/files",
        params={
            "q": f"'{GOOGLE_DRIVE_BACKUP_FOLDER_ID}' in parents and trashed = false",
            "fields": "files(id, name, createdTime)",
            "orderBy": "createdTime",
            "pageSize": 1000,
        },
    )
    listing.raise_for_status()
    files = listing.json().get("files", [])
    for old in files[:-BACKUP_KEEP]:
        session.delete(f"https://www.googleapis.com/drive/v3/files/{old['id']}").raise_for_status()


SURVEY_RADIO_FIELDS = {
    "conflict_frequency": {"rarely", "occasionally", "regularly", "constantly"},
    "first_move": {"talk_direct", "loop_in_hr_or_manager", "wait_and_see", "other"},
    "feels_judged": {"yes", "somewhat", "no"},
    "pressure_source": {"leadership", "hr", "employees", "myself", "not_much"},
    "would_use_conflicts": {"yes", "maybe", "no"},
    "would_use_written": {"yes", "maybe", "no"},
    "would_use_meetings": {"yes", "maybe", "no"},
    "team_size": {"1-3", "4-8", "9-15", "16+"},
}
SURVEY_SCALE_FIELDS = ("confidence", "useful_conflicts", "useful_written", "useful_meetings", "overall_interest")


@app.post("/api/survey")
async def submit_survey(request: Request):
    data = await request.json()
    if data.get("conflict_frequency") not in SURVEY_RADIO_FIELDS["conflict_frequency"]:
        return JSONResponse({"error": "conflict_frequency is required"}, status_code=400)
    radios = {}
    for field, valid_values in SURVEY_RADIO_FIELDS.items():
        value = data.get(field)
        if value not in valid_values and value is not None:
            return JSONResponse({"error": f"invalid {field} value"}, status_code=400)
        radios[field] = value
    scales = {}
    for field in SURVEY_SCALE_FIELDS:
        value = data.get(field)
        if value is not None and (not isinstance(value, int) or not (1 <= value <= 5)):
            return JSONResponse({"error": f"{field} must be an integer 1-5"}, status_code=400)
        scales[field] = value
    # Generous caps, not unbounded -- this is open free text from an
    # unauthenticated page.
    email = str(data.get("email") or "")[:200]
    pressure_management = str(data.get("pressure_management") or "")[:4000]
    comments = str(data.get("comments") or "")[:4000]
    is_test = bool(data.get("is_test"))
    record = {
        "ts": time.time(),
        **radios,
        **scales,
        "email": email,
        "pressure_management": pressure_management,
        "comments": comments,
        "is_test": is_test,
    }
    sheet = get_survey_sheet()
    if sheet is not None:
        try:
            # table_range pins where gspread appends, same reasoning as
            # ../thimble/server.py's own append_row call -- without it, a
            # real submission there once landed with every value shifted
            # columns off from auto-detection.
            await run_in_threadpool(
                sheet.append_row,
                [
                    time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(record["ts"])) + " UTC",
                    radios["conflict_frequency"] or "",
                    radios["first_move"] or "",
                    scales["confidence"] if scales["confidence"] is not None else "",
                    radios["feels_judged"] or "",
                    radios["pressure_source"] or "",
                    pressure_management,
                    scales["useful_conflicts"] if scales["useful_conflicts"] is not None else "",
                    radios["would_use_conflicts"] or "",
                    scales["useful_written"] if scales["useful_written"] is not None else "",
                    radios["would_use_written"] or "",
                    scales["useful_meetings"] if scales["useful_meetings"] is not None else "",
                    radios["would_use_meetings"] or "",
                    radios["team_size"] or "",
                    scales["overall_interest"] if scales["overall_interest"] is not None else "",
                    email,
                    comments,
                    "TEST" if is_test else "",
                ],
                table_range=f"A1:{chr(ord('A') + len(SURVEY_SHEET_HEADER) - 1)}1",
            )
        except Exception as e:
            # A real write failure (quota, revoked share, transient network
            # error) shouldn't lose the response -- it still lands in the
            # fallback log below.
            print(f"[survey] Sheets append failed, response saved to local log only: {e}", flush=True)
    with SURVEY_FILE.open("a") as f:
        f.write(json.dumps(record) + "\n")
    print(f"[survey] {json.dumps(record)}", flush=True)
    return {"ok": True}


# Post-use survey (static/survey-after.html) -- see the comment above
# SURVEY_FILE for how this differs from the pre-use one. Own file, own
# sheet tab, own cache variable: kept as a parallel block rather than
# generalizing get_survey_sheet() into something both share, since the two
# surveys have different fields/header and this only runs twice total.
SURVEY_POST_FILE = ROOT / "survey_responses_post.jsonl"
SURVEY_POST_WORKSHEET_TITLE = "Seam Post-Use"
SURVEY_POST_SHEET_HEADER = [
    "Timestamp", "Overall (1-5)", "Read felt right", "Changed approach",
    "Plan panel value", "Would use for real case", "Issues", "Comments", "Email", "Test",
]
_sheet_post = None
_sheet_post_init_failed = False


def get_survey_post_sheet():
    """Same auth/create-if-missing pattern as get_survey_sheet() above, just
    against the "Seam Post-Use" tab of the same spreadsheet instead of
    "Seam". See that function's docstring for the one-time setup notes."""
    global _sheet_post, _sheet_post_init_failed
    if _sheet_post is not None or _sheet_post_init_failed:
        return _sheet_post
    if not GOOGLE_SHEET_ID or not GOOGLE_SERVICE_ACCOUNT_JSON:
        _sheet_post_init_failed = True
        return None
    try:
        info = json.loads(GOOGLE_SERVICE_ACCOUNT_JSON)
        creds = GoogleCredentials.from_service_account_info(
            info, scopes=["https://www.googleapis.com/auth/spreadsheets"]
        )
        spreadsheet = gspread.authorize(creds).open_by_key(GOOGLE_SHEET_ID)
        try:
            _sheet_post = spreadsheet.worksheet(SURVEY_POST_WORKSHEET_TITLE)
        except gspread.WorksheetNotFound:
            _sheet_post = spreadsheet.add_worksheet(
                title=SURVEY_POST_WORKSHEET_TITLE, rows=1000, cols=len(SURVEY_POST_SHEET_HEADER)
            )
            _sheet_post.append_row(SURVEY_POST_SHEET_HEADER, table_range="A1")
    except Exception as e:
        print(f"[survey/post] Google Sheets auth/open failed, falling back to local log: {e}", flush=True)
        _sheet_post_init_failed = True
        return None
    return _sheet_post


SURVEY_POST_RADIO_FIELDS = {
    "read_felt_right": {"yes", "partly", "no"},
    "changed_approach": {"yes", "somewhat", "no"},
    "plan_panel_value": {"both", "mostly_chat", "mostly_plan", "neither"},
    "would_use_real_case": {"yes", "maybe", "no"},
}


@app.post("/api/survey/post")
async def submit_survey_post(request: Request):
    data = await request.json()
    overall_rating = data.get("overall_rating")
    if not isinstance(overall_rating, int) or not (1 <= overall_rating <= 5):
        return JSONResponse({"error": "overall_rating must be an integer 1-5"}, status_code=400)
    radios = {}
    for field, valid_values in SURVEY_POST_RADIO_FIELDS.items():
        value = data.get(field)
        if value not in valid_values and value is not None:
            return JSONResponse({"error": f"invalid {field} value"}, status_code=400)
        radios[field] = value
    issues_raw = data.get("issues") or []
    if not isinstance(issues_raw, list):
        return JSONResponse({"error": "issues must be a list"}, status_code=400)
    issues = [str(i)[:40] for i in issues_raw][:10]
    comments = str(data.get("comments") or "")[:4000]
    email = str(data.get("email") or "")[:200]
    is_test = bool(data.get("is_test"))
    record = {
        "ts": time.time(),
        "overall_rating": overall_rating,
        **radios,
        "issues": issues,
        "comments": comments,
        "email": email,
        "is_test": is_test,
    }
    sheet = get_survey_post_sheet()
    if sheet is not None:
        try:
            await run_in_threadpool(
                sheet.append_row,
                [
                    time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(record["ts"])) + " UTC",
                    overall_rating,
                    radios["read_felt_right"] or "",
                    radios["changed_approach"] or "",
                    radios["plan_panel_value"] or "",
                    radios["would_use_real_case"] or "",
                    ", ".join(issues),
                    comments,
                    email,
                    "TEST" if is_test else "",
                ],
                table_range=f"A1:{chr(ord('A') + len(SURVEY_POST_SHEET_HEADER) - 1)}1",
            )
        except Exception as e:
            print(f"[survey/post] Sheets append failed, response saved to local log only: {e}", flush=True)
    with SURVEY_POST_FILE.open("a") as f:
        f.write(json.dumps(record) + "\n")
    print(f"[survey/post] {json.dumps(record)}", flush=True)
    return {"ok": True}


# --- Live voice (Gemini Live + Flash, see live_voice.py) -----------------

import live_voice  # noqa: E402  (registers routes on the app defined above)
from types import SimpleNamespace  # noqa: E402


def _live_access_allowed(ws, allow_open: bool) -> bool:
    """The access gate for the live-voice socket, which the HTTP middleware
    never sees. Fails closed: with no codes configured (local dev) it's
    refused unless LIVE_VOICE_ALLOW_OPEN is set."""
    if not gate_enabled():
        return allow_open
    code = ws.cookies.get(ACCESS_COOKIE)
    return bool(company_for_code(code)) and not code_over_cap(code)


def _live_open_conversation(kind: str | None, id_: str) -> list[dict] | None:
    """The in-memory conversation a spoken stretch continues, or None if
    it's gone (ended, or swept after 30 idle minutes)."""
    if kind in CASE_SYSTEM_PROMPTS:
        with db() as conn:
            case = get_case(conn, id_)
            if case is None:
                return None
            if id_ not in CONVERSATIONS:
                CONVERSATIONS[id_] = []
                seed = seed_context_message(case, get_plan_steps(conn, id_))
                if seed:
                    CONVERSATIONS[id_].append({"role": "user", "content": seed, "hidden": True})
                    CONVERSATIONS[id_].append({"role": "assistant", "content": "Got it, picking this back up.", "hidden": True})
        touch(id_)
        return CONVERSATIONS[id_]
    store = {"meeting": MEETING_CONVERSATIONS, "written": WRITTEN_CONVERSATIONS}.get(kind)
    if store is None or id_ not in store:
        return None
    touch(id_)
    return store[id_]


async def _live_create_case(kind: str, history: list[dict]) -> dict:
    """Same as /api/resolve-general for a case: the spoken turns so far
    become the case's conversation (the same list object, so later turns
    keep landing in it). Already counted when the socket opened."""
    case = await create_case(CaseCreate(kind=kind))
    CONVERSATIONS[case["id"]] = history
    return case


def _live_case_payload(case_id: str) -> dict:
    with db() as conn:
        case = get_case(conn, case_id)
        if case is None:
            return {"case": None, "plan": []}
        case["roster"] = roster_for_case(case_id)
        return {"case": case, "plan": get_plan_steps(conn, case_id)}


def _live_apply_case_signal(case_id: str, signal: dict) -> dict:
    with db() as conn:
        if get_case(conn, case_id) is not None:
            apply_case_signal(conn, case_id, signal)
            case = get_case(conn, case_id)
            if case["handoff_ready"]:
                log_event(conn, case_id, case["kind"], "output_generated")
    return _live_case_payload(case_id)


def _live_log_turn(case_id: str, kind: str, turn: int) -> None:
    with db() as conn:
        log_event(conn, case_id, kind, "turn", turn)


live_voice.register(app, SimpleNamespace(
    access_allowed=_live_access_allowed,
    count_new_conversation=count_new_conversation,
    open_conversation=_live_open_conversation,
    create_case=_live_create_case,
    case_payload=_live_case_payload,
    apply_case_signal=_live_apply_case_signal,
    log_turn=_live_log_turn,
    touch=touch,
    redact=redact_names,
    strip_signal=strip_signal,
    with_first_reply=with_first_reply,
    case_prompts=CASE_SYSTEM_PROMPTS,
    general_prompt=GENERAL_SYSTEM_PROMPT,
    classify_prompt=CLASSIFY_SYSTEM_PROMPT,
    intro_text="Hi, I'm Thimble. What's been going on?",
))
