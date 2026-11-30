"""Premium with Razorpay (api/src/billing.py; docs/strategy/premium/plan.md), against Postgres and a
fake Razorpay. Needs PG_TEST_URL; skipped without it, like the other API tests.

Each "edge case N" below is the numbered list in the plan, section 7.
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path

import psycopg
import pytest
from fastapi.testclient import TestClient

import billing
import supabase_stub
from jobs_api import create_app

PG = os.environ.get("PG_TEST_URL")
pytestmark = pytest.mark.skipif(not PG, reason="set PG_TEST_URL to a throwaway Postgres database")

ASHA = "00000000-0000-4000-8000-00000000a5a0"
RAVI = "00000000-0000-4000-8000-0000000000aa"
TOKENS = {"asha-token": ASHA, "ravi-token": RAVI}
ASHA_H = {"Authorization": "Bearer asha-token"}
RAVI_H = {"Authorization": "Bearer ravi-token"}
KEY_SECRET, WEBHOOK_SECRET = "test-key-secret", "test-webhook-secret"
PLANS = {"monthly": "plan_monthly", "quarterly": "plan_quarterly"}


class FakeRazorpay:
    """Keeps subscriptions like Razorpay would and records every call."""

    def __init__(self):
        self.subs: dict[str, dict] = {}
        self.invoices: dict[str, dict] = {}
        self.calls: list[tuple[str, str, dict | None]] = []
        self.down = False

    async def __call__(self, method, url, headers, body):
        assert headers["Authorization"].startswith("Basic ")
        path = url.removeprefix(billing.API)
        data = json.loads(body) if body else None
        self.calls.append((method, path, data))
        if self.down:
            return 503, {"error": {"description": "Razorpay is down"}}
        if method == "POST" and path == "/subscriptions":
            sid = f"sub_{len(self.subs) + 1}"
            self.subs[sid] = {"id": sid, "plan_id": data["plan_id"], "status": "created", "notes": data["notes"],
                              "current_start": None, "current_end": None}
            return 200, self.subs[sid]
        if method == "GET" and path.startswith("/subscriptions/"):
            sub = self.subs.get(path.split("/")[2])
            return (200, sub) if sub else (400, {"error": {"description": "no such subscription"}})
        if method == "POST" and path.endswith("/cancel"):
            sub = self.subs[path.split("/")[2]]
            if not data["cancel_at_cycle_end"]:
                sub["status"] = "cancelled"
            return 200, sub
        if method == "GET" and path.startswith("/invoices/"):
            return 200, self.invoices[path.split("/")[2]]
        return 404, {"error": {"description": "unknown"}}

    def pay(self, sid, days=30):
        now = int(time.time())
        self.subs[sid].update(status="active", current_start=now, current_end=now + days * 86400)


@pytest.fixture
def rzp():
    return FakeRazorpay()


@pytest.fixture
def client(rzp):
    with psycopg.connect(PG, autocommit=True) as conn:
        conn.execute(supabase_stub.DROP)
        supabase_stub.install(conn)
        for f in sorted(Path("db/postgres").glob("*.sql")):
            conn.execute(f.read_text())
        conn.execute("INSERT INTO auth.users (id) VALUES (%s), (%s)", (ASHA, RAVI))
        conn.execute("INSERT INTO students (id, name, resume_text) VALUES (%s, 'Asha', %s)", (ASHA, "Python " * 20))

    async def verify(token):
        return TOKENS.get(token)

    app = create_app()
    app.state.dsn = PG
    app.state.auth = verify
    app.state.premium = True
    app.state.billing = billing.Config("rzp_test_key", KEY_SECRET, WEBHOOK_SECRET, PLANS, rzp)
    return TestClient(app)


def checkout_signature(payment_id, sub_id):
    return billing._hmac(KEY_SECRET, f"{payment_id}|{sub_id}".encode())


def webhook(client, event, sub=None, event_id="evt_1", secret=WEBHOOK_SECRET, payment=None):
    payload = {}
    if sub is not None:
        payload["subscription"] = {"entity": sub}
    if payment is not None:
        payload["payment"] = {"entity": payment}
    raw = json.dumps({"entity": "event", "event": event, "payload": payload}).encode()
    sig = billing._hmac(secret, raw)
    return client.post("/api/billing/webhook", content=raw,
                       headers={"X-Razorpay-Signature": sig, "X-Razorpay-Event-Id": event_id, "Content-Type": "application/json"})


def subscribe_and_pay(client, rzp, headers=ASHA_H, plan="monthly"):
    sid = client.post("/api/billing/subscribe", json={"plan": plan}, headers=headers).json()["subscription_id"]
    rzp.pay(sid)
    res = client.post("/api/billing/verify", headers=headers, json={
        "razorpay_payment_id": "pay_1", "razorpay_subscription_id": sid,
        "razorpay_signature": checkout_signature("pay_1", sid)})
    return sid, res


def stored_status():
    with psycopg.connect(PG) as conn:
        return conn.execute("SELECT status FROM subscriptions").fetchone()[0]


def me(client, headers=ASHA_H):
    return client.get("/api/billing/me", headers=headers).json()


# --- The happy path -----------------------------------------------------------------------

def test_subscribe_creates_a_razorpay_subscription_with_our_user_id(client, rzp):
    body = client.post("/api/billing/subscribe", json={"plan": "quarterly"}, headers=ASHA_H).json()
    assert body == {"subscription_id": "sub_1", "key_id": "rzp_test_key"}
    method, path, sent = rzp.calls[0]
    assert (method, path) == ("POST", "/subscriptions")
    assert sent["plan_id"] == "plan_quarterly" and sent["notes"] == {"user_id": ASHA} and sent["total_count"] == 40
    assert me(client)["premium"] is False  # "created" is not Premium (edge case 4)


def test_verify_switches_premium_on_at_once(client, rzp):
    _, res = subscribe_and_pay(client, rzp)
    assert res.status_code == 200 and res.json()["premium"] is True
    assert res.json()["subscription"]["status"] == "active"


def test_subscribe_needs_sign_in(client):
    assert client.post("/api/billing/subscribe", json={"plan": "monthly"}).status_code == 401


# --- Paying: edge cases 1-7 ---------------------------------------------------------------

def test_double_click_reuses_the_unfinished_subscription(client, rzp):
    # Edge case 3: no second subscription, so nobody is charged twice.
    a = client.post("/api/billing/subscribe", json={"plan": "monthly"}, headers=ASHA_H).json()
    b = client.post("/api/billing/subscribe", json={"plan": "monthly"}, headers=ASHA_H).json()
    assert a["subscription_id"] == b["subscription_id"]
    assert sum(1 for m, p, _ in rzp.calls if (m, p) == ("POST", "/subscriptions")) == 1


def test_already_premium_cannot_subscribe_again(client, rzp):
    subscribe_and_pay(client, rzp)
    assert client.post("/api/billing/subscribe", json={"plan": "monthly"}, headers=ASHA_H).status_code == 409  # edge case 5


def test_webhook_alone_switches_premium_on(client, rzp):
    # Edge case 1: paid, then closed the tab before verify.
    sid = client.post("/api/billing/subscribe", json={"plan": "monthly"}, headers=ASHA_H).json()["subscription_id"]
    rzp.pay(sid)
    assert webhook(client, "subscription.activated", rzp.subs[sid]).status_code == 200
    assert me(client)["premium"] is True


def test_razorpay_down_on_subscribe_is_a_503_not_a_charge(client, rzp):
    rzp.down = True
    assert client.post("/api/billing/subscribe", json={"plan": "monthly"}, headers=ASHA_H).status_code == 503
    with psycopg.connect(PG) as conn:
        assert conn.execute("SELECT count(*) FROM subscriptions").fetchone() == (0,)


# --- Trust: edge cases 13-15 --------------------------------------------------------------

def test_verify_refuses_a_bad_signature(client, rzp):
    sid = client.post("/api/billing/subscribe", json={"plan": "monthly"}, headers=ASHA_H).json()["subscription_id"]
    rzp.pay(sid)
    res = client.post("/api/billing/verify", headers=ASHA_H, json={
        "razorpay_payment_id": "pay_1", "razorpay_subscription_id": sid, "razorpay_signature": "0" * 64})
    # Nothing written from a forged signature (asked directly: /me would re-read Razorpay itself).
    assert res.status_code == 400 and stored_status() == "created"


def test_verify_refuses_someone_elses_subscription(client, rzp):
    # Edge case 15: Ravi replays Asha's (validly signed) checkout result.
    sid, _ = subscribe_and_pay(client, rzp)
    res = client.post("/api/billing/verify", headers=RAVI_H, json={
        "razorpay_payment_id": "pay_1", "razorpay_subscription_id": sid,
        "razorpay_signature": checkout_signature("pay_1", sid)})
    assert res.status_code == 403 and me(client, RAVI_H)["premium"] is False


def test_webhook_with_a_bad_signature_changes_nothing(client, rzp):
    sid = client.post("/api/billing/subscribe", json={"plan": "monthly"}, headers=ASHA_H).json()["subscription_id"]
    rzp.pay(sid)
    assert webhook(client, "subscription.activated", rzp.subs[sid], secret="wrong").status_code == 400
    assert stored_status() == "created"


def test_a_replayed_webhook_changes_nothing(client, rzp):
    sid, _ = subscribe_and_pay(client, rzp)
    rzp.subs[sid]["status"] = "halted"
    assert webhook(client, "subscription.halted", rzp.subs[sid], event_id="evt_9").json() == {"ok": True}
    rzp.subs[sid]["status"] = "active"
    # The same event delivered again is ignored, even though Razorpay's copy changed meanwhile.
    assert webhook(client, "subscription.halted", rzp.subs[sid], event_id="evt_9").json()["duplicate"] is True
    assert me(client)["subscription"]["status"] == "halted"


def test_webhook_for_a_subscription_that_isnt_ours_is_ignored(client, rzp):
    foreign = {"id": "sub_x", "plan_id": "plan_monthly", "status": "active", "notes": {}}
    rzp.subs["sub_x"] = foreign
    assert webhook(client, "subscription.activated", foreign).status_code == 200
    with psycopg.connect(PG) as conn:
        assert conn.execute("SELECT count(*) FROM subscriptions").fetchone() == (0,)


# --- Renewing and ending: edge cases 8, 17, 20 --------------------------------------------

def test_halted_after_failed_retries_locks_premium(client, rzp):
    sid, _ = subscribe_and_pay(client, rzp)
    rzp.subs[sid]["status"] = "halted"
    webhook(client, "subscription.halted", rzp.subs[sid])
    assert me(client)["premium"] is False


def test_cancel_keeps_premium_to_the_end_of_the_period(client, rzp):
    sid, _ = subscribe_and_pay(client, rzp)
    body = client.post("/api/billing/cancel", json={}, headers=ASHA_H).json()
    assert ("POST", f"/subscriptions/{sid}/cancel", {"cancel_at_cycle_end": 1}) in rzp.calls
    assert body["premium"] is True and body["subscription"]["cancel_at_end"] is True


def test_cancel_now_ends_premium_and_lets_the_account_be_deleted(client, rzp):
    # Edge case 17: "Delete everything" stops the subscription first.
    sid, _ = subscribe_and_pay(client, rzp)
    body = client.post("/api/billing/cancel", json={"now": True}, headers=ASHA_H).json()
    assert ("POST", f"/subscriptions/{sid}/cancel", {"cancel_at_cycle_end": 0}) in rzp.calls
    assert body["premium"] is False


def test_a_refund_or_dispute_ends_premium_at_once(client, rzp):
    # Edge case 20.
    sid, _ = subscribe_and_pay(client, rzp)
    rzp.invoices["inv_1"] = {"id": "inv_1", "subscription_id": sid}
    assert webhook(client, "refund.created", payment={"id": "pay_1", "invoice_id": "inv_1"}).status_code == 200
    assert me(client)["premium"] is False
    assert ("POST", f"/subscriptions/{sid}/cancel", {"cancel_at_cycle_end": 0}) in rzp.calls


# --- The gate ------------------------------------------------------------------------------

def gemini_on(client):
    calls = []

    async def gemini(url, headers, body):
        calls.append(url)
        return 200, {"candidates": [{"content": {"parts": [{"text": json.dumps({"reply": "hi"})}]}}]}

    client.app.state.fit = ("gemini-key", gemini)
    return calls


def test_free_account_gets_402_on_the_agent_and_gemini_is_never_called(client):
    calls = gemini_on(client)
    res = client.post("/api/agent/chat", headers=ASHA_H, json={"messages": [{"role": "user", "text": "hello"}]})
    assert res.status_code == 402 and calls == []
    res = client.post("/api/agent/resume/improve", headers=ASHA_H, json={"text": "Built a thing in Python."})
    assert res.status_code == 402 and calls == []


def test_free_account_has_three_fit_checks_premium_has_more(client, rzp):
    gemini_on(client)
    quota = client.get("/api/fit/quota", headers=ASHA_H).json()
    assert quota["limit"] == 3 and quota["premium"] == {"enabled": True, "active": False}
    subscribe_and_pay(client, rzp)
    quota = client.get("/api/fit/quota", headers=ASHA_H).json()
    assert quota["limit"] == 5 and quota["premium"] == {"enabled": True, "active": True}


def test_a_grant_counts_as_premium(client):
    with psycopg.connect(PG, autocommit=True) as conn:
        conn.execute("INSERT INTO premium_grants (user_id, until, reason) VALUES (%s, now() + interval '7 days', 'beta')", (ASHA,))
    body = me(client)
    assert body["premium"] is True and body["granted_until"] is not None


def test_with_premium_off_nothing_is_locked(client):
    # Edge case 25: the code ships before Razorpay approves the account.
    client.app.state.premium = False
    gemini_on(client)
    assert client.get("/api/fit/quota", headers=ASHA_H).json()["limit"] == 5
    res = client.post("/api/agent/chat", headers=ASHA_H, json={"messages": [{"role": "user", "text": "hello"}]})
    assert res.status_code != 402
    assert me(client)["enabled"] is False


# --- Lost messages: edge cases 4 and 7 ----------------------------------------------------

def test_paid_but_webhook_and_verify_both_lost_is_fixed_on_the_next_visit(client, rzp):
    # Edge case 7: Razorpay took the money, but neither the webhook nor verify reached us.
    sid = client.post("/api/billing/subscribe", json={"plan": "monthly"}, headers=ASHA_H).json()["subscription_id"]
    rzp.pay(sid)
    assert me(client)["premium"] is True  # /me re-reads the unfinished subscription from Razorpay


def test_a_stale_live_subscription_is_re_read(client, rzp):
    sid, _ = subscribe_and_pay(client, rzp)
    rzp.subs[sid]["status"] = "halted"  # the halted webhook was lost
    with psycopg.connect(PG, autocommit=True) as conn:
        conn.execute("UPDATE subscriptions SET updated_at = now() - interval '2 days'")
    assert me(client)["premium"] is False


def test_abandoned_checkouts_are_deleted_after_a_day(client, rzp):
    # Edge case 4.
    client.post("/api/billing/subscribe", json={"plan": "monthly"}, headers=ASHA_H)
    with psycopg.connect(PG, autocommit=True) as conn:
        conn.execute("UPDATE subscriptions SET created_at = now() - interval '2 days'")
    me(client)
    with psycopg.connect(PG) as conn:
        assert conn.execute("SELECT count(*) FROM subscriptions").fetchone() == (0,)


def test_razorpay_down_while_re_reading_still_answers(client, rzp):
    client.post("/api/billing/subscribe", json={"plan": "monthly"}, headers=ASHA_H)
    rzp.down = True
    assert client.get("/api/billing/me", headers=ASHA_H).status_code == 200
