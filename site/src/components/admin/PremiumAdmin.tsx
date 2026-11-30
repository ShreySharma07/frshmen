"use client";
// /admin → Premium (sketch E): paying people, this month's charges, and Premium given by hand
// (beta testers, a subscription moved between accounts). api/src/admin.py.
import { Loader2 } from "lucide-react";
import { useCallback, useEffect, useState } from "react";
import { endGrant, grantPremium, premiumOverview, type PremiumOverview } from "@/lib/admin";
import { shortDate } from "@/lib/format";

const input = "h-10 rounded-md border border-line bg-canvas px-3 text-body outline-none focus:border-accent focus:ring-2 focus:ring-accent/30";

export function PremiumAdmin({ Card }: { Card: React.ComponentType<{ title: string; className?: string; children: React.ReactNode }> }) {
  const [o, setO] = useState<PremiumOverview | null>(null);
  const [email, setEmail] = useState("");
  const [days, setDays] = useState(30);
  const [reason, setReason] = useState("beta tester");
  const [busy, setBusy] = useState(false);
  const [note, setNote] = useState<string | null>(null);

  const reload = useCallback(() => { premiumOverview().then(setO).catch((e: Error) => setNote(e.message)); }, []);
  useEffect(reload, [reload]);

  async function grant(e: React.FormEvent) {
    e.preventDefault();
    setBusy(true);
    setNote(null);
    try {
      const g = await grantPremium(email.trim(), days, reason.trim());
      setNote(`Premium given to ${email.trim()} until ${shortDate(g.until)}.`);
      setEmail("");
      reload();
    } catch (err) { setNote((err as Error).message); }
    setBusy(false);
  }

  async function end(id: number) {
    if (!confirm("End this grant now?")) return;
    try { await endGrant(id); reload(); } catch (err) { setNote((err as Error).message); }
  }

  return (
    <Card title="Premium" className="mt-4">
      {o ? (
        <p className="text-body">
          <span className="font-mono">{o.active}</span> paying
          <span className="text-muted"> ({o.by_plan.monthly ?? 0} monthly, {o.by_plan.quarterly ?? 0} every 3 months)</span>
          {" · "}<span className="font-mono">₹{o.this_month.rupees.toLocaleString("en-IN")}</span>
          <span className="text-muted"> this month from {o.this_month.charges} charges</span>
        </p>
      ) : <p className="text-body text-muted">Loading…</p>}

      <form onSubmit={grant} className="mt-4 flex flex-wrap items-end gap-2">
        <label className="flex flex-col gap-1 text-meta text-muted">Their sign-in email
          <input type="email" required value={email} onChange={(e) => setEmail(e.target.value)} className={`${input} w-64`} />
        </label>
        <label className="flex flex-col gap-1 text-meta text-muted">Days
          <input type="number" min={1} max={366} required value={days} onChange={(e) => setDays(Number(e.target.value))} className={`${input} w-24`} />
        </label>
        <label className="flex flex-col gap-1 text-meta text-muted">Why
          <input required maxLength={200} value={reason} onChange={(e) => setReason(e.target.value)} className={`${input} w-48`} />
        </label>
        <button type="submit" disabled={busy}
          className="press inline-flex h-10 items-center gap-2 rounded-md bg-accent px-4 text-meta font-medium text-on-accent duration-quick hover:bg-accent-hover disabled:opacity-60">
          {busy && <Loader2 aria-hidden className="size-4 animate-spin" />}Give Premium
        </button>
      </form>
      {note && <p role="status" className="mt-2 text-meta text-muted">{note}</p>}

      {o && o.grants.length > 0 && (
        <ul className="mt-4 divide-y divide-line text-body">
          {o.grants.map((g) => (
            <li key={g.id} className="flex flex-wrap items-center gap-x-3 py-2">
              <span>{g.email}</span>
              <span className="text-meta text-muted">until {shortDate(g.until)} · {g.reason}</span>
              <button type="button" onClick={() => end(g.id)} className="ml-auto text-meta text-muted underline underline-offset-2 hover:text-ink">End now</button>
            </li>
          ))}
        </ul>
      )}
    </Card>
  );
}
