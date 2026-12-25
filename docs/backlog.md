# Backlog

Source of truth is the GitHub issues list (priority in the title). This file is the
ordered queue autonomous sessions pull from — one item per run, top first.

- [x] #37 [P0] Add buyer accounts, order history, and saved checkout details
- [x] #45 [P1] Add platform admin, support, and abuse-management console
- [x] #40 [P1] Add verified product ratings and reviews with moderation
- [x] #41 [P1] Add wishlists and saved products
- [x] #42 [P1] Scale catalog discovery with search, sorting, filtering, and pagination
- [x] #43 [P1] Add storefront conversion funnel analytics
- [x] #39 [P1] Add order cancellation, returns, and refund workflow (provider refunds still wait on #7)

v1.0.0 release (plan: `docs/IMPLEMENTATION_PLAN.md`; acceptance criteria in each issue):

- [x] #50 [P0] v1: require HTTPS PUBLIC_APP_URL in production and report version in /health
- [x] #51 [P0] v1: log unhandled errors, orders and email failures without PII
- [x] #52 [P0] v1: pre-release verification, code review and security audit of unverified commits (PostgreSQL job run locally on postgres:16 in Docker, 2026-09-27: round trip and 283 tests pass after a collation sort fix)
- [x] #53 [P1] v1: purge old storefront events and stale rate-limit and call rows
- [x] #54 [P1] v1: sync docs, release checklist and changelog for 1.0.0 (issue comments still unposted — needs the owner)
- [x] #55 [P2] Sort catalog by the lowest buyable price, including variants
- [x] #60 [P1] Sync requirements.lock with requirements.txt and guard drift in CI
- [x] #61 [P1] Newline in store name breaks email subjects
- [x] Advance prepayment switched off behind `ADVANCE_PAYMENTS_ENABLED` for 1.0

v2 M0, foundation, release 1.1 (plan: `docs/PLAN-v2.md`; spec: `docs/PRD-v2.md`):

- [x] #57 [P1] v2 M0: split api/main.py into routers by area
- [x] #58 [P2] v2 M0: call the email worker the background worker in docs and Render
- [x] #59 [P1] v2 M0: structured checkout address fields on orders and saved addresses
- [x] Record COD parcels returned by the courier (`returned_to_origin`)

v2 M1, shipping and promotions, release 1.2 (branch `feat/v2-m1-shipping-promotions`, not merged):

- [x] Plan items 4-6: shipping zones, rules and methods, quote endpoint, method at checkout, pickup, `cod_allowed`
- [x] Plan item 7: Shipping settings UI and checkout method picker
- [x] Plan items 8-9: `DiscountCode`/`DiscountRedemption`, v1 code migrated, validation with the cap under a row lock
- [x] Plan item 10: Promotions UI with uses and discount given
- [x] Plan item 11: COD risk counts per phone per store; flagged numbers pay the advance (the online half waits on M2)
- [x] M1 exit: PostgreSQL run (321 passed, none skipped, cap-race test included; migration round trip clean on postgres:16, 2026-09-30) and a keyboard-only pass (branch `feat/v2-m1-exit`)
- [ ] Next release: drop `stores.discount_code`/`discount_percent`

v2 M4, operator toil, release 2.2 (taken early: these items need no owner answer or credentials):

- [x] Plan item 24: scheduled retention in the worker, with a pre-delete CSV download (branch `feat/v2-retention-schedule`, not merged)
- [x] Plan item 25: worker imports captured image URLs into storage (type, size, SSRF guard) (on `main`, 2026-10-03; see progress log)
- [x] Delete a message's attachment from storage when retention deletes the message (found in item 24) — reviewed and merged into `main` from `feat/retention-attachments` (e324e02), 2026-10-04; see progress log
- [x] Retention leaves emptied conversations behind with the buyer's name and email (found in item 24) — reviewed and merged into `main` from `feat/retention-conversations` (dca61b2), 2026-10-04; see progress log

