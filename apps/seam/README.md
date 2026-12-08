# Seam

The product-facing name for this app is **Seam**, from joining two people's working relationship back together rather than just mediating a one-off dispute. (Note: an earlier version of this README used "Loom" for this app; that name is reserved elsewhere in `../../IDEAS.md` for a separate, unbuilt async sprint-retro tool, so this app was renamed to Seam to match.)

A conflict-case manager for people managers, not employees. A manager opens a case about a direct report in conflict (with a peer, with someone on another team, or with another direct report), talks it through with Thimble as one continuous chat, and keeps a running plan of agreed next steps. See `STATUS.md`'s "New product idea sketched and mocked: `seam`" entry for the original design writeup, and the docs below for the fuller reasoning:

- `PHILOSOPHY.md`: the product philosophy, conflict as task/process/relationship, why task conflict mutates into personal conflict, why peer-led resolution outlasts managerial arbitration, and the core reframe (action plan, not "conflict resolution").
- `WORKFLOW.md`: the concrete manager-facing flow, the step-by-step action-plan pattern, case-state persistence without breaking anonymity, and the decoupled hand-off into a peer-to-peer session.
- `THIMBLE_MINDSET.md`: the design-conversation notes this app's facilitator persona is drawn from. The actual running prompt is `../facilitator-case-plan-system-prompt.md`, which integrates this with `PHILOSOPHY.md` and `WORKFLOW.md`.
- `App.dc.html` / `canvas.json`: the original UI mockup, authored as a Claude Artifact (Design canvas). The real frontend is `static/index.html`, which implements the same two-pane chat layout plus the right-side "plan so far" panel. The mockup is kept for reference; its live editable version is at https://claude.ai/artifact/8HrMPhjifgqAUiKVzPHx2L, and it won't render standalone (it references `./support.js`, a runtime only the Artifact page provides).

## What's real here

A working FastAPI backend plus a plain HTML/JS frontend, single-user, local-only, no build step, same pattern as this repo's other small apps (`../thimble`, `../manager-coaching-app`). Text only, no voice.

Persistence is deliberately narrow, matching `WORKFLOW.md`'s anonymity design: each case's SQLite record holds only a role-anonymized state anchor (`tension_summary` / `last_action` / `next_action`, written by the facilitator itself via its `<mend_signal>` block) and the plan steps, never a transcript and never a name. The actual conversation text lives only in the running server process's memory and is lost on restart; reopening a case after a restart re-seeds a fresh conversation from the stored anchor and plan instead of replaying old messages, so Thimble still picks the case back up without needing the exact prior wording.

Verified live against the real Claude API: creating a case, getting the opening line ("What's going on?"), a multi-turn conversation that correctly built up `tension_summary` while never storing a name, and plan-step add/toggle/note all round-tripped correctly. Caught and fixed one real bug this way: an early version of the system prompt let the facilitator's own reply text echo back a name the manager had used ("what did Marcus's feedback look like"), even though the persisted anchor was already correctly role-based. The prompt now says explicitly this applies to every reply, not just what gets saved, and a retest confirmed it holds.

**Team retros (Thimble Retro).** The top bar's "Create a group session" button sets up a retro and returns a 6-character code; team members go to `/join` (live: `withthimble.com/join`), type it, and have a private interview with Thimble. Once 4 people have confirmed their points, the manager can run the team pattern report from "Team retros" in the menu. Backend in `retro.py`, join page in `static/join.html`, hermetic tests in `tests/test_retro.py` (`SEAM_TEST_MODE=true .venv/bin/python tests/test_retro.py`). Only confirmed findings are stored, and they're deleted when the report is made. The owner key lives only in the creating browser's localStorage, so clearing site data loses access to that retro's report.

One of `WORKFLOW.md`'s remaining pieces is wired in as a real action, not just prompt text:

- **Peer-session hand-off.** The facilitator sets `handoff_ready: true` in its `<mend_signal>` block on the turn it actually offers the hand-off (see `facilitator-case-plan-system-prompt.md`), which surfaces a "Start peer session" banner. Clicking it hits `POST /api/cases/{id}/handoff`, which mints a `suture` room code and returns two role links (`?code=...&role=a` / `role=b`) -- the same link pattern `suture` already uses for manual pairing. No case context crosses over: the two employees land in a brand-new joint session with zero knowledge of the manager's notes, matching `WORKFLOW.md`'s "zero context leakage" guarantee. The code is idempotent per case (stored as `handoff_code`), so reopening the case or the banner shows the same links rather than minting a new room. `suture` must be running (`JOINT_SESSION_BASE_URL` env var, defaults to `http://localhost:8421`) for the links to resolve; this app doesn't start it for you.

Not yet built: anything that reports the peer session's binary resolved/not-resolved status back to the manager's case -- `suture` has no mechanism today to notify anything on completion, so that's still a manual follow-up conversation, not wired automatically.

