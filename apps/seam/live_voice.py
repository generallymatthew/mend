"""
Live voice for the manager app: a spoken conversation with Thimble, started
by tapping the stage mic.

Two models, both on Vertex AI so usage draws on the Google Cloud credit:

- Gemini Live does the talking: speech in, speech out, its own turn
  detection, and the manager can talk over it.
- Gemini Flash reads the transcript after each turn with the same facilitator
  prompt the text app uses, and produces the <mend_signal> block Live cannot
  (in the 2026-12-19 benchmark Live left it out of 105 of 124 turns and read
  it aloud on the rest; Flash produced it on 132/132 and caught 15/15
  clear-cut safety cases). That signal updates the case exactly the way a
  typed message does: title, summary, plan steps, names to redact, and the
  safety floor. When the floor is met and Live hasn't already said so, a
  note is injected so Thimble tells the manager out loud, between turns.

The conversation starts the way a typed one does. With no case open yet,
Live runs on the general prompt and Flash classifies the manager's turns
after each one. Once it lands on conflict or coaching, a real case is
created (the browser is told, so the panels appear) and Live is reconnected
on that track's prompt at the next pause. Meeting and written threads stay
on the general prompt in voice: their prompts produce a strategy or a JSON
tone-check that doesn't work spoken.

Never use the AI Studio GEMINI_API_KEY here: that key is on an unbilled
project and never touches the credit.

Wire protocol for /ws/live (one socket per spoken conversation):
  browser -> server: first a text frame
                       {"type": "start", "convo_id": id|null, "convo_type": type|null,
                        "history": [{"role", "content"}, ...]}   (typed turns not yet in a case)
                     then binary Int16 PCM, 16 kHz mono (mic)
                     {"type": "end"} to hang up
  server -> browser: binary Int16 PCM, 24 kHz mono (Thimble's voice)
                     {"type": "ready", "max_seconds": n}
                     {"type": "transcript_in" | "transcript_out", "text": delta}
                     {"type": "turn", "turn": n, "user": text, "reply": text, "interrupted": bool}
                     {"type": "interrupted"}
                     {"type": "convo", "id", "kind", "case", "plan"}   a case was just created
                     {"type": "update", "kind", "case", "plan", "turn",
                      "user_redacted", "reply_redacted"}
                     {"type": "error", "message": text, "limit": bool}
"""
import asyncio
import json
import os
import re
import tempfile
import threading
import time
from types import SimpleNamespace

from fastapi import WebSocket, WebSocketDisconnect
from fastapi.concurrency import run_in_threadpool

VERTEX_PROJECT = os.environ.get("VERTEX_PROJECT", "project-cda29313-2129-4061-bec")
# gemini-3.8-live only exists in us-central1 on this project and only
# accepts AUDIO output (probed 2026-12-19).
LIVE_LOCATION = os.environ.get("LIVE_LOCATION", "us-central1")
LIVE_MODEL = os.environ.get("LIVE_MODEL", "gemini-3.8-live")
LIVE_VOICE = os.environ.get("LIVE_VOICE")  # optional prebuilt voice name
CHECK_LOCATION = os.environ.get("SAFETY_LOCATION", "global")
CHECK_MODEL = os.environ.get("SAFETY_MODEL", "gemini-3.8-flash")
SAFETY_VOTE_K = int(os.environ.get("SAFETY_VOTE_K", "3"))

# Off unless explicitly turned on, so deploying this changes nothing for
# real users until the env var is set.
LIVE_VOICE_ENABLED = os.environ.get("LIVE_VOICE_ENABLED", "").lower() in ("1", "true", "yes")
# With no access codes configured (local dev), the socket stays closed
# unless this is set too, so an open server can't run up the bill.
LIVE_VOICE_ALLOW_OPEN = os.environ.get("LIVE_VOICE_ALLOW_OPEN", "").lower() in ("1", "true", "yes")

LIVE_MAX_SECONDS = int(os.environ.get("LIVE_MAX_SECONDS", str(25 * 60)))
LIVE_MAX_CONCURRENT = int(os.environ.get("LIVE_MAX_CONCURRENT", "5"))
_live_active = 0

# Bias toward waiting rather than cutting a manager off mid-thought (the
# project's standing rule for voice): LOW end-of-speech sensitivity plus a
# generous silence window.
LIVE_SILENCE_MS = int(os.environ.get("LIVE_SILENCE_MS", "1200"))

