"use client";
// /premium (sketch B): the two plans, Razorpay's sheet, then "You're on Premium until …".
// checkout.js loads only when someone taps Subscribe (src/lib/billing.ts), never on the job list.
import { Check, Loader2 } from "lucide-react";
import { useEffect, useState } from "react";
import { AccountShell, NotSetUp } from "@/components/account/AccountShell";
import { IntentLink } from "@/components/IntentLink";
import { billingMe, endDate, subscribe, type Billing, type Plan } from "@/lib/billing";
import { setPremiumLocked } from "@/lib/premiumFlag";
import { authConfigured } from "@/lib/supabase";
import { useProfile } from "@/lib/useProfile";

const GETS = [
  "The agent: ask about jobs and people, email drafts for Gmail, LinkedIn messages",
  "Tailored resumes for any job",
  "5 fit checks a day instead of 3",
];

export function PremiumPage() {
  const load = useProfile();
  if (!authConfigured) return <AccountShell title="Premium"><NotSetUp /></AccountShell>;
  if (load.kind === "error") return <AccountShell title="Premium"><p role="alert" className="text-body text-muted">Couldn&apos;t open this page: {load.message}</p></AccountShell>;
  if (load.kind === "loading") return <AccountShell title="Premium" wide><div aria-busy="true" className="mx-auto h-72 max-w-[720px] animate-pulse rounded-lg bg-surface" /></AccountShell>;
  return <Plans name={load.profile.name} email={load.user.email ?? undefined} />;
}

function Plans({ name, email }: { name: string; email?: string }) {
  const [b, setB] = useState<Billing | null>(null);
  const [paying, setPaying] = useState<Plan | null>(null);
  const [problem, setProblem] = useState<string | null>(null);

  useEffect(() => { billingMe().then(setB).catch((e) => setProblem((e as Error).message)); }, []);
  useEffect(() => { if (b) setPremiumLocked(b.enabled && !b.premium); }, [b]);

  async function buy(plan: Plan) {
    setPaying(plan);
    setProblem(null);
    try {
      const after = await subscribe(plan, { name, email });
      if (after) setB(after);
    } catch (e) {
      setProblem((e as Error).message);
    }
    setPaying(null);
  }

  const until = b?.subscription?.current_end ?? b?.granted_until ?? null;
  return (
    <AccountShell title="Premium" sub="Aventra's AI help, for ₹99 a month" wide>
      <div className="mx-auto max-w-[720px]">
        {b?.premium ? (
          <section aria-labelledby="on-premium" className="rounded-lg border border-line bg-card p-6">
            <h2 id="on-premium" className="font-display text-headline">You&apos;re on Premium{until ? ` until ${endDate(until)}` : ""}</h2>
            <p className="mt-2 text-body text-muted">
              {b.subscription?.cancel_at_end ? "It won't renew." : b.subscription ? "It renews on its own; cancel any time in your profile." : "Given by Aventra."}
            </p>
            <div className="mt-5 flex flex-wrap gap-3">
              <IntentLink href="/agent" className="press inline-flex h-10 items-center rounded-md bg-accent px-4 text-meta font-medium text-on-accent duration-quick hover:bg-accent-hover">Open the agent</IntentLink>
              <IntentLink href="/profile/edit" className="inline-flex h-10 items-center rounded-md border border-line px-4 text-meta font-medium hover:border-ink">Billing</IntentLink>
            </div>
          </section>
        ) : (
          <>
            <ul className="mb-6 space-y-2 text-body">
              {GETS.map((g) => <li key={g} className="flex gap-2"><Check aria-hidden className="mt-0.5 size-4 shrink-0 text-muted" />{g}</li>)}
            </ul>
            <div className="grid gap-4 sm:grid-cols-2">
              <PlanCard plan="monthly" price={b?.plans.monthly.price ?? 99} line="Renews every month" paying={paying} disabled={!b?.checkout} onBuy={buy} />
              <PlanCard plan="quarterly" price={b?.plans.quarterly.price ?? 249} line="₹83 a month, renews every 3 months" paying={paying} disabled={!b?.checkout} onBuy={buy} />
            </div>
            <p className="mt-4 text-meta text-muted">
              Pay with UPI Autopay or a card. Cancel any time in your profile; Premium lasts to the end of the period you paid for. No refunds.
              Your bank tells you a day before each renewal.
            </p>
            {b && !b.checkout && <p role="status" className="mt-3 text-meta text-muted">Payments aren&apos;t switched on yet. Check back soon.</p>}
          </>
        )}
        {problem && <p role="alert" className="mt-4 text-body text-muted">{problem}</p>}
      </div>
    </AccountShell>
  );
}

function PlanCard({ plan, price, line, paying, disabled, onBuy }: {
  plan: Plan; price: number; line: string; paying: Plan | null; disabled: boolean; onBuy: (p: Plan) => void;
}) {
  const busy = paying === plan;
  return (
    <section aria-labelledby={`plan-${plan}`} className="rounded-lg border border-line bg-card p-5">
      <h2 id={`plan-${plan}`} className="font-display text-headline">₹{price}<span className="font-sans text-body text-muted"> / {plan === "monthly" ? "month" : "3 months"}</span></h2>
      <p className="mt-1 text-meta text-muted">{line}</p>
      <button type="button" onClick={() => onBuy(plan)} disabled={disabled || paying !== null} aria-busy={busy}
        className="press mt-4 inline-flex h-10 items-center gap-2 rounded-md bg-accent px-4 text-meta font-medium text-on-accent duration-quick hover:bg-accent-hover disabled:opacity-60">
        {busy && <Loader2 aria-hidden className="size-4 animate-spin" />}
        {busy ? "Opening Razorpay…" : "Subscribe"}
      </button>
    </section>
  );
}
