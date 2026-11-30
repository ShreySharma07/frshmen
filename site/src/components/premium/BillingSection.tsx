"use client";
// Profile → Billing (sketch D): the plan, the next charge, Cancel. Shown only once Premium is on.
import { useEffect, useState } from "react";
import { IntentLink } from "@/components/IntentLink";
import { billingMe, cancelPremium, endDate, type Billing } from "@/lib/billing";
import { setPremiumLocked } from "@/lib/premiumFlag";

const LIVE = new Set(["authenticated", "active", "pending"]);

export function BillingSection() {
  const [b, setB] = useState<Billing | null>(null);
  const [busy, setBusy] = useState(false);
  const [problem, setProblem] = useState<string | null>(null);

  useEffect(() => {
    billingMe().then((me) => { setB(me); setPremiumLocked(me.enabled && !me.premium); }).catch(() => {});
  }, []);
  if (!b?.enabled) return null;

  const sub = b.subscription;
  const renewing = sub && LIVE.has(sub.status) && !sub.cancel_at_end;
  const until = sub?.current_end ? endDate(sub.current_end) : "";

  async function cancel() {
    if (!confirm(`Cancel Premium? You keep it until ${until}, and you won't be charged again.`)) return;
    setBusy(true);
    setProblem(null);
    try { setB(await cancelPremium()); } catch (e) { setProblem((e as Error).message); }
    setBusy(false);
  }

  return (
    <section aria-labelledby="billing-title" className="mt-12 border-t border-line pt-8">
      <h2 id="billing-title" className="text-base font-medium">Billing</h2>
      {b.premium && sub ? (
        <>
          <p className="mt-1 text-body">
            Premium · {sub.plan === "monthly" ? "Monthly" : "Every 3 months"}
            <span className="text-muted"> · {renewing ? `next charge ${until}` : `ends ${until}`}</span>
          </p>
          {sub.status === "pending" && (
            <p role="status" className="mt-1 text-meta text-muted">Your last renewal didn&apos;t go through; Razorpay is retrying. Premium lasts until {until}.</p>
          )}
          {renewing && (
            <button type="button" onClick={cancel} disabled={busy}
              className="mt-3 h-9 rounded-md border border-line px-3.5 text-meta font-medium hover:border-ink disabled:opacity-60">
              Cancel Premium
            </button>
          )}
          <p className="mt-3 text-meta text-muted">Receipts come from Razorpay to your email after each payment. No refunds: cancelling stops the next charge.</p>
        </>
      ) : b.premium && b.granted_until ? (
        <p className="mt-1 text-body">Premium, given by Aventra, until {endDate(b.granted_until)}.</p>
      ) : (
        <p className="mt-1 text-body text-muted">
          You&apos;re on the free plan.{" "}
          <IntentLink href="/premium" className="font-medium text-accent-text underline underline-offset-2">See Premium</IntentLink>
        </p>
      )}
      {problem && <p role="alert" className="mt-2 text-meta text-muted">Couldn&apos;t cancel: {problem}</p>}
    </section>
  );
}
