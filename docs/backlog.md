# Backlog

Source of truth is the GitHub issues list (priority in the title). This file is the
ordered queue autonomous sessions pull from — one item per run, top first.

- [x] #37 [P0] Add buyer accounts, order history, and saved checkout details
- [x] #45 [P1] Add platform admin, support, and abuse-management console
- [x] #40 [P1] Add verified product ratings and reviews with moderation
- [x] #41 [P1] Add wishlists and saved products
- [x] #42 [P1] Scale catalog discovery with search, sorting, filtering, and pagination
- [ ] #43 [P1] Add storefront conversion funnel analytics
- [ ] #39 [P1] Add order cancellation, returns, and refund workflow

Blocked / deferred:

- #38 [P0] Inventory reservation — remaining work (payment holds) waits on #7 payments.
  A per-product low-stock threshold is in flight on `feat/product-low-stock-threshold`.
- #39 refunds — the money half needs #7 payments; cancellation and returns can ship first.
