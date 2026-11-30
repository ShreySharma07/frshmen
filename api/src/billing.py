"""/api/billing: Premium through Razorpay Subscriptions (docs/strategy/premium/plan.md).

Analogy: a gym membership. Razorpay is the bank that takes the fee each month and tells the gym
when it went through, failed or stopped; the subscriptions table is the members' list, and the
front desk (require_premium) checks it on every visit. Nobody's word is taken for it: the
browser's claims are checked against Razorpay's signature and Razorpay's own copy.

Nothing is gated until the Worker var PREMIUM is "on", so this ships before Razorpay approves the
account. Secrets (Worker secrets): RAZORPAY_KEY_ID, RAZORPAY_KEY_SECRET, RAZORPAY_WEBHOOK_SECRET.
Vars: RAZORPAY_PLAN_MONTHLY, RAZORPAY_PLAN_QUARTERLY (the plan ids from the Razorpay dashboard).
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable, Literal

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, Field

from auth import current_user
from storage import Database

API = "https://api.razorpay.com/v1"
# Razorpay needs a number of billing cycles; these run ten years, i.e. "until cancelled".
TOTAL_COUNT = {"monthly": 120, "quarterly": 40}
# States in which a subscription can still charge: an account in one can't be deleted (0023).
LIVE = ("authenticated", "active", "pending")
# Checkout left unfinished: reused for an hour, so a double click or a second tab doesn't
# start a second subscription (edge case 3).
REUSE_CREATED_SECONDS = 3600

# (method, url, headers, body or None) -> (status, parsed JSON or None). Tests pass a fake.
Call = Callable[[str, str, dict[str, str], str | None], Awaitable[tuple[int, Any]]]


class BillingUnavailable(RuntimeError):
    """Razorpay didn't give a usable answer."""


@dataclass(frozen=True)
class Config:
    key_id: str
    key_secret: str
    webhook_secret: str
    plans: dict[str, str]  # "monthly" | "quarterly" -> Razorpay plan id
    call: Call

    def plan_name(self, plan_id: str | None) -> str | None:
        return next((name for name, pid in self.plans.items() if pid == plan_id), None)


def premium_on(request: Request) -> bool:
    """The PREMIUM switch. Off: everything stays as before, nobody is locked out."""
    override = getattr(request.app.state, "premium", None)
    if override is not None:
        return bool(override)
    env = request.scope.get("env")
    return env is not None and str(getattr(env, "PREMIUM", "") or "") == "on"


def config(request: Request) -> Config | None:
    """Razorpay settings, or None when they aren't all set. Tests set app.state.billing."""
    override = getattr(request.app.state, "billing", None)
    if override is not None:
        return override
    env = request.scope.get("env")
    if env is None:
        return None
    values = {k: str(getattr(env, k, "") or "") for k in ("RAZORPAY_KEY_ID", "RAZORPAY_KEY_SECRET",
                                                           "RAZORPAY_WEBHOOK_SECRET", "RAZORPAY_PLAN_MONTHLY",
                                                           "RAZORPAY_PLAN_QUARTERLY")}
    if not all(values.values()):
        return None
    return Config(values["RAZORPAY_KEY_ID"], values["RAZORPAY_KEY_SECRET"], values["RAZORPAY_WEBHOOK_SECRET"],
                  {"monthly": values["RAZORPAY_PLAN_MONTHLY"], "quarterly": values["RAZORPAY_PLAN_QUARTERLY"]},
                  worker_call)


# --- Signatures -----------------------------------------------------------------------------

def _hmac(secret: str, message: bytes) -> str:
    return hmac.new(secret.encode(), message, hashlib.sha256).hexdigest()


def checkout_signature_ok(payment_id: str, subscription_id: str, signature: str, key_secret: str) -> bool:
    """Checkout's proof that this payment belongs to this subscription: HMAC-SHA256 of
    "payment_id|subscription_id" with the key secret (Razorpay's verify_subscription_payment_signature)."""
    expected = _hmac(key_secret, f"{payment_id}|{subscription_id}".encode())
    return hmac.compare_digest(expected, signature or "")


def webhook_signature_ok(raw_body: bytes, signature: str, webhook_secret: str) -> bool:
    """X-Razorpay-Signature: HMAC-SHA256 of the raw body with the webhook secret (edge case 13)."""
    return hmac.compare_digest(_hmac(webhook_secret, raw_body), signature or "")


