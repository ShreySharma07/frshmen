"use client";
// Under a job's Apply button: Save it to the tracker, ask Gemini how well it fits the saved
// resume (5 a day, docs/decisions.md 2026-11-04), and, for a post that takes applications by
// email, have the agent draft that email (2026-12-08). All need sign-in; none loads supabase-js
// unless a token has to be refreshed.
import { Bookmark, BookmarkCheck, Copy, ExternalLink, Loader2, Lock } from "lucide-react";
import dynamic from "next/dynamic";
import { IntentLink } from "./IntentLink";
import { useEffect, useState, useSyncExternalStore } from "react";
import { createPortal } from "react-dom";
import { setPremiumLocked } from "@/lib/premiumFlag";
import { readSession, subscribeSession } from "@/lib/session";
import { gmailUrl } from "@/lib/agent";
import { checkFit, draftApplication, fitQuota, mailtoUrl, saveJob, stageOf, STAGES, type ApplyDraft, type Quota, type Stage, type Verdict } from "@/lib/tracker";

// The tailored resume (and pdf-lib with it) loads only when someone opens it.
const TailorDialog = dynamic(() => import("./TailorDialog").then((m) => m.TailorDialog), { ssr: false });

const NOTICE_KEY = "aventra:gemini-notice"; // set once the person has read the privacy note
const btn = "press inline-flex h-10 items-center gap-1.5 rounded-md border border-line px-3.5 text-meta font-medium transition-colors duration-quick hover:bg-surface disabled:opacity-60";

/** `panels` is where the fit check's note and verdict go: below the sticky action bar, so a tall
 *  verdict scrolls with the posting instead of covering it. */
export function JobActions({ jobId, title, company, fitCheck, applyEmail, panels }: {
  jobId: string; title: string; company: string; fitCheck: boolean; applyEmail?: string | null; panels?: HTMLElement | null;
}) {
  const session = useSyncExternalStore(subscribeSession, readSession, () => null);
  if (!session) {
    return (
      <p className="text-meta text-muted">
        <IntentLink href="/login" className="font-medium text-accent-text underline underline-offset-2">Sign in</IntentLink> to save this job
        {fitCheck ? (applyEmail ? ", draft the email and check your fit" : " and check your fit") : ""}.
      </p>
    );
  }
  return (
    <>
      <SaveButton userId={session.userId} jobId={jobId} />
      {fitCheck && <GeminiActions jobId={jobId} title={title} company={company} applyEmail={applyEmail} panels={panels} />}
    </>
  );
}

/** The Gemini buttons share one quota request: what's left today, and whether Premium locks them. */
function GeminiActions({ jobId, title, company, applyEmail, panels }: {
  jobId: string; title: string; company: string; applyEmail?: string | null; panels?: HTMLElement | null;
}) {
  const [quota, setQuota] = useState<Quota | null>(null);
  useEffect(() => {
    fitQuota().then((q) => { setQuota(q); setPremiumLocked(Boolean(q.premium?.enabled && !q.premium.active)); }).catch(() => {});
  }, []);
  const locked = Boolean(quota?.premium?.enabled && !quota.premium.active);
  return (
    <>
      {applyEmail && <DraftEmail jobId={jobId} quota={quota} locked={locked} panels={panels} />}
      <FitCheck jobId={jobId} title={title} company={company} quota={quota} locked={locked} panels={panels} />
    </>
  );
}

function SaveButton({ userId, jobId }: { userId: string; jobId: string }) {
  const [stage, setStage] = useState<Stage | null | "loading">("loading");
  const [problem, setProblem] = useState<"no-profile" | "error" | null>(null);
  useEffect(() => { stageOf(jobId).then(setStage).catch(() => setStage(null)); }, [jobId]);

  async function save() {
    setProblem(null);
    try {
      const r = await saveJob(userId, jobId);
      if (r === "no-profile") setProblem("no-profile"); else setStage("saved");
    } catch { setProblem("error"); }
  }
  const label = STAGES.find((s) => s.v === stage)?.label;
  return (
    <>
      {stage && stage !== "loading" ? (
        <IntentLink href="/applications" className={btn}><BookmarkCheck aria-hidden className="pop size-4 text-accent-text" />{label} · tracker</IntentLink>
      ) : (
        <button type="button" onClick={save} disabled={stage === "loading"} className={btn}><Bookmark aria-hidden className="size-4" />Save</button>
      )}
      {problem === "no-profile" && <span className="text-meta text-muted">Save your <IntentLink href="/profile/edit" className="font-medium text-accent-text underline">profile</IntentLink> first.</span>}
      {problem === "error" && <span role="alert" className="text-meta text-muted">Couldn&apos;t save. Try again.</span>}
    </>
  );
}

