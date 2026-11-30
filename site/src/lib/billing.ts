// Premium (api/src/billing.py; docs/strategy/premium/plan.md). The server decides who is premium;
// the page only asks and shows. Razorpay's checkout script loads only when someone subscribes.
import { shortDate } from "./format";
import { api } from "./tracker";

export type Plan = "monthly" | "quarterly";

export interface Subscription {
  plan: Plan;
  status: string;
  current_end: string | null;
  cancel_at_end: boolean;
}

export interface Billing {
  /** The PREMIUM switch: off means nothing is locked. */
  enabled: boolean;
  /** Razorpay is set up on the server, so the checkout can open. */
  checkout: boolean;
  premium: boolean;
  subscription: Subscription | null;
  granted_until: string | null;
  plans: Record<Plan, { price: number; months: number }>;
}

export const billingMe = (): Promise<Billing> => api("/api/billing/me");

export const cancelPremium = (now = false): Promise<Billing> =>
  api("/api/billing/cancel", { method: "POST", body: JSON.stringify({ now }) });

/** Subscribe: the API creates the subscription, Razorpay's sheet takes the mandate and the first
 *  payment, and the API checks Razorpay's signature before Premium switches on. Resolves with the
 *  new state, or null when the person closed the sheet. */
export async function subscribe(plan: Plan, prefill: { name?: string; email?: string }): Promise<Billing | null> {
  const { subscription_id, key_id } = await api("/api/billing/subscribe", { method: "POST", body: JSON.stringify({ plan }) });
  const Razorpay = await loadCheckout();
  const paid = await new Promise<RazorpayResult | null>((resolve, reject) => {
    const sheet = new Razorpay({
      key: key_id,
      subscription_id,
      name: "Aventra",
      description: plan === "monthly" ? "Premium, monthly" : "Premium, every 3 months",
      prefill,
      theme: { color: "#ffb21a" }, // --accent (globals.css): Razorpay needs a hex value, not a variable
      handler: resolve,
      modal: { ondismiss: () => resolve(null) },
    });
    sheet.on("payment.failed", (r: { error?: { description?: string } }) =>
      reject(new Error(r.error?.description || "The payment didn't go through. Try a card or another UPI app.")));
    sheet.open();
  });
  if (!paid) return null;
  return api("/api/billing/verify", { method: "POST", body: JSON.stringify(paid) });
}

interface RazorpayResult { razorpay_payment_id: string; razorpay_subscription_id: string; razorpay_signature: string }
type RazorpayCtor = new (options: Record<string, unknown>) => { open(): void; on(event: string, fn: (r: never) => void): void };

let checkout: Promise<RazorpayCtor> | null = null;

function loadCheckout(): Promise<RazorpayCtor> {
  const w = window as unknown as { Razorpay?: RazorpayCtor };
  if (w.Razorpay) return Promise.resolve(w.Razorpay);
  checkout ??= new Promise<RazorpayCtor>((resolve, reject) => {
    const s = document.createElement("script");
    s.src = "https://checkout.razorpay.com/v1/checkout.js";
    s.async = true;
    s.onload = () => (w.Razorpay ? resolve(w.Razorpay) : reject(new Error("Razorpay didn't load")));
    s.onerror = () => { checkout = null; reject(new Error("Couldn't reach Razorpay. Check your connection and try again.")); };
    document.head.appendChild(s);
  });
  return checkout;
}

/** "30 Dec" for an end date, written like every other date on the site. */
export const endDate = (iso: string | null) => shortDate(iso);
