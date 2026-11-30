"""
Access codes tied to Stripe subscriptions.

When a company subscribes through one of the Payment Links on buy.html,
Stripe sends checkout.session.completed to /api/stripe/webhook, and the
server generates that company's access code and saves it on the Stripe
subscription's own metadata (thimble_access_code). Stripe is the only
store: Render's disk is wiped on every deploy, so a code kept there would
vanish, while the subscription is permanent and already the record of who
is paying. No new database, and nothing about any employee ever reaches
Stripe -- just the code and the company it belongs to.

A code works only while its subscription is active, trialing or past_due
(past_due keeps a company working through a failed card retry). Cancelled
or unpaid means the code stops working on the next refresh, with no manual
revoking.

Expected monthly conversations (for the usage cap in server.py) come from
the subscription quantity, i.e. the employee count the buyer chose:
max(quantity * ACCESS_SESSIONS_PER_SEAT, ACCESS_MIN_MONTHLY_SESSIONS).
Set thimble_monthly_sessions in the subscription's metadata in the Stripe
dashboard to override that for one company.

Talks to Stripe's REST API with `requests` (already a dependency) rather
than adding the stripe package for four calls.

Rotate a leaked code by hand:
    python3 stripe_codes.py rotate <old code or sub_... id>
The running server picks the new code up from the
customer.subscription.updated webhook that the metadata change triggers;
the old code stops working at that moment.
"""
import hashlib
import hmac
import math
import os
import secrets
import sys
import threading
import time

import requests

STRIPE_API = "https://api.stripe.com/v1"
STRIPE_SECRET_KEY = os.environ.get("STRIPE_SECRET_KEY", "")
STRIPE_WEBHOOK_SECRET = os.environ.get("STRIPE_WEBHOOK_SECRET", "")
STRIPE_ENABLED = bool(STRIPE_SECRET_KEY)
SESSIONS_PER_SEAT = float(os.environ.get("ACCESS_SESSIONS_PER_SEAT", "0.5"))
MIN_MONTHLY_SESSIONS = int(os.environ.get("ACCESS_MIN_MONTHLY_SESSIONS", "20"))
LIVE_STATUSES = {"active", "trialing", "past_due"}
CODE_KEY = "thimble_access_code"
COMPANY_KEY = "thimble_company"
MONTHLY_OVERRIDE_KEY = "thimble_monthly_sessions"
# No 0/O, 1/I/L: the code gets read off a Slack post or a breakroom sign.
CODE_ALPHABET = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"
SIGNATURE_TOLERANCE_SECONDS = 300

# checkout-code and the webhook can both arrive for the same new
# subscription at once; without this they could each write a different code.
_ensure_lock = threading.Lock()


def new_code() -> str:
    pick = lambda n: "".join(secrets.choice(CODE_ALPHABET) for _ in range(n))
    return f"THM-{pick(4)}-{pick(4)}"


def _get(path: str, params=None) -> dict:
    resp = requests.get(f"{STRIPE_API}{path}", params=params, auth=(STRIPE_SECRET_KEY, ""), timeout=20)
    resp.raise_for_status()
    return resp.json()


def _post(path: str, data: dict) -> dict:
    resp = requests.post(f"{STRIPE_API}{path}", data=data, auth=(STRIPE_SECRET_KEY, ""), timeout=20)
    resp.raise_for_status()
    return resp.json()


def verify_webhook(payload: bytes, signature_header: str) -> bool:
    """Stripe's documented scheme: HMAC-SHA256 of "<t>.<raw body>" with the
    endpoint's signing secret, compared against every v1= in the header,
    and a timestamp within tolerance so an old event can't be replayed."""
    if not (STRIPE_WEBHOOK_SECRET and signature_header):
        return False
    parts = [p.split("=", 1) for p in signature_header.split(",") if "=" in p]
    timestamps = [v for k, v in parts if k == "t"]
    signatures = [v for k, v in parts if k == "v1"]
    if not timestamps or not signatures:
        return False
    try:
        if abs(time.time() - int(timestamps[0])) > SIGNATURE_TOLERANCE_SECONDS:
            return False
    except ValueError:
        return False
    signed = timestamps[0].encode() + b"." + payload
    expected = hmac.new(STRIPE_WEBHOOK_SECRET.encode(), signed, hashlib.sha256).hexdigest()
    return any(hmac.compare_digest(expected, s) for s in signatures)