type Fit =
  | { kind: "idle" } | { kind: "notice" } | { kind: "checking" }
  | { kind: "done"; verdict: Verdict } | { kind: "error"; message: React.ReactNode };

/** `locked`: Premium is on and this person doesn't have it, so Tailor opens /premium and the last
 *  free fit check says what Premium adds. */
function FitCheck({ jobId, title, company, quota, locked, panels }: {
  jobId: string; title: string; company: string; quota: Quota | null; locked: boolean; panels?: HTMLElement | null;
}) {
  // What's left comes from the quota until a check or a tailored resume here says otherwise.
  const [leftNow, setLeft] = useState<number | null>(null);
  const [tailorLeftNow, setTailorLeft] = useState<number | null>(null);
  const left = leftNow ?? quota?.remaining ?? null;
  const tailorLeft = tailorLeftNow ?? quota?.tailor?.remaining ?? null;
  const limit = quota?.limit ?? 5;
  const [tailoring, setTailoring] = useState(false);
  const [state, setState] = useState<Fit>({ kind: "idle" });

  async function run() {
    try { localStorage.setItem(NOTICE_KEY, "1"); } catch {}
    setState({ kind: "checking" });
    try {
      const v = await checkFit(jobId);
      setLeft(v.remaining);
      setState({ kind: "done", verdict: v });
    } catch (e) {
      const err = e as Error & { status?: number; freesAt?: string };
      const message = err.status === 409 ? <>Add your resume to your <IntentLink href="/profile/edit" className="font-medium text-accent-text underline">profile</IntentLink> first.</>
        : err.status === 429 ? <>All {limit} checks used. The next one frees up at {err.freesAt ? new Date(err.freesAt).toLocaleTimeString([], { hour: "numeric", minute: "2-digit" }) : "a later time"}.</>
        : err.status === 401 ? <><IntentLink href="/login" className="font-medium text-accent-text underline">Sign in</IntentLink> again to check your fit.</>
        : `Couldn't check right now (${err.message}).`;
      if (err.status === 429) setLeft(0);
      setState({ kind: "error", message });
    }
  }
  function start() {
    let seen = false;
    try { seen = Boolean(localStorage.getItem(NOTICE_KEY)); } catch {}
    if (seen) run(); else setState({ kind: "notice" });
  }

  return (
    <>
      <button type="button" onClick={start} disabled={state.kind === "checking" || left === 0} aria-busy={state.kind === "checking"} className={btn}>
        {state.kind === "checking" && <Loader2 aria-hidden className="size-4 animate-spin" />}
        {state.kind === "checking" ? "Checking with Gemini…" : "Check my fit"}
        {left !== null && state.kind !== "checking" && <span className="font-mono font-normal text-muted">· {left} left today</span>}
      </button>
      {below(panels, <>
      {state.kind === "notice" && (
        <div role="dialog" aria-label="Before your first fit check" className="rounded-lg border border-line bg-surface p-4 text-body">
          <p>Gemini will compare this posting with the resume text saved on your profile.</p>
          <p className="mt-1.5 text-muted">On Gemini&apos;s free tier, Google may use what it&apos;s sent to improve its products. You get {limit} checks a day.</p>
          <div className="mt-3 flex gap-2">
            <button type="button" onClick={run} className="h-9 rounded-md bg-accent px-3.5 text-meta font-medium text-on-accent hover:bg-accent-hover">Continue</button>
            <button type="button" onClick={() => setState({ kind: "idle" })} className="h-9 rounded-md px-3 text-meta font-medium text-muted hover:bg-canvas hover:text-ink">Not now</button>
          </div>
        </div>
      )}
      {state.kind === "error" && <p role="alert" className="text-meta text-muted">{state.message}</p>}
      {/* Sketch C: the free checks are used up; say what Premium adds, once. */}
      {locked && left === 0 && (
        <p className="text-meta text-muted">
          {limit} of {limit} free checks used today. Premium gives 5 a day.{" "}
          <IntentLink href="/premium" className="font-medium text-accent-text underline underline-offset-2">Get Premium</IntentLink>
        </p>
      )}
      {state.kind === "done" && (
        <VerdictCard v={state.verdict}>
          {/* The next step after a verdict: the resume, reworded toward this job (2 a day). */}
          {locked ? (
            <IntentLink href="/premium" className={btn}>
              <Lock aria-hidden className="size-3.5" /> Tailor my resume for this job
              <span className="font-normal text-muted">· Premium</span>
            </IntentLink>
          ) : (
            <button type="button" onClick={() => setTailoring(true)} disabled={tailorLeft === 0} className={btn}>
              Tailor my resume for this job
              {tailorLeft !== null && <span className="font-mono font-normal text-muted">· {tailorLeft} left today</span>}
            </button>
          )}
        </VerdictCard>
      )}
      </>)}
      {tailoring && <TailorDialog jobId={jobId} title={title} company={company} onClose={() => setTailoring(false)} onMade={setTailorLeft} />}
    </>
  );
}