# --- Razorpay -------------------------------------------------------------------------------

async def razorpay(cfg: Config, method: str, path: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
    token = base64.b64encode(f"{cfg.key_id}:{cfg.key_secret}".encode()).decode()
    headers = {"Authorization": f"Basic {token}", "Content-Type": "application/json"}
    status, data = await cfg.call(method, f"{API}{path}", headers, json.dumps(body) if body is not None else None)
    if status >= 400 or not isinstance(data, dict):
        message = ((data or {}).get("error") or {}).get("description") if isinstance(data, dict) else None
        raise BillingUnavailable(message or f"Razorpay answered {status}")
    return data


async def worker_call(method: str, url: str, headers: dict[str, str], body: str | None) -> tuple[int, Any]:
    """The Worker's outbound request. pyodide.http exists only inside the Workers runtime."""
    from pyodide.http import pyfetch  # type: ignore[import-not-found]

    resp = await pyfetch(url, method=method, headers=headers, **({"body": body} if body is not None else {}))
    try:
        data = await resp.json()
    except Exception:  # noqa: BLE001 - a non-JSON answer is handled as no answer
        data = None
    return resp.status, data


def _ts(epoch: Any) -> datetime | None:
    return datetime.fromtimestamp(int(epoch), tz=timezone.utc) if isinstance(epoch, (int, float)) and epoch else None


async def save(db: Database, cfg: Config, sub: dict[str, Any], cancel_at_end: bool | None = None) -> str | None:
    """Write Razorpay's copy of a subscription over ours. Only subscriptions we created (our row, or
    our user id in its notes) are kept; returns the owner's user id, or None if it isn't ours."""
    rows = await db.all("SELECT user_id::text AS user_id FROM subscriptions WHERE razorpay_subscription_id = $1",
                        [sub.get("id")])
    owner = rows[0]["user_id"] if rows else str((sub.get("notes") or {}).get("user_id") or "") or None
    plan = cfg.plan_name(sub.get("plan_id"))
    if not owner or not plan or not sub.get("status"):
        return None
    await db.all(
        "INSERT INTO subscriptions (user_id, razorpay_subscription_id, plan, status, current_start, current_end, cancel_at_end) "
        "VALUES ($1::uuid, $2, $3, $4, $5, $6, COALESCE($7, false)) "
        "ON CONFLICT (razorpay_subscription_id) DO UPDATE SET status = EXCLUDED.status, "
        "current_start = COALESCE(EXCLUDED.current_start, subscriptions.current_start), "
        "current_end = COALESCE(EXCLUDED.current_end, subscriptions.current_end), "
        "cancel_at_end = COALESCE($7, subscriptions.cancel_at_end), updated_at = now()",
        [owner, sub["id"], plan, sub["status"], _ts(sub.get("current_start")), _ts(sub.get("current_end")), cancel_at_end])
    return owner


# --- Lost messages -------------------------------------------------------------------------

async def refresh(db: Database, cfg: Config | None, uid: str) -> None:
    """When the person opens Premium or Billing: re-read from Razorpay their unfinished checkouts and
    any live subscription we haven't heard about for a day, so a payment whose webhook and verify
    were both lost still switches Premium on (edge case 7). Checkouts left unfinished for a day are
    deleted (edge case 4). Razorpay being down only means the stored copy is shown."""
    await db.all("DELETE FROM subscriptions WHERE user_id = $1::uuid AND status = 'created' "
                 "AND created_at < now() - interval '1 day'", [uid])
    if cfg is None:
        return
    stale = await db.all("SELECT razorpay_subscription_id FROM subscriptions WHERE user_id = $1::uuid AND "
                         "(status = 'created' OR (status = ANY($2::text[]) AND updated_at < now() - interval '1 day'))",
                         [uid, list(LIVE)])
    for row in stale:
        try:
            await save(db, cfg, await razorpay(cfg, "GET", f"/subscriptions/{row['razorpay_subscription_id']}"))
        except BillingUnavailable:
            return


# --- Who is premium -------------------------------------------------------------------------

async def is_premium(db: Database, uid: str) -> bool:
    return bool((await db.all("SELECT is_premium($1::uuid) AS p", [uid]))[0]["p"])


async def summary(db: Database, request: Request, uid: str) -> dict[str, Any]:
    """What the Billing page and the locks need: on or off, premium or not, and the latest subscription."""
    rows = await db.all("SELECT plan, status, current_end, cancel_at_end FROM subscriptions WHERE user_id = $1::uuid "
                        "AND status <> 'created' ORDER BY created_at DESC LIMIT 1", [uid])
    grant = await db.all("SELECT max(until) AS until FROM premium_grants WHERE user_id = $1::uuid AND until > now()", [uid])
    cfg = config(request)
    return {
        "enabled": premium_on(request),
        "checkout": cfg is not None,
        "premium": await is_premium(db, uid),
        "subscription": rows[0] if rows else None,
        "granted_until": grant[0]["until"] if grant and grant[0]["until"] else None,
        "plans": {"monthly": {"price": 99, "months": 1}, "quarterly": {"price": 249, "months": 3}},
    }


# --- Routes ---------------------------------------------------------------------------------

class Subscribe(BaseModel):
    plan: Literal["monthly", "quarterly"]


class Verify(BaseModel):
    razorpay_payment_id: str = Field(min_length=1, max_length=64)
    razorpay_subscription_id: str = Field(min_length=1, max_length=64)
    razorpay_signature: str = Field(min_length=1, max_length=256)


class Cancel(BaseModel):
    # False (the default): keep Premium to the end of the period paid for. True: stop now, used by
    # "Delete everything" before the account goes (edge case 17).
    now: bool = False


def router(get_db: Callable[..., Any]) -> APIRouter:
    r = APIRouter(prefix="/api/billing")

    def need_config(request: Request) -> Config:
        cfg = config(request)
        if cfg is None:
            raise HTTPException(status_code=404, detail="payments are not set up yet")
        return cfg

    @r.get("/me")
    async def me(request: Request, response: Response, uid: str = Depends(current_user),
                 db: Database = Depends(get_db)) -> dict[str, Any]:
        response.headers["Cache-Control"] = "no-store"
        await refresh(db, config(request), uid)
        return await summary(db, request, uid)

    @r.post("/subscribe")
    async def subscribe(body: Subscribe, request: Request, uid: str = Depends(current_user),
                        db: Database = Depends(get_db)) -> dict[str, Any]:
        cfg = need_config(request)
        if await is_premium(db, uid):
            raise HTTPException(status_code=409, detail="you're already on Premium")  # edge case 5
        # One person's subscribe calls run one after the other, so two tabs can't both create.
        async with db.transaction():
            await db.all("SELECT pg_advisory_xact_lock(hashtext('subscribe:' || $1))", [uid])
            open_rows = await db.all(
                "SELECT razorpay_subscription_id FROM subscriptions WHERE user_id = $1::uuid AND plan = $2 "
                "AND status = 'created' AND created_at > now() - make_interval(secs => $3) "
                "ORDER BY created_at DESC LIMIT 1", [uid, body.plan, REUSE_CREATED_SECONDS])
            if open_rows:
                sub_id = open_rows[0]["razorpay_subscription_id"]
            else:
                try:
                    sub = await razorpay(cfg, "POST", "/subscriptions", {
                        "plan_id": cfg.plans[body.plan], "total_count": TOTAL_COUNT[body.plan],
                        "customer_notify": 1, "notes": {"user_id": uid}})
                except BillingUnavailable as e:
                    raise HTTPException(status_code=503, detail=str(e)) from None
                sub_id = sub["id"]
                await db.all("INSERT INTO subscriptions (user_id, razorpay_subscription_id, plan, status) "
                             "VALUES ($1::uuid, $2, $3, 'created')", [uid, sub_id, body.plan])
        return {"subscription_id": sub_id, "key_id": cfg.key_id}

    @r.post("/verify")
    async def verify(body: Verify, request: Request, uid: str = Depends(current_user),
                     db: Database = Depends(get_db)) -> dict[str, Any]:
        """Checkout finished: switch Premium on now, without waiting for the webhook."""
        cfg = need_config(request)
        if not checkout_signature_ok(body.razorpay_payment_id, body.razorpay_subscription_id,
                                     body.razorpay_signature, cfg.key_secret):
            raise HTTPException(status_code=400, detail="the payment couldn't be confirmed")
        # Only your own subscription (edge case 15): ours on record, and ours in Razorpay's notes.
        mine = await db.all("SELECT 1 FROM subscriptions WHERE razorpay_subscription_id = $1 AND user_id = $2::uuid",
                            [body.razorpay_subscription_id, uid])
        try:
            sub = await razorpay(cfg, "GET", f"/subscriptions/{body.razorpay_subscription_id}")
        except BillingUnavailable as e:
            raise HTTPException(status_code=503, detail=str(e)) from None
        if not mine or str((sub.get("notes") or {}).get("user_id") or "") != uid:
            raise HTTPException(status_code=403, detail="this subscription isn't yours")
        await save(db, cfg, sub)
        return await summary(db, request, uid)

    @r.post("/cancel")
    async def cancel(body: Cancel, request: Request, uid: str = Depends(current_user),
                     db: Database = Depends(get_db)) -> dict[str, Any]:
        cfg = need_config(request)
        rows = await db.all("SELECT razorpay_subscription_id FROM subscriptions WHERE user_id = $1::uuid "
                            "AND status = ANY($2::text[]) ORDER BY created_at DESC", [uid, list(LIVE)])
        for row in rows:
            try:
                sub = await razorpay(cfg, "POST", f"/subscriptions/{row['razorpay_subscription_id']}/cancel",
                                     {"cancel_at_cycle_end": 0 if body.now else 1})
            except BillingUnavailable as e:
                raise HTTPException(status_code=503, detail=str(e)) from None
            await save(db, cfg, sub, cancel_at_end=not body.now)
            if body.now:
                # Stopped now: no Premium left on it, whatever the period said.
                await db.all("UPDATE subscriptions SET status = 'cancelled', current_end = now(), updated_at = now() "
                             "WHERE razorpay_subscription_id = $1", [row["razorpay_subscription_id"]])
        return await summary(db, request, uid)

    @r.post("/webhook")
    async def webhook(request: Request, db: Database = Depends(get_db)) -> dict[str, Any]:
        """Razorpay's calls. No sign-in: the signature is the only proof (edge case 13)."""
        cfg = need_config(request)
        raw = await request.body()
        if not webhook_signature_ok(raw, request.headers.get("x-razorpay-signature", ""), cfg.webhook_secret):
            raise HTTPException(status_code=400, detail="bad signature")
        event = json.loads(raw)
        event_id = request.headers.get("x-razorpay-event-id") or hashlib.sha256(raw).hexdigest()
        kind = str(event.get("event") or "")
        stored = await db.all("INSERT INTO billing_events (event_id, type, payload) VALUES ($1, $2, $3::jsonb) "
                              "ON CONFLICT (event_id) DO NOTHING RETURNING event_id", [event_id, kind, raw.decode()])
        if not stored:
            return {"ok": True, "duplicate": True}  # delivered before: changes nothing
        payload = event.get("payload") or {}
        if kind.startswith("subscription."):
            entity = ((payload.get("subscription") or {}).get("entity")) or {}
            # Re-read Razorpay's current copy: events can arrive out of order (edge case 2).
            try:
                current = await razorpay(cfg, "GET", f"/subscriptions/{entity.get('id')}") if entity.get("id") else entity
            except BillingUnavailable:
                current = entity
            await save(db, cfg, current)
        elif kind.startswith("refund.") or kind.startswith("payment.dispute."):
            await end_for_payment(db, cfg, (payload.get("payment") or {}).get("entity") or {})
        return {"ok": True}

    return r


async def end_for_payment(db: Database, cfg: Config, payment: dict[str, Any]) -> None:
    """A refund or a dispute ends Premium at once (edge case 20): find the payment's subscription
    through its invoice, stop it on Razorpay, and close it here."""
    invoice_id = payment.get("invoice_id")
    if not invoice_id:
        return
    try:
        invoice = await razorpay(cfg, "GET", f"/invoices/{invoice_id}")
    except BillingUnavailable:
        return
    sub_id = invoice.get("subscription_id")
    if not sub_id:
        return
    try:
        await razorpay(cfg, "POST", f"/subscriptions/{sub_id}/cancel", {"cancel_at_cycle_end": 0})
    except BillingUnavailable:
        pass  # already cancelled, or Razorpay is down: ours is closed below either way
    await db.all("UPDATE subscriptions SET status = 'cancelled', current_end = now(), updated_at = now() "
                 "WHERE razorpay_subscription_id = $1", [sub_id])

