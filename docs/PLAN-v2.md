# v2 delivery plan

Spec: `docs/PRD-v2.md`. Format follows the v1 plan (`docs/IMPLEMENTATION_PLAN.md`).
Each milestone ships as a minor release (1.1, 1.2, ...) so merchants get value
early; **2.0.0** is tagged when online payments are live. One GitHub issue per
numbered item below, created when its milestone starts; autonomous runs take
them from `docs/backlog.md` in order, as in v1.

## 0. Entry conditions

- v1.0.0 tagged, deployed and soaked (#56 closed).
- 60 days of v1 production data for the §3 baselines, or a written decision
  by the owner to start without them.
- PRD §12 Q1 (payment provider) answered before M2; Q2/Q3 before M3.
- CI billing fixed, so every v2 branch is verified on SQLite and PostgreSQL.

## 1. Milestones

### M0 — Foundation (release 1.1, no user-visible change)

1. Split `api/main.py` into routers by area; pure move, no logic edits, one
   router per commit, full suite on both databases after each.
2. Rename the email worker's role to "worker" in docs and Render; keep the
   file and process as they are (one timer per job, as in v1).
3. Structured checkout address (`country`, `region`, `city`,
   `postal_code`) on `Order` and `CustomerAddress`, optional in the API and
   the form for now. Needed by shipping zones and by payment providers.

Exit: suite green on SQLite and PostgreSQL; smoke test passes; no API
response changed except the new optional address fields.

### M1 — Shipping and promotions (release 1.2)

No external dependencies, so this ships first.

4. `ShippingZone`/`ShippingZoneRule`/`ShippingMethod` models + migration;
   CRUD under `/stores/{slug}/shipping/*`; tie detection on save.
5. `POST /stores/{slug}/shipping/quote`; checkout requires a method when
   the store has zones and snapshots it on the order; flat `shipping_fee`
   remains the fallback.
6. Pickup method (no address) and `cod_allowed` per method.
7. Settings UI: zones, methods, "test an address"; checkout method picker.
8. `DiscountCode`/`DiscountRedemption` + data migration of the v1 store code
   into one record (keep old columns readable for one release).
9. Code validation in checkout: type, window, minimum, scope, per-buyer
   limit, use cap under concurrency (row lock on PostgreSQL, same pattern as
   the stock race test).
10. Promotions UI with uses and discount-given per code.
11. COD risk count per phone per store in the order view (§7.19), plus a
    store setting to require online payment/advance for flagged numbers
    (the "online" half activates in M2).

Exit: v1 stores with no zones and one code check out exactly as before
(regression test); zone matching, tie, scope, cap-race and rounding tests;
browser pass at 375 px and keyboard-only.

### M2 — Online payments (release 2.0.0)

12. `api/payments/`: adapter interface + fake provider; `PaymentAccount`,
    `Payment`, `PaymentEvent`, `Refund` models; `PAYMENT_CREDENTIALS_KEY`
    startup guard; credentials encrypted (`cryptography` Fernet — the only
    planned new dependency; provider HTTP calls use stdlib `urllib` unless
    the chosen provider's signature scheme needs its SDK).
13. Checkout "Pay now": order in `awaiting_payment`, stock and code held,
    payment created, redirect URL returned; add the state to the transition
    table.
14. Webhook endpoint per provider: signature check first, event dedupe by
    provider event id, amount/currency match, guarded transitions.
15. Worker jobs: hold expiry (default 30 min) releasing stock and code;
    reconciliation of payments unresolved after 15 min.
16. First real provider module (PRD Q1) in test mode; staging run against the
    provider sandbox.
17. Provider refunds from the returns and cancel flows: full/partial,
    idempotency key, `pending` → `refunded`/`failed`.
18. Settings UI (connect account, test/live, enable) and storefront payment
    choice; order page states for processing/failed/expired/retry.

Exit: fake-provider tests for success, failure, duplicate webhook, bad
signature, wrong amount, late webhook after expiry, refund over captured,
concurrent refunds; a real sandbox payment and refund on staging; logs
checked for no credentials, card data or buyer PII; security audit
(security-privacy-auditor) on the whole milestone diff.

### M3 — Plans and limits (release 2.1)

19. `Plan`/`Subscription`/`BillingEvent`; plans editable in the admin
    console; seed Free and Pro.
20. Limit checks at the writes named in PRD §7.16, 402 with the limit name;
    dashboard usage meter and upgrade prompts.
21. Billing: recurring provider if Q2 says so, otherwise manual invoices
    with the admin console setting `active`/`past_due`; grace period and
    downgrade behaviour (never delete).
22. Grandfathering: every v1 store gets Pro limits until launch + 90 days.

Exit: tests for each limit at the boundary, downgrade with over-limit data,
grace expiry, duplicate billing webhooks; platform billing tables share no
rows or endpoints with merchant payments.

### M4 — Operator toil (release 2.2)

23. Cloudflare for SaaS custom hostnames: register, poll, go live, remove;
    allowed origins read verified domains from the DB.
24. Scheduled retention in the worker, with a pre-delete CSV download.
25. Worker imports captured image URLs into R2 (type, size, SSRF guard
    against private and link-local addresses).
26. Calls: TURN with short-lived credentials, or keep beta (PRD Q4).

Exit: hostname flow on a staging domain; SSRF test with private-range URLs;
retention job deletes only past-window rows, per store.

## 2. Data

All additions are listed in PRD §9. Rules unchanged from v1: one Alembic
head, upgrade/downgrade/upgrade clean on SQLite and PostgreSQL 16, money in
`Numeric(10, 2)`, every tenant row carries `store_id` and is indexed on it.
Drop the v1 `discount_code`/`discount_percent` columns in the release after
M1, not in M1.

## 3. Security

- Webhook endpoints are unauthenticated by design: signature before any
  side effect, body size cap, per-provider rate limit.
- Payment credentials and billing keys are write-only in the API and never
  logged; extend the v1 PII-free logging test to cover them.
- Tenant scoping tests for every new route group (shipping, promotions,
  payments, refunds, plans), the same shape as the v1 cross-tenant tests.
- `pip-audit` after adding `cryptography`.

## 4. Tests

Every item ships its own tests (v1 rule). Suite must stay green on both
databases after each item. New race tests (PostgreSQL only): last code use,
concurrent refunds on one payment, webhook and expiry job on the same order.

## 5. Observability

v1 logging rules apply. Add INFO lines for payment created/succeeded/failed
and refund requested/settled (store id, order number, provider id only);
WARNING on reconciliation fixing a state; ERROR on amount mismatch or
signature failure. Admin console diagnostics gains: payments unresolved
> 1 hour, failed refunds, hostnames stuck > 24 hours.

## 6. Order and rough size

| Milestone | Items | Size (autonomous runs, one item each) |
|---|---|---|
| M0 | 1–3 | 3–5 |
| M1 | 4–11 | 8–10 |
| M2 | 12–18 | 8–12 |
| M3 | 19–22 | 4–6 |
| M4 | 23–26 | 4–5 |

M3 and M4 do not depend on each other and can swap if the owner wants
revenue later and less toil sooner.

## 7. Definition of done for 2.0.0

- PRD §7.13–7.15 acceptance met; M0–M2 exit criteria met.
- Real sandbox payment, failed payment, expired hold and refund walked
  through on staging, then one small live payment and refund in production.
- Docs match the code: PRD v1 §15 roadmap updated, README known limits,
  runbook (new secrets, webhook URLs, reconciliation), CHANGELOG.
- Backup restore rehearsed again after the new tables exist.