type Draft =
  | { kind: "idle" } | { kind: "notice" } | { kind: "drafting" }
  | { kind: "done"; draft: ApplyDraft } | { kind: "error"; message: React.ReactNode };

/** "Draft with agent": the application email, written from the post and the saved resume
 *  (api/src/apply_draft.py). One agent message. The person edits it and sends it themselves. */
function DraftEmail({ jobId, quota, locked, panels }: {
  jobId: string; quota: Quota | null; locked: boolean; panels?: HTMLElement | null;
}) {
  const [leftNow, setLeft] = useState<number | null>(null);
  const left = leftNow ?? quota?.agent?.remaining ?? null;
  const [state, setState] = useState<Draft>({ kind: "idle" });

  async function run() {
    try { localStorage.setItem(NOTICE_KEY, "1"); } catch {}
    setState({ kind: "drafting" });
    try {
      const d = await draftApplication(jobId);
      setLeft(d.remaining);
      setState({ kind: "done", draft: d });
    } catch (e) {
      const err = e as Error & { status?: number; freesAt?: string };
      const link = (href: string, text: string) => <IntentLink href={href} className="font-medium text-accent-text underline">{text}</IntentLink>;
      const message = err.status === 409 ? <>Add your resume to your {link("/profile/edit", "profile")} first.</>
        : err.status === 402 ? <>Drafting is part of {link("/premium", "Premium")}.</>
        : err.status === 429 ? <>Today&apos;s agent messages are used. The next one frees up at {err.freesAt ? new Date(err.freesAt).toLocaleTimeString([], { hour: "numeric", minute: "2-digit" }) : "a later time"}.</>
        : err.status === 401 ? <>{link("/login", "Sign in")} again to draft the email.</>
        : `Couldn't draft it right now (${err.message}).`;
      if (err.status === 429) setLeft(0);
      setState({ kind: "error", message });
    }
  }
  function start() {
    let seen = false;
    try { seen = Boolean(localStorage.getItem(NOTICE_KEY)); } catch {}
    if (seen) run(); else setState({ kind: "notice" });
  }

  return (
    <>
      {locked ? (
        <IntentLink href="/premium" className={btn}>
          <Lock aria-hidden className="size-3.5" /> Draft with agent<span className="font-normal text-muted">· Premium</span>
        </IntentLink>
      ) : (
        <button type="button" onClick={start} disabled={state.kind === "drafting" || left === 0} aria-busy={state.kind === "drafting"} className={btn}>
          {state.kind === "drafting" && <Loader2 aria-hidden className="size-4 animate-spin" />}
          {state.kind === "drafting" ? "Drafting…" : state.kind === "done" ? "Draft again" : "Draft with agent"}
          {left !== null && state.kind !== "drafting" && <span className="font-mono font-normal text-muted">· {left} left today</span>}
        </button>
      )}
      {below(panels, <>
        {state.kind === "notice" && (
          <div role="dialog" aria-label="Before your first draft" className="rounded-lg border border-line bg-surface p-4 text-body">
            <p>Gemini will write the email from this post and the resume text saved on your profile. Your email address and phone number aren&apos;t sent.</p>
            <p className="mt-1.5 text-muted">On Gemini&apos;s free tier, Google may use what it&apos;s sent to improve its products. A draft uses one of your agent messages.</p>
            <div className="mt-3 flex gap-2">
              <button type="button" onClick={run} className="h-9 rounded-md bg-accent px-3.5 text-meta font-medium text-on-accent hover:bg-accent-hover">Continue</button>
              <button type="button" onClick={() => setState({ kind: "idle" })} className="h-9 rounded-md px-3 text-meta font-medium text-muted hover:bg-canvas hover:text-ink">Not now</button>
            </div>
          </div>
        )}
        {state.kind === "error" && <p role="alert" className="text-meta text-muted">{state.message}</p>}
        {/* A new key per draft: "Draft again" replaces the edited fields with the new text. */}
        {state.kind === "done" && <DraftCard key={state.draft.subject + state.draft.body} draft={state.draft} />}
      </>)}
    </>
  );
}