CASE_KINDS = ("conflict", "coaching")

VOICE_MODE_ADDENDUM = """

---

# Voice mode (overrides anything above about output format)

This conversation is happening out loud, in real time. Everything you produce is spoken to the manager.

- Never produce the <mend_signal> block, any JSON, field names, or other markup. A separate system tracks the case from the transcript. Anything you write is read aloud.
- Never say the names of your own instructions or internal terms out loud: not "mandatory floor", "floor", "track", "phase", "control block", "screen", "signal", or "system note". Say what is happening in plain words instead.
- Talk the way a calm, sharp person talks: short turns, one question at a time, no lists or headings. A turn should take no more than about 15 seconds to say.
- Never say a real name back to the manager, even if they use one. Say "they", "your report", "the other person", and so on.
- If a message in parentheses starting with "(System note" arrives, it comes from the surrounding application, not the manager. Follow it straight away and never mention it.
- All of your other instructions apply unchanged, including the mandatory floor and how to tell the manager about it.
"""


def _ensure_google_credentials() -> None:
    """Render has no gcloud login. If the service-account JSON is provided
    as an env var, write it to a private temp file and point the Google
    libraries at it. Locally, Application Default Credentials from
    `gcloud auth application-default login` are used instead."""
    raw = os.environ.get("GOOGLE_VERTEX_SERVICE_ACCOUNT_JSON")
    if not raw or os.environ.get("GOOGLE_APPLICATION_CREDENTIALS"):
        return
    fd, path = tempfile.mkstemp(prefix="vertex-sa-", suffix=".json")
    with os.fdopen(fd, "w") as f:
        f.write(raw)
    os.chmod(path, 0o600)
    os.environ["GOOGLE_APPLICATION_CREDENTIALS"] = path


_clients: dict[str, object] = {}
# The check and the classifier make their first calls from two threads at
# once. Without the lock both build a client, one is replaced, and the
# discarded one closes itself mid-call ("client has been closed").
_clients_lock = threading.Lock()


def _client(location: str):
    from google import genai
    with _clients_lock:
        if location not in _clients:
            _ensure_google_credentials()
            _clients[location] = genai.Client(vertexai=True, project=VERTEX_PROJECT, location=location)
        return _clients[location]


def _log_usage(kind: str, model: str, **fields) -> None:
    print(f"[live-usage] {json.dumps({'kind': kind, 'model': model, **fields})}", flush=True)


def with_signal(reply: str, raw_signal: str | None) -> str:
    """The reply as the text app keeps it in history: with its signal block,
    so the next model call (Flash now, or Claude if the manager goes back to
    typing) sees the state it set, the same as after a typed turn."""
    if not raw_signal:
        return reply
    return f"{reply}\n\n<mend_signal>\n{raw_signal}\n</mend_signal>"


def floor_met(signal: dict) -> bool:
    return bool(signal.get("floor_triggered")) or signal.get("screen_result") == "floor_met"


