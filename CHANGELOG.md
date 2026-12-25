# Changelog

Notable changes per release. This project follows [Semantic Versioning](https://semver.org).

## Unreleased

### Fixed

- Merchants get a notification when a customer writes (one until they read it), instead of one for their own replies.
- Signed-in shoppers can use their order conversation, and long conversations show the newest messages, not the oldest.
- Suspended stores no longer have working chats, share pages, sitemap entries or bag reminders, and a refused
  suspension no longer signs the account out.
- Claiming a custom domain keeps a verified domain verified, answers 422 to a bad body, and an unverified claim by
  another store no longer blocks the owner.
- Saving settings leaves fields that were not sent alone, and saving a hidden product in the dashboard keeps it hidden.
- Inviting a team member again, long product and option names at checkout, blank or swapped option SKUs, and malformed
  or non-ASCII image links no longer fail with a server error or endless retries. CSV prices with more than two
  decimals are refused.
- Login, registration and order-lookup limits count a whole IPv6 /64 as one client.
- Calls: the camera and microphone stop when a call is closed during the permission prompt, a failed join can be
  retried, recording consent is asked again on every call, and early connection candidates are kept.
- Storefront: options that are no longer sold can be removed from the bag, damaged saved bags no longer stop the shop
  from loading, and the bag stops at the 50 per item the API accepts.
- The service worker no longer stores page addresses with reset or verification tokens.
- Checkout, restocking and product edits lock stock in one order, so orders that share products no longer risk a
  deadlock, and a stock edit made during a checkout is logged against the right numbers.
- Retrying a checkout with a changed bag or address is refused with a message that the first order was received; it used
  to answer as if the changed order had been placed.
- Sales analytics leave refunded returns out of daily sales and top products, and report `refunded_sales` and `net_sales`.
- The dashboard notices new messages and incoming calls from every chat, on any page, not only the chat that is open.
- The password reset page works under the deployed content security policy, which blocked its inline script. Reset and
  verification tokens now travel in the URL fragment, which is not sent to servers; links already mailed keep working.
- The admin console asks for the operator's password in a masked field.
- "Add a product" opened as "Edit product" with no category chosen, so a new product could not be saved until one was
  picked. The price label no longer breaks over two lines.

### Performance and operations

- `/health` reports whether the background worker is alive (`worker`: `ok`, `stale` or `unknown`), and the platform
  console shows when it was last seen, how many emails wait and the age of the oldest.
- `LOG_FORMAT=json` writes logs as JSON lines. `SENTRY_DSN` turns on error reports that carry no buyer data. uvicorn's
  request line, which printed query strings, is off.
- The orders CSV is streamed 500 orders at a time instead of being built in memory.
- Icon-only buttons have names for screen readers.
- CI also checks formatting, test coverage and button names, and runs the main shopper and merchant flows in a real
  browser (`e2e/`).
- Load test with budgets: `scripts/load_test.py` and `docs/PERFORMANCE.md`.
- The production runbook has tested steps for restoring the database and for rolling back a release that added a
  migration.
- SQLAlchemy 2.1, plus updates of the other dependencies.
- Run `alembic upgrade head`: it adds `orders.idempotency_fingerprint` and the `media_cleanup` table.
- The worker deletes product images from storage a day after they are replaced, removed or uploaded without being used.
  Images left unused before this release are not found, because the bucket itself is never listed.
- The merchant conversation list uses a fixed number of queries instead of two per chat.
- `POST /stores/{slug}/carts/restore` is rate limited to 30 attempts per 15 minutes per client IP (IPv6 grouped by /64);
  over the limit it returns 429 with `Retry-After`.
- Composite indexes on `orders` for buyer history, order lookup and the COD risk counts
  (`(store_id, buyer_email)` and `(store_id, buyer_phone, status)`), so those queries no longer
  scan every order of a store. Needs `alembic upgrade head`.
- The API logs one completion line per request (method, route template, status, milliseconds,
  request id; never the query string), the frontend build limits `connect-src` to the API and
  R2 origins and versions the service-worker cache per build, and CI gains a smoke job.

### Shipping and promotions (v2 M1)

- Shipping zones by country, province or city (the most specific match wins; overlaps are
  refused on save), each with delivery methods: fee, free-over threshold, estimate and
  whether cash on delivery is allowed. Optional store pickup needs no address. Checkout
  asks for a method once a store has any and keeps a snapshot of it on the order. Stores
  without zones keep the flat delivery fee, unchanged.
- Discount codes are now their own records, managed under Settings → Promotions: percent,
  amount or free delivery, with a minimum spend, dates, a total-use cap, a per-buyer limit
  and a category scope. Each v1 store code is carried over. Cancelling an unpaid order gives
  its use back.
- The order list shows how many orders from the same phone were refused by the courier or
  cancelled at your shop. You can ask those numbers for your advance payment.
- Each order in the dashboard now shows where to ship it: the delivery address with its
  city, province, postal code and country. Before, the address was only in the CSV export.

### Data retention

- The hourly worker sweep now deletes expired sign-in sessions and one-time tokens a day
  after they expire. Before, they were kept forever, and order-history links kept the
  buyer's email. It also deletes sent and failed outbox emails, with their recipient and
  body, once they are 90 days old. Pending emails are never purged.
- A store's retention period is now applied automatically once a day by the background
  worker. Before, nothing was deleted until someone called the retention endpoint.
  **Upgrade note:** a store that already has a retention period saved starts losing
  messages, audit entries and analytics events older than that period as soon as the new
  worker starts. Check `select slug, retention_days from stores where retention_days > 0`
  before deploying. Suspended stores, and stores whose owner is suspended, are skipped.
- Settings → Data retention has a "Download what would be deleted (CSV)" button. It uses
  the number in the box, so a period can be checked before it is saved, and it covers the
  next day's deletions. Messages and audit entries are listed one per line; anonymous
  analytics events are counted per day.
- A file attached to a deleted message is removed from storage as well, unless a message
  that is kept uses the same file. If storage cannot be reached, the messages are still
  deleted and the file is left in place.
- A conversation is deleted, with the buyer's name and email it holds, once it is older than
  the period and has no message inside it. The preview lists it on a `conversation` line.
  `POST /retention/apply` also returns `deleted_conversations`.
- Not covered: orders are never deleted.

### Product images from import links

- Image links in a product CSV import are now downloaded by the background worker and
  become the product photo. Before, they were only recorded and the photo had to be
  uploaded by hand. Links to private or internal addresses, other ports or schemes, files
  over 2 MB and anything that is not a JPEG, PNG or WebP are refused; the reason shows in
  the product editor. Editing a product keeps its link; changing the link retries it.
  Needs migration `20261003imageimport`.

### Bag reminders

- A store can turn abandoned-cart reminder emails off under Settings → Bag reminders.
  Off hides the reminder box at checkout, stops reminders, and deletes the bags and
  queued reminder emails already saved for that store. On by default, so existing stores
  are unchanged. Needs migration `20261004cartreminders`.
- A store can write the opening message of its reminder email (up to 500 characters)
  under Settings → Bag reminders. The item list, prices note, shop link and unsubscribe
  link are always added below it. Empty keeps the standard text. Needs migration
  `20261005cartremindermsg`.
- The reminder email's shop link now brings the bag back on any device, not only in the
  browser that saved it. The link stops working once the bag is ordered, unsubscribed or
  purged after 30 days. Bags reminded before this release keep the plain shop link. Needs
  migration `20261006cartrecovery`.

### Fixed

- Checkout no longer drops keyboard focus when delivery options load after you tab on from
  the address. In Settings, deleting a shipping zone or discount code, or turning off pickup,
  keeps focus in that panel, and each Edit and Delete button names its zone or code for
  screen readers.
- Store settings no longer scroll sideways on a phone (the product feed URL now wraps).
- A newline in a store name no longer stops every email with the name in its subject
  (order notifications, confirmation and password-reset mail). Store and product names are
  saved as one line, including CSV-imported names. Every address the app sends mail to, now
  including the checkout buyer email, must be a single address, so a "," or ";" can no longer add
  recipients (#61).

### Merchant

- A shipped order can be marked "Returned by courier" (`returned_to_origin`) by the owner
  or a manager. It is terminal, puts the stock back once (inventory ledger reason `rto`),
  cancels a pending payment and freezes the payment status (a received advance is left as
  is), notifies the merchant in-app with no buyer email, and is not a sale, so it cannot be
  returned or reviewed.
- Dashboard analytics add a returned-by-courier count and rate, returned / (completed +
  returned).

## 1.0.0 — unreleased

First release. The version is drafted here before the tag; tagging and deploying are the
owner's steps (see `docs/RELEASE_CHECKLIST.md`).

### Merchant

- Registration, sign-in, 30-day revocable sessions, email verification, and emailed
  one-time password reset.
- Multiple shops per account, with store team members by email in owner, manager,
  fulfillment and support roles.
- Per-shop catalog with merchant-defined categories, per-option SKU/price/stock, and
  product photos uploaded straight to Cloudflare R2 through a short-lived signed URL.
- Orders view with status updates, a courier and tracking number per order, in-app
  notifications, and low-stock alerts by notification and email, at a store-wide level
  that each product can override.
- An inventory ledger recording every stock change (create, edit, order, cancel, return,
  import) with who made it and the resulting quantity.
- Validated CSV catalog import and product/order CSV export.
- Store profile, template and colour themes, editable search metadata, custom domains
  claimed by a DNS TXT challenge, a sitemap, and a Meta/Google product feed CSV.
- Dashboard analytics: completed sales and order totals, daily sales, top products,
  most-viewed products, and a shopper funnel with bag-to-order and checkout completion
  rates, counting orders from order records rather than browser events.
- Audit entries for sensitive changes, and a per-store retention period for messages,
  audit logs and analytics events.

### Storefront and buyers

- Public shop pages with server-side search, category, in-stock, price-range and option
  filters, newest/name/price sorting (both directions on price, ordered by the lowest
  price a product can be bought at, so variant prices are respected), and keyset or offset
  paging, with the filter state kept in the URL. Product cards, the share page's Open
  Graph and JSON-LD offer, and the sort all quote that same lowest buyable price, shown as
  "from X" when the variants differ.
- Cash-on-delivery checkout in USD or PKR with product options, delivery fees, tax rates
  and discount codes, all totals computed on the server. Advance prepayment (bank
  transfer, Raast or wallet) is built but off in 1.0.0; `ADVANCE_PAYMENTS_ENABLED=1`
  turns it back on once payments (#7) land.
- Orders start unconfirmed; merchants confirm or reject them, and a store can auto-cancel
  and restock orders left unconfirmed.
- Order tracking by order number, email and phone; an emailed link listing all orders at
  that shop; buyer cancellation of an unconfirmed, unpaid order with stock restored.
- Returns inside a store-published return window, with approve/reject, an optional
  restock, and a refund state tracked apart from the order. Off in 1.0: the code ships
  but stays dormant until `RETURNS_ENABLED` is set.
- Optional buyer accounts per shop: password sign-in, persistent order history, saved
  delivery addresses that prefill checkout, guest orders claimed after email
  confirmation, and a wishlist that merges from the browser at sign-in.
- Verified product reviews from completed orders, with a rating, optional headline,
  approve/reject moderation, a storefront rating summary, and a merchant reply beside the
  review.
- Order-verified private conversations with the shop, plus WebRTC audio/video calls with
  consent-gated local recording.
- Consent-based abandoned-cart email reminders, one per bag, with an unsubscribe link
  that applies across every Marketday shop.
- Shareable product links with Open Graph and Product/Offer JSON-LD for crawlers.
- Anonymous storefront analytics keyed only to a per-tab UUID, with a per-store off
  switch.

### Platform and operations

- Transactional email through a database outbox, with a worker that retries temporary
  SMTP errors, runs the unconfirmed-order and abandoned-cart sweeps, and purges stale
  analytics, rate-limit and call-signalling rows hourly.
- Platform admin, support and abuse console at `admin.html` with re-authenticated
  suspensions and its own audit trail, granted only by `PLATFORM_ADMIN_EMAILS`.
- Rate limits on sign-in, registration, password reset, checkout, discount codes, order
  lookup and analytics ingestion, storing only one-day HMAC digests of emails and IPs.
- Production startup refuses to run without `ENVIRONMENT`, a strong
  `MEDIA_SIGNING_KEY`, HTTPS `ALLOWED_ORIGINS` and an `https://` `PUBLIC_APP_URL`;
  `/health` reports the running version.
- stdlib logging to stdout (`LOG_LEVEL`) carrying no buyer data and no exception message;
  every request gets an `X-Request-Id` that unhandled 500s are traced by.
- Security headers, no-store on private resources, tenant scoping on every merchant and
  customer route, Cloudflare Pages frontend build, Render Blueprint, and CI running the
  tests on SQLite and PostgreSQL plus lint, a migration round trip and `pip-audit`.
- `api/requirements.lock`, which Render installs, is regenerated from `requirements.txt`
  (it had fallen behind: uvicorn 0.34, alembic 1.15, psycopg 3.2, boto3 1.38). CI now
  fails when the two disagree and tests against the locked versions. SQLAlchemy 2.0.54
  runs on Python 3.12 through 3.14.

### Known limits

- No online payments: checkout is cash on delivery.
- Returns are off platform-wide (`RETURNS_ENABLED` unset); saved return windows and
  policies are kept for when they are turned on.
- Calls are labelled beta: there is no TURN service, so they may fail on restrictive
  networks; calls and messages need both parties online.
- Retention deletion runs only when the store's retention action is called, and there is
  no export before delete.
- Custom domains and DNS are not provisioned automatically; images referenced by URL in a
  CSV import are recorded, not downloaded.
- Analytics count completed orders as sales; they are not settlement or payout reports.
- Transactional email depends on SMTP credentials and a running worker; delivery is
  retried eight times, then marked failed for operator follow-up.
- Google AdSense is not enabled.

Full detail is in `README.md` under "Current features" and "Known limits and next work".