v2 M0 follow-ups (found in #59):

- [x] (done 2026-10-03, on `main`; see progress log) Show the delivery address on the merchant dashboard's order row. The orders API already returns `address` and the structured parts; `app.js` never rendered them, so merchants had to export the CSV to see where to ship.
- [x] (done 2026-10-03, on `main`; see progress log) Checkout prefill keeps the saved city/region/postal code/country when the buyer rewrites the address text, so the parts can disagree with the text.
- [ ] Orders keep `delivery_address` and its parts forever; no retention path anonymises old orders (needs an owner decision on how long, since orders are "never deleted").

#46 [P2] abandoned-cart recovery, open criteria (most of #46 shipped in v1; see the issue's 2026-09-30 status comment):

- [x] (done 2026-10-04, on `main`; see progress log) Per-store on/off switch for reminder emails (`stores.cart_reminders_enabled`, migration `20261004cartreminders`)
- [x] (done 2026-10-05, on `main`; see progress log) Per-store reminder template settings: the store writes the email's opening message (`stores.cart_reminder_message`, migration `20261005cartremindermsg`)
- [x] (done 2026-10-06, on `main`; see progress log) Signed recovery link that restores the bag on another device (`abandoned_carts.recovery_token_hash`, migration `20261006cartrecovery`, `POST /stores/{slug}/carts/restore`)

Improvement plan (audit 2026-10-06; none of these needs an owner answer or credentials; top first):

- [x] (done 2026-10-06, on `main`; see progress log) [P1] Worker purges expired auth rows and old email. `purge_stale_rows` (`api/email_worker.py`) covers only events, auth/lookup attempts and call signals. Expired `LoginSession`, `EmailVerificationToken` and `CustomerToken` rows are never deleted. Neither are sent/failed non-reminder `EmailOutbox` rows, which hold buyer emails and bodies (only `cart-reminder:%` rows are purged). Add cutoffs and a test in `tests/test_retention.py`. Size M.
  - Done: add every expiring token table to the hourly `purge_stale_rows` sweep. That is the three named above plus `PasswordResetToken` and `OrderHistoryToken`, which the audit missed; the latter stores the buyer's email. Each row is deleted a day after `expires_at` (`TOKEN_GRACE`), whether or not it was used, because an expired row is refused anyway. Also delete `sent`/`failed` outbox rows older than 90 days (`EMAIL_RETENTION`). `pending` rows are never touched. The 90 days leave the weekly failed-row check in the runbook plenty of slack. `event_key` is not a send-once guard: `queue_email` only inserts, and the readers are 1-minute resend throttles and the cart-reminder check, whose rows already go after 30 days. Test: an expired row and a live row per table, plus old and new outbox rows in each status.
- [x] (done 2026-10-24; see progress log) [P2] Composite indexes on `orders`: `(store_id, buyer_email)` for history, lookup and customer pages, and `(store_id, buyer_phone, status)` for `cod_risk_counts`. Today both scan every order of the store. Needs a migration. Size S.
- [x] #73 [P2] Rate-limit `POST /stores/{slug}/carts/restore` with a `cart-restore-ip` scope, like its siblings. This is defence in depth, since a 256-bit token cannot be guessed. Size S.
- [x] [P2] Stream the orders CSV export (keyset or `yield_per` chunks) instead of loading every order with its items into memory. `tests/test_api.py` already asserts the export is complete. Size M.
- [ ] [P2] Accessible names on icon-only buttons: the `×` closers in `store.html` (`#checkout-close`, `#customer-chat-close`, `#account-close`) and `index.html` (the product dialog), and the call controls that have only a `title`. Size S.

M2 and M3 wait on owner answers in PRD-v2 §12: payment provider (Q1) before M2, billing (Q2/Q3) before M3.
M4 items 23 (custom hostnames) and 26 (TURN) need Cloudflare API credentials, a staging domain and PRD Q4.

Blocked / deferred:

- Skipped by the owner for now: GitHub Actions (billing) and payments (#7). Advance
  prepayment is switched off behind `ADVANCE_PAYMENTS_ENABLED`; checkout is cash on
  delivery only. Work that waits on #7 (#38 payment holds, #39 gateway refunds) is out
  of scope, not a v1 blocker.
- #56 [P0] v1 owner steps — needs the owner, not an autonomous run. Decided 2026-09-27:
  returns are off in v1 (`RETURNS_ENABLED` unset) and calls ship as beta on STUN only;
  both are done. All branches are merged into `main` (2026-09-28). `main` now also holds
  v2 M0, so tag `v1.0.0` at `12dc611` (v1 plus the #60/#61/advance-off fixes, before the
  v2 merge). Still open: push `main` (Actions billing left aside; run the local gates
  before each push); staging deploy and soak; backup restore rehearsal; tag and deploy.
- #38 [P0] Inventory reservation — remaining work (payment holds) waits on #7 payments.
  The per-product low-stock threshold is merged into `release/v1.0.0`.
- #39 provider refunds — cancellation, returns and a hand-recorded refund state shipped; calling a
  gateway's refund through the payment adapter still waits on #7 payments.
