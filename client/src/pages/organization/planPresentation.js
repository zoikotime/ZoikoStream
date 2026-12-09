// Which plans the organization Billing page offers, and what each card's call-to-action is.
//
// Pure functions, deliberately separated from Billing.jsx: the CTA matrix is a commercial
// rule with a dozen cases, and pinning it needs a table test rather than a dozen renders.
// Nothing here talks to the network or reads a price — it maps backend-reported state onto
// a label and an intent, and Billing.jsx renders that intent.
//
// THE CURRENT PLAN IS ALWAYS THE BACKEND'S `entitlements.plan_slug` (services/org.py), never
// inferred from price text, card order or what is published. This module only ever compares
// slugs.

// Retired tiers, hidden from plan SELECTION. They are still real rows in the plans table and
// still real subscriptions — migrate_plan_names.py renames starter -> developer and
// pro -> business, and until that has run against a deployment both spellings are served by
// GET /organization/plans. Hiding them here stops the console offering a tier nobody should
// buy; it deletes nothing and migrates nobody. See visiblePlans() for the one case where a
// retired plan is still shown.
export const RETIRED_PLAN_SLUGS = ["starter", "pro"];

// Display hierarchy: Developer -> Business -> Enterprise. The retired slugs carry the rank of
// the tier they become, which is the same equivalence migrate_plan_names.py encodes
// (starter IS developer, pro IS business) rather than a second, conflicting judgement.
export const PLAN_RANK = {
  developer: 1,
  business: 2,
  enterprise: 3,
  starter: 1,
  pro: 2,
};

/** Is this subscription in a trial right now, in EITHER stored spelling?
 *
 *  `trialing` is the Section 12 state every subscription current code creates. `trial` is the
 *  pre-Section-12 spelling, still present on older rows — models/subscription.py carries it as
 *  a legacy alias (`"trial": "trialing"`) and exposes SUBSCRIPTION_TRIALING_STATES so queries
 *  match both.
 *
 *  THE BUG THIS CLOSES: the Billing card asked `status === "trial"` — only the dead spelling.
 *  A real trial reports `trialing`, so the test never matched, and the card fell through to
 *  the renewal wording: it printed "Renews on 7 Oct 2026" over a date that was the TRIAL END.
 *  Nothing renews then; the trial lapses or converts, and the two are not the same promise to
 *  put in front of someone deciding whether to pay.
 *
 *  services/org.py hit the identical bug in the trial-ending warning — it compared against the
 *  same dead literal and so never fired — and fixed it by normalizing instead of matching a
 *  string. This is that fix, on the client side of the same contract.
 */
export function isTrialing(status) {
  return ["trialing", "trial"].includes(String(status ?? "").trim().toLowerCase());
}

/** What the Current plan card may say about the next billing date: `{ state, date }`.
 *
 *  THE BUG THIS CLOSES (#11): the card printed "Renews on {current_period_end}" for every
 *  non-trial status. That column is Stripe's period boundary, and it moves only when the
 *  renewal webhook is applied. When that webhook was missed, an active monthly plan read
 *  "Renews on Nov 14, 2026" on Dec 5, and past_due and canceled plans read "Renews on" too.
 *
 *  The backend now judges this itself, with its own clock (services/org.subscription_renewal),
 *  and sends `entitlements.renewal`. That answer is used whenever it is present. The branch
 *  below it only covers an older backend that does not send it, and it follows the SAME
 *  rules. Neither ever computes a date. A boundary that has passed is shown as when the
 *  period ended, never as an upcoming renewal. A missing date says the date is unavailable.
 *  Only the provider can move a status to Past Due or Canceled, so the status is never
 *  changed here either.
 *
 *  States: renews, renewal_pending, unknown, past_due, canceled, expired, suspended,
 *  trial_ends, trial_ended, trial, pending_activation, none.
 */
export function renewalStatus(ent, now = new Date()) {
  const fromServer = ent?.renewal;
  if (fromServer && typeof fromServer.state === "string") {
    return { state: fromServer.state, date: fromServer.date ?? null };
  }
  const status = String(ent?.status ?? "").trim().toLowerCase();
  if (!status || status === "trial_eligible") return { state: "none", date: null };
  const ahead = (iso) => {
    const t = Date.parse(iso);
    return Number.isNaN(t) ? null : t > now.getTime();
  };
  if (isTrialing(status)) {
    if (!ent.trial_ends_at) return { state: "trial", date: null };
    const upcoming = ahead(ent.trial_ends_at);
    if (upcoming === null) return { state: "trial", date: null };
    return { state: upcoming ? "trial_ends" : "trial_ended", date: ent.trial_ends_at };
  }
  if (status === "active" || status === "plan_change_scheduled") {
    const upcoming = ent.current_period_end ? ahead(ent.current_period_end) : null;
    if (upcoming === null) return { state: "unknown", date: null };
    return { state: upcoming ? "renews" : "renewal_pending", date: ent.current_period_end };
  }
  if (status === "past_due") return { state: "past_due", date: null };
  if (["canceled", "cancelled", "closed"].includes(status)) return { state: "canceled", date: null };
  if (status === "trial_expired") return { state: "expired", date: ent.trial_ends_at ?? null };
  if (status === "suspended") return { state: "suspended", date: null };
  if (status === "conversion_pending" || status === "pending_activation") {
    return { state: "pending_activation", date: null };
  }
  return { state: "unknown", date: null };
}

