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
- [x] #52 [P0] v1: pre-release verification, code review and security audit of unverified commits (PostgreSQL job still unrun: no local server)
- [x] #53 [P1] v1: purge old storefront events and stale rate-limit and call rows
- [x] #54 [P1] v1: sync docs, release checklist and changelog for 1.0.0 (issue comments still unposted — needs the owner)
- [ ] #55 [P2] Sort catalog by the lowest buyable price, including variants

Blocked / deferred:

- Skipped by the owner for now: GitHub Actions (billing) and payments (#7). Advance
  prepayment is switched off behind `ADVANCE_PAYMENTS_ENABLED`; checkout is cash on
  delivery only. Work that waits on #7 (#38 payment holds, #39 gateway refunds) is out
  of scope, not a v1 blocker.
- #56 [P0] v1 owner steps — needs the owner, not an autonomous run (GitHub Actions
  skipped for now); decide whether v1 includes returns (#39) and whether calls
  ship with TURN, as beta, or hidden; staging deploy and soak; backup restore
  rehearsal; tag `v1.0.0` and deploy.
- #38 [P0] Inventory reservation — remaining work (payment holds) waits on #7 payments.
  A per-product low-stock threshold is in flight on `feat/product-low-stock-threshold`.
- #39 provider refunds — cancellation, returns and a hand-recorded refund state shipped; calling a
  gateway's refund through the payment adapter still waits on #7 payments.