The "managing up" translator (`WORKFLOW.md`'s executive-update scripting) stays purely conversational, no dedicated button: the facilitator prompt's own "Managing up, on request" section already tells Thimble to produce the scripted update when the manager asks for it in chat, which needs no app-level wiring to work.

## Setup

```bash
cd seam
python3.11 -m venv .venv   # or any Python 3.10-3.12
source .venv/bin/activate
pip install -r requirements.txt
```

You need your own Anthropic API key (from console.anthropic.com). Create a file called `.env` in this directory (it's git-ignored, never commit it or paste it anywhere else) containing:

```
ANTHROPIC_API_KEY=sk-ant-...
```

## Run

```bash
uvicorn server:app --reload --port 8426
```

Open http://localhost:8426 in a browser. Click the `+` next to "Cases" to start a new one; Thimble opens with "What's going on?"

`cases.db` (SQLite, git-ignored) is created in this directory on first run.

## Access codes and usage cap

**The gate is currently switched off** (since 2026-12-03): anyone can open the app without a code, even with `ACCESS_CODES` or `STRIPE_SECRET_KEY` set. Set `ACCESS_GATE=on` (in `.env` or on Render, then restart) to require codes again. Stripe purchases still create codes while it's off.

Unset by default (local dev needs no setup). Set `ACCESS_CODES` in `.env` (and on Render) to require a code before any page or `/api/*` call is served. It's one JSON object with one code per company:

```
ACCESS_CODES={"ACME-7Q2X": {"company": "Acme Inc", "monthly_sessions": 150}, "BOLT-9K4M": "Bolt Co"}
```

Someone without the cookie is sent to `gate` (or gets a 401 on API calls), enters the code once, and it's remembered for 30 days. All redirects and the gate's own requests are relative, so this works under `/app/` in production.

`monthly_sessions` (optional, per code) turns on the usage cap: the number of new conversations you expect the company to start in a month, counted at the first `/api/classify` turn (or a direct `POST` to create a case or session). At `ACCESS_WARN_MULTIPLE` times that (default 2) the server logs a warning and, if SMTP is configured, emails `ACCESS_ALERT_EMAIL` once that month, so you can send the company a new code before anyone is locked out. At `ACCESS_CAP_MULTIPLE` times that (default 3) the code stops starting new conversations until the UTC month rolls over; conversations already underway keep going, and the gate page tells the person to ask whoever shared the code for the current one. A code given as just a company name has no cap.

To rotate a code, swap it in `ACCESS_CODES` and restart. Counts are kept per code per month in `access_usage.json` (no case ids or anything about who started them), which survives a restart but not a Render redeploy.

## Access codes from Stripe

With `STRIPE_SECRET_KEY` set, every paying company gets its code automatically: when Stripe confirms a subscription checkout, the app generates a code like `THM-7QK2-M9XD` and saves it on that subscription's metadata (`thimble_access_code`, plus `thimble_company`). Stripe is the only store, since Render's disk is wiped on each deploy. Codes from `ACCESS_CODES` keep working alongside these, for pilots and testers. Codes aren't case-sensitive.

- **Works while paid up.** A code is accepted while its subscription is `active`, `trialing` or `past_due`, and stops working once it's cancelled or unpaid. The app reloads the live codes at startup, every 5 minutes, and on every subscription webhook. If Stripe can't be reached it keeps the last list it had, so an outage never locks out paying companies.
- **Usage cap.** Expected monthly conversations are `max(employees bought x ACCESS_SESSIONS_PER_SEAT, ACCESS_MIN_MONTHLY_SESSIONS)`, defaults 0.5 and 20, so a 100-employee company expects 50 and is capped at 150. To change it for one company, set `thimble_monthly_sessions` in that subscription's metadata in the Stripe dashboard.
- **Thank-you page.** `buy-thanks.html` reads `?session_id=` from Stripe's redirect and shows the buyer their code via `GET /api/stripe/checkout-code`.
- **Rotating a leaked code:** `.venv/bin/python3 stripe_codes.py rotate <old code or sub_ id>` (needs `STRIPE_SECRET_KEY` in `.env`). It prints the new code; the old one stops working as soon as the server gets Stripe's update webhook.

One-time setup:

1. Stripe, **Developers > API keys > Create restricted key**: Subscriptions **Write**, Checkout Sessions **Read**, nothing else. Set it as `STRIPE_SECRET_KEY` on Render.
2. Stripe, **Developers > Webhooks > Add endpoint**: `https://withthimble.com/app/api/stripe/webhook`, events `checkout.session.completed`, `customer.subscription.created`, `customer.subscription.updated`, `customer.subscription.deleted`. Copy its signing secret into `STRIPE_WEBHOOK_SECRET` on Render.
3. On both Payment Links, set the after-payment redirect to `https://withthimble.com/buy-thanks.html?session_id={CHECKOUT_SESSION_ID}`.
4. Optional: turn on business name collection on the Payment Links so the company name comes through properly (otherwise it falls back to the buyer's name, then their email domain).
