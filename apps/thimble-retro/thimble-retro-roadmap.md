# Thimble Retro — Product Roadmap

**Renamed 2026-11-21** (codename `Loom` stays as the directory/internal name; dated entries below predate the rename and keep using the old name, as the historical record of what was actually built at the time).

Loom is a pattern-only project retro tool: after a project/sprint wraps, it
interviews each team member separately, lets them be fully honest about
what happened, and distills answers across the group into recurring
structural/process patterns — never individual names or call-outs. The
rationale: naming names in a shared report makes people vulnerable to
blame, which suppresses honesty; stripping identity out and reporting only
patterns is what lets people actually tell the truth.

Full writeup: `../../IDEAS.md`'s "Pattern-only project retro" section.

Note: "Loom" is also used elsewhere in this repo as a sewing/textile
metaphor for the ephemeral runtime enclave (see
`../../docs/pitch-strategy/04_METAPHORS_AND_PRODUCT_LEXICON.md`'s "The
Loom" entry) — that's a different, unrelated use of the same word and isn't
this app.

Per the 2026-10-17 app-concept ranking in `../../IDEAS.md`, Loom ranks #4 of
seven: real recurring pull (every team does retros; "retros surface
complaints but never fix the structural cause" is a known failure mode),
good differentiated mechanism (private interviews distilled into structural
patterns, e.g. "team's overworked, that's why PRs slip" — not anonymization
of blame, root-cause diagnosis), but furthest from built of the ranked apps
and lower-stakes pain than the top three.

## Phase 0 — Concept

- [x] Scope the interview flow: what Loom asks each team member,
      separately, after a project/sprint wraps (`apps/facilitator-loom-intake-system-prompt.md`)
- [x] Per-person interview prototype, text only, local (`server.py` +
      `static/index.html`), browser-pane verified end to end
- [x] Build the distillation/pattern-extraction logic
      (`apps/facilitator-loom-distillation-system-prompt.md` +
      `server.py`'s `/api/distill`): reads every confirmed contributor's
      findings for a sprint, only reports a pattern corroborated by at
      least 2 independent contributors (substance match, not matching
      wording), drops uncorroborated singletons entirely rather than
      softening them. Browser-pane verified with 4 simulated interviews:
      correctly merged 3 differently-worded review-bottleneck complaints
      into one structural pattern, correctly excluded two singleton
      positive findings (standups, deploys) from "what's working" since
      neither had a second corroborating contributor.
- [x] Decide the minimum team size before "patterns" stop being traceable
      back to an individual by elimination. **2026-12-13: no minimum.** The
      user doesn't want team size to be a cap or a requirement, so the
      report runs once at least one person has confirmed an interview (it
      needs something to distill), and the manager decides when enough
      people have taken part. `LOOM_MIN_CONTRIBUTORS` is gone.
      Trade-off accepted, kept here so it isn't lost: the earlier floor was
      4 (set 2026-11-06), not 3, because with 3 people a point 2 of them
      raised can often be traced to them by the one who didn't raise it.
      With 2 people, every reported point was raised by both. That 4 was a
      conservative first guess, never tested against real team sizes or
      re-identification by writing style.
      The separate 2-person corroboration rule in the distill prompt is
      unchanged: a point only reaches the report if at least two people
      raised it. So a 1-person retro always reports no patterns (the prompt
      says so plainly), and small retros of 2 or 3 work but carry the risk
      above.
- [x] Per-person confirmation gate added to intake (Phase 3 of
      `facilitator-loom-intake-system-prompt.md`): nothing is recorded
      into a sprint's contributor pool until the person has seen a plain-
      language readback of their own findings and given an explicit,
      specific-to-that-readback yes (`confirmed: true` in the signal) —
      not just reaching the end of the conversation. They can drop, reword,
      or add findings before confirming, as many rounds as needed.
- [x] Decide output format (2026-11-21): aggregated pattern report only.
      Considered and rejected a Seam-style durable `plan_steps` table
      (Seam's case plan is meant to be revisited over weeks, which is a
      different job): Thimble Retro's one job is helping people be honest
      without fear of blame, not being a system of record for engineering
      process. Where the team's org keeps that report after (Jira,
      Confluence, nowhere) is out of scope, same as a scrum master's notes
      today. **2026-12-13:** the report is not emailed to anyone (the user's
      call; the 2026-11-21 plan to email it to whoever started the retro
      was never built and is dropped). The manager reads it in the app.
- [ ] Decide whether the live group session (not yet built -- see
      `../../system diagrams/spring-retro-flow.html`) produces anything
      beyond the pattern report, e.g. a decisions/action-items list the
      team lands on together during the call. No mechanism for this
      exists yet; the distillation step only extracts structural
      patterns (what's wrong/working), not commitments going forward.

## Phase 1: live inside the manager app

- [x] **2026-12-08: moved into `apps/seam`** (`retro.py`, `static/join.html`),
      started from the top-bar "Create a group session" button. Closes the
      gaps that kept this prototype off the live site: a retro is a
      server-issued code plus an owner key (no more free-text sprint name
      anyone could pull a report for), confirmed findings persist in the
      app db until the report runs and are then deleted, running the report
      closes the retro, and there's no unauthenticated reset. Team members
      join at `/join` with the code. Tests: `apps/seam/tests/test_retro.py`.
      This folder stays as the original standalone prototype.
- [ ] Ship it. Built and tested locally on 2026-12-08 but held back from
      deploy at the user's request: it's the planned direction, not ready
      to go live yet.
- [ ] Open question for shipping: persistence on the live site. Production
      runs `SEAM_TEST_MODE=true` (in-memory db), so a deploy or restart
      wipes open retros and the codes people were sent stop working.
      Options: attach a Render disk (small monthly cost, a few seconds of
      downtime per deploy) and turn test mode off, or keep it as is and
      avoid deploying while a retro is open.
- [ ] Tell the manager when the report is ready (today they have to open
      the retro to see the count).
- [ ] Decide whether the manager's own interview should count in the
      report (today nothing stops them joining with their own code).
- [ ] Open question (2026-12-08, undecided): should the code screen give
      the manager a private "manager link" to save? There are no accounts,
      so access to a retro's report is a secret key kept only in the
      browser that created it. Opening Thimble on another device, or
      clearing browser data, loses that retro's report. A saved link
      carrying the key would restore it on any device. Not worth it if
      managers nearly always use the same computer; revisit once real
      managers are running retros.

