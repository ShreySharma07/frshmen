// The agent, for a free account once Premium is on (sketch A, docs/wireframes/premium/). A real
// example of what the agent does, blurred, so the lock shows what it opens rather than describing it.
import { Lock } from "lucide-react";
import { IntentLink } from "@/components/IntentLink";

const EXAMPLE = [
  { who: "you", text: "Who should I email about this ML Engineer opening?" },
  { who: "agent", text: "Two people fit: their Head of Talent and a founding engineer who posted about the team. Here's a short draft to the engineer, naming your speculative-decoding project." },
];

export function PremiumLock({ price }: { price: number }) {
  return (
    <section aria-labelledby="premium-lock" className="mx-auto max-w-[640px] rounded-lg border border-line bg-card p-6">
      <p className="inline-flex items-center gap-2 text-meta font-medium text-muted"><Lock aria-hidden className="size-4" />Premium</p>
      <h2 id="premium-lock" className="mt-2 font-display text-headline">The agent is part of Premium</h2>
      <p className="mt-2 text-body text-muted">
        Ask about jobs and people, get email drafts you send from Gmail or LinkedIn, tailored resumes, and more fit checks a day.
      </p>
      {/* Decoration only: blurred so it reads as "a conversation", and hidden from screen readers. */}
      <div aria-hidden className="pointer-events-none mt-5 select-none space-y-2.5 rounded-md border border-line bg-canvas p-4 blur-[3px]">
        {EXAMPLE.map((m) => (
          <p key={m.who} className={`max-w-[85%] rounded-md px-3 py-2 text-body ${m.who === "you" ? "ml-auto bg-selected" : "bg-surface"}`}>{m.text}</p>
        ))}
      </div>
      <div className="mt-5 flex flex-wrap items-center gap-3">
        <IntentLink href="/premium" className="press inline-flex h-10 items-center rounded-md bg-accent px-4 text-meta font-medium text-on-accent duration-quick hover:bg-accent-hover">
          Get Premium
        </IntentLink>
        <span className="text-meta text-muted">₹{price} a month · cancel any time</span>
      </div>
    </section>
  );
}