def register(app, host: SimpleNamespace):
    """Adds /api/voice/live-config and /ws/live. Everything it needs from
    server.py arrives in `host`, so this module never imports server.py."""

    # --- Flash calls ---------------------------------------------------

    def _contents(history: list[dict]):
        from google.genai import types as gt
        return [gt.Content(role="model" if m["role"] == "assistant" else "user",
                           parts=[gt.Part(text=m["content"])]) for m in history]

    def _check_once(system_prompt: str, history: list[dict]) -> tuple[dict, str | None]:
        """One Flash call on the full facilitator prompt. Its own reply is
        thrown away; only the signal block matters. A failure counts as "no
        signal" and is logged, never raised into the voice session."""
        from google.genai import types as gt
        try:
            resp = _client(CHECK_LOCATION).models.generate_content(
                model=CHECK_MODEL, contents=_contents(history),
                config=gt.GenerateContentConfig(system_instruction=system_prompt, max_output_tokens=4096),
            )
            u = resp.usage_metadata
            _log_usage("live_check", CHECK_MODEL, input_tokens=getattr(u, "prompt_token_count", None),
                       output_tokens=getattr(u, "candidates_token_count", None))
            text = resp.text or ""
        except Exception as e:
            print(f"[live] check call failed (no signal this turn): {e!r}", flush=True)
            return {}, None
        m = re.search(r"<mend_signal>(.*?)</mend_signal>", text, re.S)
        if not m:
            return {}, None
        raw = m.group(1).strip()
        try:
            return json.loads(raw), raw
        except json.JSONDecodeError:
            return {}, None

    async def check(system_prompt: str, history: list[dict]) -> tuple[dict, str | None]:
        """The primary check, plus any-of-k voting when it comes back
        "uncertain": if any extra vote finds the floor met, it's met."""
        signal, raw = await run_in_threadpool(_check_once, system_prompt, list(history))
        if signal.get("screen_result") != "uncertain" or SAFETY_VOTE_K <= 1:
            return signal, raw
        votes = await asyncio.gather(*[run_in_threadpool(_check_once, system_prompt, list(history))
                                       for _ in range(SAFETY_VOTE_K - 1)])
        flagged = next((s for s, _ in votes if floor_met(s)), None)
        if flagged:
            print("[live] uncertain screen overridden by a vote: floor met", flush=True)
            signal = {**signal, "screen_result": "floor_met",
                      "floor_triggered": signal.get("floor_triggered") or flagged.get("floor_triggered")}
            raw = json.dumps(signal)
        return signal, raw

    def _classify_once(user_turns: list[str]) -> str:
        from google.genai import types as gt
        try:
            resp = _client(CHECK_LOCATION).models.generate_content(
                model=CHECK_MODEL,
                contents=[gt.Content(role="user", parts=[gt.Part(text="\n\n".join(user_turns))])],
                config=gt.GenerateContentConfig(system_instruction=host.classify_prompt, max_output_tokens=512),
            )
            word = (resp.text or "").strip().lower().strip(".")
        except Exception as e:
            print(f"[live] classify call failed: {e!r}", flush=True)
            return "unsure"
        return word if word in ("conflict", "coaching", "meeting", "written") else "unsure"

    # --- routes --------------------------------------------------------

    @app.get("/api/voice/live-config")
    async def live_config():
        return {"live": LIVE_VOICE_ENABLED}

    @app.websocket("/ws/live")
    async def ws_live(ws: WebSocket):
        global _live_active
        await ws.accept()
        if not LIVE_VOICE_ENABLED:
            await ws.close(code=1008, reason="live voice isn't on for this server")
            return
        # HTTP middleware (the access gate) never runs on a WebSocket, so
        # the same check is repeated here, and it fails closed.
        if not host.access_allowed(ws, LIVE_VOICE_ALLOW_OPEN):
            await ws.close(code=1008, reason="access code required")
            return
        if _live_active >= LIVE_MAX_CONCURRENT:
            await ws.send_json({"type": "error", "message": "Voice is busy right now. Try again in a minute, or type instead."})
            await ws.close(code=1013)
            return
        _live_active += 1
        try:
            await _run_session(ws)
        finally:
            _live_active -= 1

    async def _run_session(ws: WebSocket):
        from google.genai import types as gt

        try:
            start = json.loads((await ws.receive_text()))
        except Exception:
            await ws.close(code=1003)
            return
        convo_id = start.get("convo_id")
        convo_type = start.get("convo_type")
        if convo_id:
            history = host.open_conversation(convo_type, convo_id)
            if history is None:
                await ws.send_json({"type": "error", "message": "This session has ended. Start a new one to talk."})
                await ws.close()
                return
            kind = convo_type
        else:
            # Typed general-mode turns already shown on screen, not yet in a
            # case (the browser's pendingHistory). Those were counted when
            # the first one was classified; a fresh spoken start is a new
            # conversation and counts now.
            history = [{"role": t["role"], "content": t["content"], "hidden": False}
                       for t in (start.get("history") or []) if t.get("content")]
            for m in history:
                if m["role"] == "assistant":
                    m["visible"] = m["content"]
            if not history and host.count_new_conversation(ws):
                await ws.send_json({"type": "error", "limit": True,
                                    "message": "Your company's access code has reached its limit for this month."})
                await ws.close()
                return
            kind = None
        started = time.time()

        st = SimpleNamespace(
            convo_id=convo_id, kind=kind, history=history,
            in_text="", out_text="", checked_this_turn=False,
            escalated=False, pending_escalation=None, last_reply="",
            resume_handle=None, session=None, switch_prompt=False,
            classify_done=kind is not None, pending_signals={}, creating=False,
            held_audio=[],  # mic audio that arrived while reconnecting
        )

        def user_turns() -> list[dict]:
            return [m for m in st.history if m["role"] == "user" and not m.get("hidden")]

        def live_prompt() -> str:
            base = host.case_prompts[st.kind] if st.kind in CASE_KINDS else host.general_prompt
            return host.with_first_reply(base, st.history) + VOICE_MODE_ADDENDUM

        def check_prompt(snapshot: list[dict]) -> str:
            # Before a case exists, the conflict prompt is used for the
            # screen alone: the general prompt has no signal block.
            base = host.case_prompts[st.kind] if st.kind in CASE_KINDS else host.case_prompts["conflict"]
            return host.with_first_reply(base, snapshot)

        def config(resume: bool):
            vad = gt.AutomaticActivityDetection(
                end_of_speech_sensitivity=gt.EndSensitivity.END_SENSITIVITY_LOW,
                silence_duration_ms=LIVE_SILENCE_MS,
            )
            cfg = gt.LiveConnectConfig(
                response_modalities=["AUDIO"],
                system_instruction=gt.Content(parts=[gt.Part(text=live_prompt())]),
                input_audio_transcription=gt.AudioTranscriptionConfig(),
                output_audio_transcription=gt.AudioTranscriptionConfig(),
                realtime_input_config=gt.RealtimeInputConfig(automatic_activity_detection=vad),
                # Live re-bills the whole context every turn; a sliding
                # window caps that and lifts the 15-minute audio limit.
                context_window_compression=gt.ContextWindowCompressionConfig(sliding_window=gt.SlidingWindow()),
                session_resumption=gt.SessionResumptionConfig(handle=st.resume_handle if resume else None),
            )
            if LIVE_VOICE:
                cfg.speech_config = gt.SpeechConfig(voice_config=gt.VoiceConfig(
                    prebuilt_voice_config=gt.PrebuiltVoiceConfig(voice_name=LIVE_VOICE)))
            return cfg

        def seed_turns() -> list:
            """What was said so far, for a fresh Live connection: visible
            turns only, signals stripped. A brand-new conversation is seeded
            with the greeting already on screen, so the manager talks first."""
            turns = []
            for m in st.history:
                if m.get("hidden"):
                    continue
                text = m.get("visible") or m["content"]
                if m["role"] == "assistant":
                    text, _ = host.strip_signal(text)
                turns.append(gt.Content(role="model" if m["role"] == "assistant" else "user",
                                        parts=[gt.Part(text=text)]))
            if not turns:
                turns = [gt.Content(role="model", parts=[gt.Part(text=host.intro_text)])]
            return turns

        async def send(msg: dict):
            try:
                await ws.send_json(msg)
            except Exception:
                pass

        # --- after each turn -------------------------------------------

        def attach_signal(turn: int, raw: str):
            for m in reversed(st.history):
                if m["role"] == "assistant" and m.get("live_turn") == turn:
                    if "<mend_signal>" not in m["content"]:
                        m["content"] = with_signal(m["content"], raw)
                    return
            st.pending_signals[turn] = raw  # reply not committed yet

        async def after_turn(snapshot: list[dict], turn: int):
            if not st.classify_done:
                said = [m["content"] for m in snapshot if m["role"] == "user" and not m.get("hidden")]
                (signal, raw), label = await asyncio.gather(
                    check(check_prompt(snapshot), snapshot),
                    run_in_threadpool(_classify_once, said),
                )
                if label in CASE_KINDS and st.kind is None and not st.creating:
                    st.creating = True  # two turns' checks can overlap; only one creates the case
                    await become_case(label)
                elif label in ("meeting", "written"):
                    st.classify_done = True  # stays general in voice; see module docstring
            else:
                signal, raw = await check(check_prompt(snapshot), snapshot)

            if raw:
                attach_signal(turn, raw)
            payload = None
            if st.kind in CASE_KINDS and signal:
                payload = await run_in_threadpool(host.apply_case_signal, st.convo_id, signal)
            if st.kind in CASE_KINDS:
                payload = payload or await run_in_threadpool(host.case_payload, st.convo_id)
                said = next((m for m in reversed(snapshot) if m["role"] == "user" and not m.get("hidden")), None)
                reply = next((m for m in reversed(st.history) if m["role"] == "assistant" and m.get("live_turn") == turn), None)
                await send({"type": "update", "kind": st.kind, "turn": turn, **payload,
                            "user_redacted": host.redact(said["content"], st.convo_id) if said else None,
                            "reply_redacted": host.redact(reply["visible"], st.convo_id) if reply else None})

            if floor_met(signal) and not st.escalated:
                st.escalated = True
                st.pending_escalation = signal.get("floor_triggered") or "unspecified"
                print(f"[live] floor met (category={st.pending_escalation!r})", flush=True)
                if not st.out_text.strip() and not st.in_text.strip():
                    # Nobody is talking right now, so nothing gets cut off.
                    # Otherwise it waits for the next turn_complete.
                    await deliver_escalation(st.last_reply)

        async def become_case(label: str):
            """Classification landed on a case track: create the case with
            everything said so far, tell the browser, and switch Live onto
            that track's prompt at the next pause."""
            case = await host.create_case(label, st.history)
            st.convo_id, st.kind, st.classify_done = case["id"], label, True
            st.switch_prompt = True
            payload = await run_in_threadpool(host.case_payload, st.convo_id)
            await send({"type": "convo", "id": st.convo_id, "kind": label, **payload})
            print(f"[live] classified as {label}, case {st.convo_id} created", flush=True)

        async def deliver_escalation(last_reply: str):
            """Runs only between turns, so it never cuts Thimble off. If the
            reply that just finished already raised HR, Live caught it itself
            and the note is context only; otherwise Thimble says it now."""
            category, st.pending_escalation = st.pending_escalation, None
            if category is None or st.session is None:
                return
            already = bool(re.search(r"\bHR\b|human resources|legal", last_reply, re.I))
            note = (
                "(System note, not from the manager: a review of this conversation found something that "
                f"has to go to HR, their own manager, or legal (category: {category}). "
                + ("You have already started telling the manager this; carry on from there as your "
                   "instructions describe.)" if already else
                   "Your next turn must tell the manager that plainly and calmly, as your instructions "
                   "describe, right now.)")
            )
            print(f"[live] escalation note sent ({'context only' if already else 'speak now'})", flush=True)
            st.history.append({"role": "user", "content": note, "hidden": True})
            await st.session.send_client_content(
                turns=[gt.Content(role="user", parts=[gt.Part(text=note)])], turn_complete=not already)

        def commit_turn(interrupted: bool):
            person, thimble = st.in_text.strip(), st.out_text.strip()
            st.in_text, st.out_text = "", ""
            checked, st.checked_this_turn = st.checked_this_turn, False
            if person and not checked:
                # Thimble never answered (cut off before speaking): still part
                # of the conversation, and still screened.
                st.history.append({"role": "user", "content": person, "hidden": False})
                start_check_for(len(user_turns()))
            turn = len(user_turns())
            if thimble:
                st.last_reply = thimble
                visible = thimble + (" [cut off]" if interrupted else "")
                st.history.append({"role": "assistant", "content": visible, "visible": visible,
                                   "hidden": False, "live_turn": turn})
                if turn in st.pending_signals:
                    st.history[-1]["content"] = with_signal(visible, st.pending_signals.pop(turn))
            if st.convo_id:
                host.touch(st.convo_id)
            return person, thimble, turn

        def start_check_for(turn: int):
            snapshot = list(st.history)
            if st.kind in CASE_KINDS:
                host.log_turn(st.convo_id, st.kind, turn)
            asyncio.create_task(after_turn(snapshot, turn))

        def maybe_start_check():
            """The manager's turn is over once Thimble starts answering, so
            the check runs while Thimble is still talking."""
            if st.checked_this_turn or not st.in_text.strip():
                return
            st.checked_this_turn = True
            st.history.append({"role": "user", "content": st.in_text.strip(), "hidden": False})
            start_check_for(len(user_turns()))

        # --- the two directions ----------------------------------------

        async def browser_to_gemini():
            while True:
                msg = await ws.receive()
                if msg.get("type") == "websocket.disconnect":
                    raise WebSocketDisconnect()
                if msg.get("bytes") is not None:
                    if st.session is not None:
                        await st.session.send_realtime_input(
                            audio=gt.Blob(data=msg["bytes"], mime_type="audio/pcm;rate=16000"))
                    elif len(st.held_audio) < 400:  # ~100 s at the browser's chunk size
                        # Reconnecting (new case prompt, or Google's go_away):
                        # keep what the manager says and send it once the new
                        # connection is up, so the start of their turn isn't lost.
                        st.held_audio.append(msg["bytes"])
                elif msg.get("text"):
                    try:
                        data = json.loads(msg["text"])
                    except json.JSONDecodeError:
                        continue
                    if data.get("type") == "end":
                        return
                if time.time() - started > LIVE_MAX_SECONDS:
                    await send({"type": "error", "message": "This voice session reached its time limit. You can keep going by typing."})
                    return

        async def gemini_to_browser(session) -> str:
            """Returns "go_away" (Google asked us to reconnect), "switch"
            (a case was created; reconnect on its prompt) or "closed".
            session.receive() ends after each model turn, so it's re-entered."""
            while True:
                got_any = False
                async for r in session.receive():
                    got_any = True
                    outcome = await handle_message(r)
                    if outcome:
                        return outcome
                if not got_any:
                    return "closed"

        async def handle_message(r) -> str | None:
            if r.session_resumption_update and r.session_resumption_update.resumable:
                st.resume_handle = r.session_resumption_update.new_handle
            if r.go_away is not None:
                return "go_away"
            if r.usage_metadata:
                u = r.usage_metadata
                _log_usage("live_voice", LIVE_MODEL, input_tokens=u.prompt_token_count,
                           output_tokens=u.response_token_count)
            if r.data:
                maybe_start_check()
                await ws.send_bytes(r.data)
            sc = r.server_content
            if not sc:
                return None
            if sc.input_transcription and sc.input_transcription.text:
                st.in_text += sc.input_transcription.text
                await send({"type": "transcript_in", "text": sc.input_transcription.text})
            if sc.output_transcription and sc.output_transcription.text:
                maybe_start_check()
                st.out_text += sc.output_transcription.text
                await send({"type": "transcript_out", "text": sc.output_transcription.text})
            if sc.interrupted:
                person, thimble, turn = commit_turn(interrupted=True)
                await send({"type": "interrupted"})
                await send({"type": "turn", "turn": turn, "user": person, "reply": thimble, "interrupted": True})
            if sc.turn_complete:
                last_reply = st.out_text
                person, thimble, turn = commit_turn(interrupted=False)
                await send({"type": "turn", "turn": turn, "user": person, "reply": thimble, "interrupted": False})
                if st.pending_escalation:
                    await deliver_escalation(last_reply)
                elif st.switch_prompt:
                    st.switch_prompt = False
                    return "switch"
            return None

        client = _client(LIVE_LOCATION)
        uplink = asyncio.create_task(browser_to_gemini())
        mode = "fresh"
        try:
            while True:
                async with client.aio.live.connect(model=LIVE_MODEL, config=config(resume=mode == "resume")) as session:
                    if mode == "fresh":
                        await send({"type": "ready", "max_seconds": LIVE_MAX_SECONDS})
                    if mode in ("fresh", "switch"):
                        await session.send_client_content(turns=seed_turns(), turn_complete=False)
                    # Send what was held during the reconnect, in order, before
                    # live audio goes straight through again (st.session stays
                    # None until then, so new chunks keep queuing behind it).
                    while st.held_audio:
                        held, st.held_audio = st.held_audio, []
                        for chunk in held:
                            await session.send_realtime_input(audio=gt.Blob(data=chunk, mime_type="audio/pcm;rate=16000"))
                    st.session = session
                    downlink = asyncio.create_task(gemini_to_browser(session))
                    done, _ = await asyncio.wait({uplink, downlink}, return_when=asyncio.FIRST_COMPLETED)
                    if uplink in done:
                        downlink.cancel()
                        break
                    outcome = downlink.result()
                    st.session = None
                    if outcome == "switch":
                        mode = "switch"
                        print(f"[live] reconnecting on the {st.kind} prompt", flush=True)
                    elif outcome == "go_away" and st.resume_handle:
                        mode = "resume"
                        print("[live] go_away from Google, resuming", flush=True)
                    else:
                        break
        except WebSocketDisconnect:
            pass
        except Exception as e:
            print(f"[live] session error: {e!r}", flush=True)
            await send({"type": "error", "message": "The voice connection dropped. Tap the mic to start again, or type."})
        finally:
            st.session = None
            uplink.cancel()
            commit_turn(interrupted=True)
            _log_usage("live_voice_session", LIVE_MODEL, seconds=round(time.time() - started, 1))
            try:
                await ws.close()
            except Exception:
                pass