/** Can this page place `slug` in the Developer → Business → Enterprise hierarchy?
 *
 *  THE ONE PREDICATE, because two spellings of it had drifted apart. `planCta` stops offering
 *  a purchase whenever the current plan cannot be RANKED — which is true both when there is no
 *  entitled slug and when the slug is real but outside the five this page knows. Billing's
 *  explanatory banner, meanwhile, asked only whether `plan_slug` was empty. So an organization
 *  entitled to any other slug fell into the gap: every card read "Talk to an expert", and
 *  nothing on the page said why, which is indistinguishable from all three tiers genuinely
 *  being sales-led.
 */
export function isRankedPlan(slug) {
  return !!slug && PLAN_RANK[slug] !== undefined;
}

/** Plans to render in Available Plans, in hierarchy order.
 *
 *  A retired plan is dropped UNLESS it is the organization's own current plan. Hiding the tier
 *  a customer is actually paying for would leave them looking at three cards, none of them
 *  theirs, with no indication which one they are on — so their card stays, marked Current, and
 *  they keep an honest view of what they have. Nobody else is ever offered it.
 */
export function visiblePlans(plans, currentSlug) {
  return (plans || [])
    .filter((p) => !RETIRED_PLAN_SLUGS.includes(p.slug) || p.slug === currentSlug)
    .slice()
    .sort((a, b) => (PLAN_RANK[a.slug] ?? 99) - (PLAN_RANK[b.slug] ?? 99));
}

/** What this plan's card should offer, given the organization's actual subscription.
 *
 *  Returns one of:
 *    { kind: "current"   } — this is the live plan; the button is disabled
 *    { kind: "buy"       } — NO subscription yet; a first purchase, not an upgrade
 *    { kind: "upgrade"   } — a higher, self-service tier; keeps the existing Stripe path
 *    { kind: "downgrade" } — a lower tier; a sales conversation, never a browser-side change
 *    { kind: "contact"   } — quote-led (Enterprise), or a tier this page cannot rank
 *
 *  `buy` and `upgrade` reach the SAME Stripe checkout endpoint. They are separate kinds
 *  because they are separate claims: "Upgrade" told a brand-new organization it was moving
 *  up from something it did not have, and the backend answered the click with
 *  "This organization has no subscription record to upgrade" — a refusal that named the
 *  page's own mistaken assumption back at the customer.
 *
 *  `checkoutLocked` is the SERVER's answer to "would a new checkout create a SECOND paid
 *  subscription" — the same predicate the checkout endpoint's 409 guard uses. It is what keeps
 *  this page from offering a button whose only possible outcome is that refusal.
 *
 *  `self_service` is the SERVER's answer to "is an approved Stripe price configured"
 *  (routers/organization.py::list_plans). It is never overridden here, so a plan Finance has
 *  not priced can never render a purchase button no matter where it sits in the hierarchy.
 */
export function planCta(plan, currentSlug, { checkoutLocked = false } = {}) {
  if (plan.slug === currentSlug) return { kind: "current" };

  const currentRank = PLAN_RANK[currentSlug];
  const targetRank = PLAN_RANK[plan.slug];

  // No entitled plan, or a slug this page does not know.
  if (currentRank === undefined || targetRank === undefined) {
    // `checkoutLocked` is the BACKEND's answer to "is Stripe already billing this tenant"
    // (entitlements.checkout_locked ← has_live_provider_subscription). When it is true there
    // is a live subscription that this page cannot place in the hierarchy — a completed but
    // not-yet-activated conversion, or a plan outside Developer/Business/Enterprise. Offering
    // "Upgrade" there is exactly the bug: checkout answers 409 every time, because succeeding
    // would mean a second subscription and a second charge. So nothing is purchasable and the
    // tier is not guessed at; the conversation goes to a human.
    if (checkoutLocked) return { kind: "contact" };
    // Genuinely no live subscription: this is a FIRST PURCHASE, not a move between tiers.
    // Nothing is being upgraded, so the card must not say so.
    return plan.self_service ? { kind: "buy" } : { kind: "contact" };
  }

  if (targetRank < currentRank) return { kind: "downgrade" };
  // Equal rank across different slugs means a retired tier and its replacement (pro/business).
  // That is neither an upgrade nor a downgrade, so it goes to sales rather than to checkout.
  if (targetRank === currentRank) return { kind: "contact" };

  // Higher tier. Enterprise lands here too and is contract-priced, so self_service — not the
  // rank — decides whether there is anything to buy.
  return plan.self_service ? { kind: "upgrade" } : { kind: "contact" };
}

/** Where a downgrade goes: the existing public contact form, with the plan already named.
 *  Downgrades are never executed from the browser — there is no endpoint for it and Section 12
 *  requires an approved path — so this is a route, not a mutation.
 */
export function downgradePath(plan) {
  return `/contact?plan=${encodeURIComponent(plan.name)}&action=downgrade`;
}
