-- Premium with Razorpay subscriptions (docs/strategy/premium/plan.md; docs/decisions.md, 2026-11-15).
--
-- Analogy: a gym membership. Razorpay is the bank that takes the fee and tells the gym when it went
-- through; these tables are the gym's members' list. The front desk (the API) checks it on every
-- visit through is_premium(), and never takes the member's word for it.
--
-- All three tables reference auth.users, not students: a person may delete and re-create their
-- profile (0004), and that must not wipe what they paid for (the H1 lesson, 0020).

-- One row per Razorpay subscription. Written only by the API (subscribe, verify, webhooks, the
-- nightly re-read); the browser may read its own rows for the Billing page.
CREATE TABLE subscriptions (
  id                       bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  user_id                  uuid NOT NULL REFERENCES auth.users (id) ON DELETE CASCADE,
  razorpay_subscription_id text NOT NULL UNIQUE,
  plan                     text NOT NULL CHECK (plan IN ('monthly', 'quarterly')),
  -- Razorpay's own states (https://razorpay.com/docs/payments/subscriptions/states/).
  status                   text NOT NULL CHECK (status IN ('created', 'authenticated', 'active', 'pending',
                                                           'halted', 'cancelled', 'completed', 'expired', 'paused')),
  current_start            timestamptz,
  current_end              timestamptz,  -- Razorpay's end of the paid period: the only end time used
  cancel_at_end            boolean NOT NULL DEFAULT false,
  created_at               timestamptz NOT NULL DEFAULT now(),
  updated_at               timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX subscriptions_user_idx ON subscriptions (user_id, status);

ALTER TABLE subscriptions ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON subscriptions FROM anon, authenticated;
GRANT SELECT ON subscriptions TO authenticated;
CREATE POLICY "read own subscriptions" ON subscriptions FOR SELECT TO authenticated
  USING (user_id = (SELECT auth.uid()));

-- Every webhook delivery, stored once by Razorpay's event id: a repeated delivery changes nothing
-- (edge case 13). API only.
CREATE TABLE billing_events (
  event_id     text PRIMARY KEY,
  type         text NOT NULL,
  payload      jsonb NOT NULL,
  received_at  timestamptz NOT NULL DEFAULT now()
);
ALTER TABLE billing_events ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON billing_events FROM anon, authenticated;

-- Premium given by hand in /admin: Shrey, beta testers, a moved subscription (edge cases 19, 24).
-- API only.
CREATE TABLE premium_grants (
  id          bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  user_id     uuid NOT NULL REFERENCES auth.users (id) ON DELETE CASCADE,
  until       timestamptz NOT NULL,
  reason      text NOT NULL CHECK (char_length(reason) BETWEEN 1 AND 200),
  granted_by  uuid REFERENCES auth.users (id) ON DELETE SET NULL,
  created_at  timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX premium_grants_user_idx ON premium_grants (user_id, until);
ALTER TABLE premium_grants ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON premium_grants FROM anon, authenticated;

-- Who counts as premium (plan, section 2):
--   authenticated, active             yes
--   pending (a renewal is failing)    until current_end; no grace days (Shrey)
--   cancelled                         until current_end (the period already paid for)
--   created, halted, completed, ...   no
--   an unexpired premium_grants row   yes
-- Runs as the caller (no SECURITY DEFINER) and only the API's owner connection may call it.
CREATE FUNCTION public.is_premium(uid uuid) RETURNS boolean
LANGUAGE sql STABLE SET search_path = '' AS $$
  SELECT EXISTS (
    SELECT 1 FROM public.subscriptions s
    WHERE s.user_id = uid
      AND (s.status IN ('authenticated', 'active')
           OR (s.status IN ('pending', 'cancelled') AND s.current_end > now()))
  ) OR EXISTS (
    SELECT 1 FROM public.premium_grants g WHERE g.user_id = uid AND g.until > now()
  );
$$;
REVOKE ALL ON FUNCTION public.is_premium(uuid) FROM PUBLIC, anon, authenticated;

-- Deleting an account while a subscription can still charge would keep charging for an account that
-- is gone (edge case 17). The page cancels on Razorpay first (POST /api/billing/cancel, at once);
-- this refusal is the backstop if that step was skipped.
CREATE OR REPLACE FUNCTION public.delete_my_account() RETURNS void
LANGUAGE plpgsql SECURITY DEFINER SET search_path = '' AS $$
DECLARE
  me uuid := auth.uid();
BEGIN
  IF me IS NULL THEN
    RAISE EXCEPTION 'not signed in' USING ERRCODE = '42501';
  END IF;
  IF EXISTS (SELECT 1 FROM public.subscriptions
             WHERE user_id = me AND status IN ('authenticated', 'active', 'pending')) THEN
    RAISE EXCEPTION 'cancel Premium before deleting your account';
  END IF;
  DELETE FROM auth.users WHERE id = me;
END;
$$;
