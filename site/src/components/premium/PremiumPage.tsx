"use client";
// /premium: three tall plan cards side by side (Shrey, 2026-11-30: "like Claude's pricing page"),
// each with its price, one line on who it's for, the button, and what you get. One column on
// phones. checkout.js loads only when someone taps Subscribe (src/lib/billing.ts), never on the job list.
import { Check, Loader2 } from "lucide-react";
import { useEffect, useState } from "react";
import { AccountShell, NotSetUp } from "@/components/account/AccountShell";
import { IntentLink } from "@/components/IntentLink";
import { billingMe, endDate, subscribe, type Billing, type Plan } from "@/lib/billing";
import { setPremiumLocked } from "@/lib/premiumFlag";
import { authConfigured } from "@/lib/supabase";
import { useProfile } from "@/lib/useProfile";

// What each plan holds. The numbers are the API's daily limits (api/src/jobs_api.py).
const FREE = [
  "Every open job, labelled by the years it asks for, with the line that says so",
  "Filters for role, place, remote and visa",
  "Applications tracker and Insights",
  "3 fit checks a day with Gemini",
];
const PREMIUM = [
  "The agent: ask about jobs, companies and people (20 messages a day)",
  "Email drafts you send from Gmail, and LinkedIn messages to your connections",
  "Tailored resumes for any job (2 a day), and the agent improving your resume",
  "5 fit checks a day",
];

export function PremiumPage() {
  const load = useProfile();
  if (!authConfigured) return <AccountShell title="Premium"><NotSetUp /></AccountShell>;
  if (load.kind === "error") return <AccountShell title="Premium"><p role="alert" className="text-body text-muted">Couldn&apos;t open this page: {load.message}</p></AccountShell>;
  if (load.kind === "loading") return <AccountShell title="Premium" wide><div aria-busy="true" className="mx-auto h-[520px] max-w-[1040px] animate-pulse rounded-lg bg-surface" /></AccountShell>;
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

  const current: "free" | Plan | "granted" | null = !b ? null : !b.premium ? "free" : b.subscription?.plan ?? "granted";
  const until = b?.subscription?.current_end ?? b?.granted_until ?? null;
  const monthly = b?.plans.monthly.price ?? 99;
  const quarterly = b?.plans.quarterly.price ?? 249;
  const canPay = Boolean(b?.checkout) && !b?.premium;

  return (
    <AccountShell title="Premium" sub="Plans" wide>
      <div className="mx-auto max-w-[1040px]">
        <h1 className="font-display text-headline lg:text-hero">Pick a plan</h1>
        <p className="mt-2 text-body text-muted">
          {b?.premium
            ? <>You&apos;re on Premium{until ? ` until ${endDate(until)}` : ""}. {b.subscription && !b.subscription.cancel_at_end ? "It renews on its own; cancel any time in " : "Manage it in "}
                <IntentLink href="/profile/edit" className="font-medium text-accent-text underline underline-offset-2">your profile</IntentLink>.</>
            : "Jobs stay free. Premium adds the AI help."}
        </p>

        <div className="mt-8 grid items-stretch gap-4 md:grid-cols-3">
          <PlanCard title="Free" price="₹0" per="for good" line="For finding every job that fits you."
            features={FREE} heading="Included"
            action={<Current label={current === "free" ? "Your plan" : "Included with every plan"} />} />
          <PlanCard title="Monthly" price={`₹${monthly}`} per="a month" line="Premium, month to month."
            features={PREMIUM} heading="Everything in Free, plus"
            action={current === "monthly" ? <Current label="Your plan" /> : b?.premium ? <Current label={SWITCH} /> :
              <Buy plan="monthly" paying={paying} disabled={!canPay} onBuy={buy} />} />
          <PlanCard title="3 months" price={`₹${quarterly}`} per="every 3 months" line={`₹${Math.round(quarterly / 3)} a month, for a whole job hunt.`}
            badge={`Save ${Math.round(100 - (quarterly / (monthly * 3)) * 100)}%`} features={PREMIUM} heading="Everything in Free, plus" featured
            action={current === "quarterly" ? <Current label="Your plan" /> : b?.premium ? <Current label={SWITCH} /> :
              <Buy plan="quarterly" paying={paying} disabled={!canPay} onBuy={buy} />} />
        </div>

        <p className="mt-6 max-w-[72ch] text-meta text-muted">
          Pay with UPI Autopay or a card; your bank tells you a day before each renewal. Both plans renew until you cancel,
          and Premium lasts to the end of the period you paid for. No refunds.
        </p>
        {b && !b.checkout && !b.premium && <p role="status" className="mt-3 text-meta text-muted">Payments aren&apos;t switched on yet. Check back soon.</p>}
        {problem && <p role="alert" className="mt-4 text-body text-muted">{problem}</p>}
      </div>
    </AccountShell>
  );
}

function PlanCard({ title, price, per, line, badge, features, heading, action, featured }: {
  title: string; price: string; per: string; line: string; badge?: string; features: string[]; heading: string;
  action: React.ReactNode; featured?: boolean;
}) {
  const id = `plan-${title.replace(/\W+/g, "-").toLowerCase()}`;
  return (
    <section aria-labelledby={id}
      className={`flex flex-col rounded-lg border bg-card p-6 ${featured ? "border-ink" : "border-line"}`}>
      <div className="flex items-center justify-between gap-2">
        <h2 id={id} className="text-base font-medium">{title}</h2>
        {badge && <span className="rounded-full bg-mark px-2 py-0.5 text-caption font-semibold">{badge}</span>}
      </div>
      <p className="mt-4 font-display text-[2.5rem] leading-none tabular-nums">{price}</p>
      <p className="mt-1 text-meta text-muted">{per}</p>
      <p className="mt-4 min-h-[2.75rem] text-body">{line}</p>
      <div className="mt-5">{action}</div>
      <div className="mt-6 border-t border-line pt-5">
        <p className="text-meta font-medium text-muted">{heading}</p>
        <ul className="mt-3 space-y-2.5 text-body">
          {features.map((f) => (
            <li key={f} className="flex gap-2.5"><Check aria-hidden className="mt-0.5 size-4 shrink-0" strokeWidth={2} />{f}</li>
          ))}
        </ul>
      </div>
    </section>
  );
}

// Switching between plans comes later (docs/decisions.md, 2026-11-16): cancel, then subscribe again.
const SWITCH = "Pick it when your plan ends";

const fullButton = "inline-flex h-11 w-full items-center justify-center gap-2 rounded-md text-meta font-medium";

function Buy({ plan, paying, disabled, onBuy }: { plan: Plan; paying: Plan | null; disabled: boolean; onBuy: (p: Plan) => void }) {
  const busy = paying === plan;
  return (
    <button type="button" onClick={() => onBuy(plan)} disabled={disabled || paying !== null} aria-busy={busy}
      className={`press ${fullButton} bg-accent text-on-accent duration-quick hover:bg-accent-hover disabled:opacity-60`}>
      {busy && <Loader2 aria-hidden className="size-4 animate-spin" />}
      {busy ? "Opening Razorpay…" : "Subscribe"}
    </button>
  );
}

function Current({ label }: { label: string }) {
  return <p className={`${fullButton} border border-line text-muted`}>{label}</p>;
}