function DraftCard({ draft }: { draft: ApplyDraft }) {
  const [subject, setSubject] = useState(draft.subject);
  const [body, setBody] = useState(draft.body);
  const [copied, setCopied] = useState(false);
  const copy = async () => {
    try {
      await navigator.clipboard.writeText(`To: ${draft.to}\nSubject: ${subject}\n\n${body}`);
      setCopied(true);
      setTimeout(() => setCopied(false), 1500);
    } catch {}
  };
  const field = "mt-1 w-full rounded-md border border-line bg-canvas px-3 py-2 text-body font-normal outline-none focus-visible:border-ink focus-visible:ring-2 focus-visible:ring-accent/40";
  return (
    <section aria-label="Application email" className="grid gap-3 rounded-lg border border-line p-4 text-body">
      <p className="text-meta"><span className="font-medium">To </span><span className="font-mono">{draft.to}</span></p>
      <label className="text-meta font-medium">Subject<input value={subject} maxLength={200} onChange={(e) => setSubject(e.target.value)} className={field} /></label>
      <label className="text-meta font-medium">Email
        <textarea value={body} maxLength={4000} onChange={(e) => setBody(e.target.value)} rows={6} className={`${field} resize-none leading-relaxed [field-sizing:content]`} />
      </label>
      <div className="flex flex-wrap gap-2">
        <a href={gmailUrl(draft.to, subject, body)} target="_blank" rel="noopener"
          className="press inline-flex h-10 items-center gap-1.5 rounded-md bg-ink px-3.5 text-meta font-medium text-canvas">
          Open in Gmail<ExternalLink aria-hidden className="size-3.5" />
        </a>
        <a href={mailtoUrl(draft.to, subject, body)} className={btn}>Open in mail app</a>
        <button type="button" onClick={copy} className={btn}><Copy aria-hidden className="size-4" />{copied ? "Copied" : "Copy"}</button>
      </div>
      <p className="text-caption text-muted">From Gemini, using this post and your saved resume. Read it and make it yours: Aventra never sends anything for you.</p>
    </section>
  );
}

/** Renders into the panel slot under the action bar when there is one, else in place. */
function below(slot: HTMLElement | null | undefined, node: React.ReactNode) {
  return slot ? createPortal(node, slot) : node;
}

const TONE = { strong: "Strong fit", partial: "Partial fit", weak: "Weak fit" } as const;

function VerdictCard({ v, children }: { v: Verdict; children?: React.ReactNode }) {
  return (
    <div role="status" className="rounded-lg border border-line p-4 text-body">
      <p className="flex items-baseline gap-2">
        <span className="font-medium">{TONE[v.fit]}</span>
        {v.score !== null && <span className="font-mono text-meta text-muted">{v.score}/100</span>}
      </p>
      {v.experience && <p className="mt-1.5 text-muted">{v.experience}</p>}
      <div className="mt-3 grid gap-3 sm:grid-cols-2">
        <List title="You show" items={v.matched} />
        <List title="Not on your resume" items={v.missing} />
      </div>
      {v.advice && <p className="mt-3">{v.advice}</p>}
      {children && <div className="mt-4">{children}</div>}
      <p className="mt-3 text-caption text-muted">From Gemini, using only this posting and your saved resume. Check it against the posting.</p>
    </div>
  );
}

function List({ title, items }: { title: string; items: string[] }) {
  return (
    <div>
      <p className="text-meta text-muted">{title}</p>
      {items.length ? (
        <ul className="mt-1 list-disc space-y-0.5 pl-4 marker:text-faint">{items.map((x) => <li key={x}>{x}</li>)}</ul>
      ) : <p className="mt-1 text-muted">Nothing listed.</p>}
    </div>
  );
}