def expected_monthly(subscription: dict) -> int:
    override = (subscription.get("metadata") or {}).get(MONTHLY_OVERRIDE_KEY)
    if override and str(override).isdigit() and int(override) > 0:
        return int(override)
    items = (subscription.get("items") or {}).get("data") or []
    seats = sum(int(i.get("quantity") or 0) for i in items) or 1
    return max(math.ceil(seats * SESSIONS_PER_SEAT), MIN_MONTHLY_SESSIONS)


def company_from_checkout(session: dict) -> str:
    details = session.get("customer_details") or {}
    if details.get("business_name"):
        return details["business_name"]
    if details.get("name"):
        return details["name"]
    email = details.get("email") or ""
    return email.split("@")[-1] if "@" in email else "Unnamed company"


def ensure_code(subscription_id: str, company: str) -> dict:
    """Returns the subscription with an access code on it, creating and
    saving one first if it doesn't have one yet. Safe to call repeatedly."""
    with _ensure_lock:
        sub = _get(f"/subscriptions/{subscription_id}")
        meta = sub.get("metadata") or {}
        if meta.get(CODE_KEY):
            return sub
        return _post(f"/subscriptions/{subscription_id}", {
            f"metadata[{CODE_KEY}]": new_code(),
            f"metadata[{COMPANY_KEY}]": meta.get(COMPANY_KEY) or company,
        })


def code_for_checkout(session_id: str) -> dict | None:
    """For the thank-you page: the code for a just-paid checkout session,
    or None if the session isn't a completed subscription checkout."""
    session = _get(f"/checkout/sessions/{session_id}")
    if session.get("mode") != "subscription" or session.get("status") != "complete" or not session.get("subscription"):
        return None
    sub = ensure_code(session["subscription"], company_from_checkout(session))
    meta = sub.get("metadata") or {}
    return {"code": meta[CODE_KEY], "company": meta.get(COMPANY_KEY), "subscription": sub}


def load_live_codes() -> dict[str, tuple[str, int]]:
    """{code: (company, expected monthly conversations)} for every
    subscription that is currently paid up. Raises on any Stripe error so
    the caller can keep its last good copy instead of locking everyone out."""
    codes: dict[str, tuple[str, int]] = {}
    params = {"status": "all", "limit": 100}
    while True:
        page = _get("/subscriptions", params)
        for sub in page.get("data", []):
            meta = sub.get("metadata") or {}
            if sub.get("status") in LIVE_STATUSES and meta.get(CODE_KEY):
                codes[meta[CODE_KEY].upper()] = (meta.get(COMPANY_KEY) or "Unnamed company", expected_monthly(sub))
        if not page.get("has_more") or not page.get("data"):
            return codes
        params["starting_after"] = page["data"][-1]["id"]


def rotate(code_or_subscription: str) -> tuple[str, str]:
    """Replaces a subscription's code. Returns (company, new code)."""
    target = code_or_subscription.strip()
    if not target.startswith("sub_"):
        params = {"status": "all", "limit": 100}
        match = None
        while match is None:
            page = _get("/subscriptions", params)
            match = next((s for s in page.get("data", []) if (s.get("metadata") or {}).get(CODE_KEY, "").upper() == target.upper()), None)
            if match is None and not page.get("has_more"):
                raise SystemExit(f"No subscription has the code {target}")
            if page.get("data"):
                params["starting_after"] = page["data"][-1]["id"]
        target = match["id"]
    code = new_code()
    sub = _post(f"/subscriptions/{target}", {f"metadata[{CODE_KEY}]": code})
    return (sub.get("metadata") or {}).get(COMPANY_KEY) or "Unnamed company", code


if __name__ == "__main__":
    from pathlib import Path

    from dotenv import load_dotenv

    load_dotenv(Path(__file__).parent / ".env")
    STRIPE_SECRET_KEY = os.environ.get("STRIPE_SECRET_KEY", "")
    if len(sys.argv) != 3 or sys.argv[1] != "rotate":
        raise SystemExit("usage: python3 stripe_codes.py rotate <old code or sub_... id>")
    if not STRIPE_SECRET_KEY:
        raise SystemExit("STRIPE_SECRET_KEY isn't set (in .env or the environment)")
    company, code = rotate(sys.argv[2])
    print(f"{company}: new code {code}. The old one stops working as soon as the server gets Stripe's update.")
