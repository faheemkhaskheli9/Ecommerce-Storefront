# Marketday Storefront PRD — Version 2

Status: draft, 2026-09-27. Builds on `docs/PRD.md` (v1). Everything in v1
stays in force unless a section below changes it. Delivery plan:
`docs/PLAN-v2.md`.

## 1. Summary

v1 lets a small merchant open a shop, take cash-on-delivery (COD) orders and
run them from a dashboard. v2 is about **getting paid and delivering with
less manual work**, and about letting the platform itself earn money:

1. Online payments beside COD, with provider refunds.
2. Shipping zones and methods instead of one flat fee.
3. Real promotions instead of one discount code per store.
4. Platform plans with usage limits (the platform's revenue).
5. Less operator toil: automatic custom-domain setup, scheduled retention,
   images imported from URLs.

v2 does not add new channels (apps, marketplace) and does not redesign the
storefront.

## 2. Why now

What v1 leaves on the table, taken from open issues and v1 known limits:

| Gap in v1 | Effect | Issue |
|---|---|---|
| COD only; advance payment is instructions plus a hand-typed reference | Prepaid merchants cannot use the platform; COD refusals cost merchants stock and courier fees | #7 |
| Returns record a refund state, but money moves by hand | Refunds are slow and error-prone | #39 |
| One `shipping_fee` per store | A merchant cannot charge more for far cities, offer express, or offer pickup | #16 |
| One `discount_code` + `discount_percent` column per store | No second code, no fixed-amount code, no expiry, no usage cap | #16 |
| No stock hold for an unpaid order | Needed once orders can wait on a payment | #38 |
| No plans or limits | The platform has no revenue and no guard against one tenant using unbounded resources | #17 |
| Custom domains need manual Cloudflare steps per shop | Operator work grows with every paying merchant | #15 |
| Retention is a manual apply; imported image URLs are never fetched | Merchants must remember to purge and must re-upload photos | PRD v1 §15 |
| Calls run on STUN only (beta) | Calls fail on restrictive networks | #10 |

## 3. Goals and success metrics

Baselines come from the first 60 days of v1 in production. Targets are
set once the baseline exists; the numbers below are the starting targets.

| Goal | Metric | Starting target |
|---|---|---|
| Prepaid checkout works | Share of orders paid online at stores that enable it | ≥ 30% |
| Fewer failed COD deliveries | Cancelled-after-confirmation + returned orders, as a share of confirmed orders | down 20% vs v1 baseline |
| Payments are correct | Orders whose payment status disagrees with the provider after reconciliation | 0 |
| Delivery pricing fits the merchant | Active stores with ≥ 1 shipping zone configured | ≥ 50% |
| Promotions get used | Orders with a discount code applied | tracked, no target |
| Platform earns | Paying stores / active stores | ≥ 5% at 90 days |
| Less operator toil | Custom domains live without an operator step | 100% |

"Active store" = a store with ≥ 1 published product and ≥ 1 order in the
last 30 days.

## 4. Non-goals (v2)

- Marketplace-wide discovery across merchants.
- Native mobile apps.
- Automated tax calculation or legal tax compliance (tax stays a
  merchant-set rate).
- Payouts or settlement reports run by the platform. The merchant's own
  payment-provider account receives the money; the platform never holds
  merchant funds.
- Cloud call recording (recording stays local to the device).
- Multi-warehouse inventory.
- A merchant-facing public API or outbound webhooks (#19) — revisit in v3.
- AdSense (#1).

## 5. Users

Unchanged from v1 (merchant owner and staff, shopper, operator), plus:

- **Platform owner** — sets plan prices and limits and watches plan revenue
  from the admin console.

## 6. User journeys

### 6.1 Shopper pays online

1. Shopper reaches checkout. Totals are computed on the server as in v1,
   now including the chosen shipping method and any codes.
2. Shopper picks **Pay now** or **Cash on delivery** (only the methods the
   store enabled and that fit the order).
3. On **Pay now**, the API creates the order in `awaiting_payment`, holds
   the stock, creates a payment with the provider and returns a redirect or
   hosted-page URL.
4. The shopper pays on the provider page and returns to the order page. The
   page shows "payment processing" until the provider's webhook confirms.
5. On a verified success webhook, the order becomes `pending` with payment
   `paid` (a paid order skips the COD `unconfirmed` step), and the usual new-order notification and emails go out.
6. If payment fails or the hold expires (default 30 minutes), the order is
   cancelled and the stock released. The shopper can retry from the order
   page while the hold is live.

### 6.2 Merchant refunds a paid order

1. Merchant approves a return or cancels a paid order.
2. Merchant chooses **Refund through provider** (full or partial amount up
   to what was captured) or **Mark refunded by hand** (v1 behaviour).
3. The provider refund is requested once per click (idempotency key); the
   refund state moves `pending` → `refunded` on the provider's confirmation,
   or to `failed` with the provider's reason.

### 6.3 Merchant sets up shipping

1. Merchant creates zones (e.g. "Karachi", "Rest of Pakistan",
   "International") from countries, regions/provinces and cities.
2. Each zone has one or more methods: name, fee, optional free-shipping
   threshold, delivery estimate text, COD allowed yes/no.
3. Optional store pickup with pickup instructions.
4. At checkout, the shopper's address selects the zone; they pick a method.
   An address that matches no zone cannot check out, with a clear message.

### 6.4 Merchant runs a promotion

1. Merchant creates a code: percent or fixed amount or free shipping;
   optional minimum subtotal, start/end dates, total-use cap, one use per
   buyer, and a product/category scope.
2. Shopper enters it at checkout; the server validates and applies it. One
   code per order in v2.

### 6.5 Merchant picks a plan

1. A new merchant starts on **Free**.
2. Hitting a limit (products, staff, custom domain, online payments) shows
   what the limit is and an **Upgrade** action; nothing already created is
   deleted.
3. Upgrade takes the merchant to a platform checkout. Renewal, failed
   payment (7-day grace), downgrade and cancellation are handled without
   operator action.

### 6.6 Custom domain goes live on its own

1. Merchant adds a domain; the app shows the CNAME to add.
2. The platform registers the hostname with Cloudflare, polls verification
   and certificate status, and marks the domain live when both pass.
3. Removing the domain or leaving the plan that includes it deregisters it.

## 7. Functional requirements

Numbering continues v1 section 7.

### 7.13 Payments

- Payment providers sit behind one server-side adapter interface:
  `create_payment`, `verify_webhook`, `parse_event`, `refund`,
  `fetch_status`. v2 launches with **one** provider (see §12 Q1) plus COD.
- Each store connects its **own** provider account. Credentials are
  encrypted at rest with a key from the environment, never returned by the
  API, never logged, and scoped to the store.
- The order total sent to the provider is computed by the server; the
  provider amount and currency must equal the order's at webhook time or
  the event is rejected and logged.
- Webhooks: signature verified before any parsing side effect; every event
  stored once by provider event id (duplicate → 200, no second effect);
  processing is idempotent and order-state transitions are guarded
  (`awaiting_payment` → `pending`/`cancelled` only; added to the existing
  transition table in the orders code).
- A reconciliation job asks the provider for the status of any payment still
  unresolved 15 minutes after creation and applies the same transition.
- Stock is held when an order enters `awaiting_payment` and released on
  failure, expiry or cancellation (closes #38's remaining criterion).
- Refunds: full or partial, never more than captured minus already
  refunded; one idempotency key per refund request; state `pending` →
  `refunded` / `failed`.
- A store may enable COD, online payment or both, and may limit COD by
  shipping method (§7.14) or order total.
- The v1 manual advance payment remains for stores without a provider.

### 7.14 Shipping zones and methods

- A store has 0..n zones; a zone matches by country (ISO 3166-1), optional
  region list and optional city list. The most specific match wins
  (city > region > country); a tie is a configuration error shown to the
  merchant on save.
- A zone has 1..n methods: name, fee, optional free-over threshold,
  estimate text, `cod_allowed`.
- Optional pickup method with instructions; no address required for it.
- Checkout returns available methods for an address
  (`POST /stores/{slug}/shipping/quote`), and the order stores an immutable
  snapshot of zone name, method name, fee and estimate.
- A store with no zones keeps v1 behaviour (flat `shipping_fee`), so
  existing stores keep working after the migration.
- Checkout address gains structured `country`, `region`, `city`,
  `postal_code` fields; the v1 free-text address stays as the street line.

### 7.15 Promotions

- Discount codes are their own records: code (unique per store,
  case-insensitive), type (`percent`, `fixed`, `free_shipping`), value,
  minimum subtotal, start/end, total-use cap, per-buyer limit (by checkout
  email, normalized), active flag, optional product/category scope.
- The v1 store code is migrated into one code record; the old columns are
  dropped one release later.
- Redemptions are recorded per order; a cancelled unpaid order releases
  its redemption. The use cap is enforced under concurrency (same guarantee
  as stock: two buyers racing for the last use → one succeeds).
- The dashboard shows uses and discount given per code.

### 7.16 Plans, billing and limits

- Plans are data (name, monthly price, limits, feature flags), editable by
  the platform owner in the admin console. Launch set: **Free** and
  **Pro**; limits below are starting values.

  | | Free | Pro |
  |---|---|---|
  | Stores per account | 1 | 3 |
  | Published products | 50 | 2,000 |
  | Staff seats | 0 | 5 |
  | Online payments | no | yes |
  | Custom domain | no | yes |
  | Platform branding in footer | yes | no |

- Limits are enforced on the server at the write that would exceed them,
  with a 402 response carrying the limit name; reads are never blocked.
- A downgrade or lapse never deletes data: over-limit products stay but
  cannot be republished, the custom domain is detached after the grace
  period, online payment is turned off (COD stays).
- Platform billing is separate from merchant orders: its own tables, its
  own provider account, its own webhook endpoint.
- Subscription states: `trialing`, `active`, `past_due` (7-day grace),
  `cancelled`. Transitions come only from verified billing webhooks or the
  daily reconciliation job.
- Existing v1 stores are grandfathered on Pro limits for 90 days after v2
  launch, then move to the plan the owner chose.

### 7.17 Automatic custom domains

- Hostnames are registered through Cloudflare for SaaS custom hostnames;
  the worker polls status and updates the store. The API's allowed origins
  include verified custom domains without a redeploy.
- The v1 TXT ownership check stays as the first step.

### 7.18 Housekeeping carried from v1

- Scheduled retention: the worker applies each store's `retention_days`
  daily; the merchant can download a CSV of what will be deleted beforehand.
- Image URLs captured by CSV import are fetched by the worker, validated
  (type, size, no private IP ranges) and stored in R2.
- Calls: either provision TURN with short-lived credentials, or keep the
  beta label (see §12 Q4).

### 7.19 COD risk controls

- Per store only (no cross-store buyer data): the merchant sees how many
  earlier orders from the same phone number were refused or cancelled at
  that store, and can require online payment or an advance for flagged
  numbers.
- The number is shown only to that store's staff and follows the store's
  retention period.
- The "refused" count is the `returned_to_origin` order status (shipped orders
  the courier brought back), tracked separately from `cancelled`.

## 8. UX requirements

- Checkout shows each shipping method's fee and estimate, the discount, and
  the payment choice before submission; "Pay now" states that the shopper
  leaves the site to pay.
- The order page handles "payment processing", "payment failed — retry"
  and "hold expired" without implying the order is placed.
- Settings gain **Payments**, **Shipping** and **Promotions** sections; each
  has an empty state that explains the v1 fallback in force.
- Limit and upgrade messages name the limit and current usage.
- 375 px and keyboard-only checks from the v1 release checklist extend to
  every new screen.

## 9. Data model additions

- `PaymentAccount` — store, provider, encrypted credentials, mode
  (test/live), enabled.
- `Payment` — order, provider, provider payment id, amount, currency,
  status, expires_at.
- `PaymentEvent` — provider, provider event id (unique), type, received_at,
  processed_at; the payload is not stored beyond the fields used.
- `Refund` — payment, amount, idempotency key (unique), provider refund id,
  status, reason.
- `ShippingZone`, `ShippingZoneRule` (country/region/city), `ShippingMethod`.
- `DiscountCode`, `DiscountRedemption`.
- `Plan`, `Subscription`, `BillingEvent`.
- `CustomHostname` — store, hostname, Cloudflare id, verification and SSL
  status.
- `Order` gains: structured address fields, shipping snapshot columns,
  `discount_code_id`, and status value `awaiting_payment`.

## 10. Architecture changes

- `api/main.py` is split into routers by area (auth, stores, catalog,
  checkout/orders, payments, shipping, promotions, messaging, admin) before
  the new areas land, with no behaviour change in that step.
- New `api/payments/` package: the adapter interface, one provider module,
  and a fake provider used by tests and local development.
- The email worker becomes the general worker: payment reconciliation, hold
  expiry, subscription reconciliation, hostname polling, image import,
  scheduled retention. Still one process, one timer per job.
- New secrets: `PAYMENT_CREDENTIALS_KEY`, platform billing provider keys,
  Cloudflare API token and zone id. Production startup refuses to run if
  payments are enabled without `PAYMENT_CREDENTIALS_KEY`.

## 11. Risks

| Risk | Mitigation |
|---|---|
| Money bugs: double capture, lost webhook, wrong amount | Webhook dedupe table, amount/currency check, reconciliation job, provider test mode in staging, fake-provider tests for every transition |
| Credential leak | Encrypted at rest, write-only API fields, redacted logging (v1 logging rules apply) |
| Provider not available in the target market | Q1 decided before M2 starts; adapter keeps a second provider cheap |
| Holds lock stock on abandoned payments | 30-minute default expiry, released by the worker |
| Plans upset v1 merchants | 90-day grandfathering; limits never delete data |
| `main.py` split causes regressions | Pure move, full suite on SQLite and PostgreSQL before and after, no logic edits in the same commit |
| Shipping zone rules confuse merchants | Tie detection on save, a "test an address" box in settings |

## 12. Open questions for the owner

1. **Payment provider and market.** Which provider first? Stripe covers USD
   stores but does not onboard Pakistani merchants; a PKR provider
   (e.g. Safepay, PayFast, JazzCash/Easypaisa aggregators) covers PKR.
   Default: pick the one matching where the first paying merchants are.
2. **Platform billing in v2 or v2.1?** Billing needs its own provider
   account and recurring charges, which some PKR providers do not offer.
   Default: ship limits and plans in v2, charge by manual invoice until a
   recurring provider is chosen.
3. **Plan prices and limits** — the table in §7.16 is a starting point.
4. **Calls:** fund TURN (a few dollars a month at low volume) or keep beta?
   Default: keep beta; revisit if v1 data shows calls are used.
5. **Courier integration** (booking and tracking sync with one courier) —
   in v2 or v3? Default: v3; v2 keeps manual courier + tracking number.
