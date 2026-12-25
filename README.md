# Marketday Storefront

A multi-store ecommerce MVP. It now has a merchant account flow, persistent tenant-scoped catalog, public storefronts, and cash-on-delivery orders. The dashboard frontend is static and deploys to Cloudflare Pages; the FastAPI service and PostgreSQL database deploy to Render.

## Try it locally

Requirements: Python 3.12+, Node.js (for JavaScript syntax checks), and a modern browser.

Terminal 1, from the repository root:

```bash
cd api
python -m venv .venv
# Windows: .venv\\Scripts\\activate
source .venv/bin/activate
pip install -r requirements.lock
alembic upgrade head
uvicorn main:app --reload
```

Terminal 2, from the repository root:

```bash
MARKETDAY_API_URL=http://127.0.0.1:8000 python scripts/build_frontend.py
python -m http.server 8788 --directory dist
```

Open `http://localhost:8788`. Create an account, create a shop, add a product, open its public storefront, and place a test cash-on-delivery order. The API uses a local SQLite database by default. Set `DATABASE_URL` to PostgreSQL to use the deployment database locally.

Run checks from the repository root:

```bash
cd api && pip install -r requirements.lock -r requirements-dev.txt && pytest -q
cd .. && for f in app.js store.js sw.js admin.js config.js; do node --check "$f"; done && python scripts/build_frontend.py
```

Render installs `api/requirements.lock`, and CI fails when it no longer matches `api/requirements.txt`. After changing a pin in `requirements.txt` (including Dependabot bumps), regenerate the lock from `api/` and commit both:

```bash
uv pip compile requirements.txt --universal --python-version 3.12 --no-header --no-annotate -o requirements.lock
```

### Browser tests

Three flows run in Chromium against a new local SQLite database and a fresh frontend build: a buyer orders and tracks, a merchant opens a shop and handles an order, and a buyer cancels. Ports 8000 and 8788 must be free, and the API's Python packages must be on the active environment.

```bash
cd e2e && npm ci && npx playwright install chromium && npm test
```

When a test fails, `e2e/test-results` holds its screenshot and trace (`npx playwright show-trace <trace.zip>`). CI uploads the same files as `browser-test-report`.

## Current features

- Merchant registration, sign-in, 30-day revocable sessions, email-based one-time password reset, email verification, shop creation, and multiple shops per account.
- Store team members by email with owner/manager/fulfillment/support roles, managed by the owner from the Team section in Store settings.
- Per-shop catalog management, create/edit/remove products, merchant-defined categories, per-option SKU/price/stock, webcam/file photo capture, and previews.
- Public shop page with server-side catalog search, category, in-stock, price-range (`min_price`/`max_price`, matching the base price or any variant price) and option filters, sorting (newest, name, price low-to-high, price high-to-low; price orders on the lowest price the product can be bought at, which is the cheapest variant once it has variants) and "Load more" paging through `GET /stores/{slug}/catalog` (filters are kept in the URL; `GET /stores/{slug}` no longer embeds products but does list the shop's `categories`, `options` and `price_range` for the filter controls). Paging is keyset (`before_id`) for the newest listing and offset for the sorted ones, `limit` 1–200 (default 50) and `offset` 0–5000. Indexes on `(store_id, published, id | price | category)` back those queries. Also a browser-persisted cart, a per-shop "Saved" list (up to 200 products, kept in this browser only; deleted or unpublished products drop out when the list is opened), and buyer order tracking by order number, email, and phone. From the tracking result a buyer can cancel (with an optional reason) an order the shop has not confirmed yet and nothing has been paid on; stock is restored and the merchant is notified. Later cancellations go through the shop. Buyers can also ask for an emailed link (valid 30 minutes, store-scoped) that lists all their orders at that shop; the request always gets the same response whether or not orders exist, and is rate limited per email and IP.
- Optional buyer accounts, per shop (`/stores/{slug}/customers/...`). Guest checkout and the emailed history link keep working unchanged; an account just adds a password sign-in, a persistent order list and saved delivery addresses that prefill checkout (one default, kept exactly one). The same email can hold an account at many shops, and a session token is meaningless at any shop but the one it was issued for. Past guest orders are claimed only once the buyer confirms their email address through a 24-hour link, since that is what proves control of the address the orders were placed with. A 30-minute password-reset link also confirms the address and revokes every open session; reset and sign-in requests are rate limited per shop, and neither reveals whether an email has an account. Verification and reset emails are kept out of the merchant's outbox so a live sign-in link can never be read or resent from the dashboard.
- Cash-on-delivery checkout with configured USD/PKR currency, product options, delivery fees, tax rates, and discount codes. The server validates the code and computes all totals from stored settings and product prices. Advance payments are switched off until online payments (#7) ship: checkout never asks for one and the dashboard hides the setting unless the API has `ADVANCE_PAYMENTS_ENABLED=1`. When on, merchants can ask for an advance (fixed amount or percent, optionally only above an order total) paid by bank transfer, Raast or wallet; the buyer sees the store's instructions after checkout and in the confirmation email, and the instructions are saved with each order. Only owners and managers can mark an advance received or an order paid; only the owner can correct a recorded payment. Every payment change and every change to the payment instructions is audited, and instruction changes also email the owner.
- Checkout and saved addresses take optional structured fields beside the free-text delivery address: city, province/state, postal code and a 2-letter ISO country code (upper-cased, format-checked only). They are shown in the merchant order list and the orders CSV, and are what future shipping zones will match on.
- Checkout requires a phone number, normalized on save. Cash-on-delivery orders start as "unconfirmed": merchants confirm or reject them (a WhatsApp link pre-fills the confirmation message), and stores can set an auto-cancel window that cancels and restocks orders left unconfirmed.
- Consent-based abandoned-cart email reminders: an opt-in checkbox at checkout saves the bag (products, options, quantities, no prices) for stores whose owner has verified their email; the worker sends at most one reminder, with then-current prices, 4 hours after the bag was last touched. Unticking, emptying the bag, clearing the email, or placing the order withdraws or cancels it; an unsubscribe link in the email stops reminders for that address at every Marketday shop. The email's shop link carries a random recovery token (only its hash is stored) that refills the bag in any browser until the bag is ordered or purged. A store can turn reminders off in its settings, which hides the checkbox and deletes the bags saved so far, and can write the email's opening message (the item list and unsubscribe link are always added).
- Merchant store profile/settings, order list and status updates, a courier name and tracking number per order (shown on the buyer's tracking page, in the orders CSV, and in later status emails; saving tracking alone sends no email), tenant-scoped in-app notifications, and low-stock alerts (notification + email) when an item's stock drops below its alert level (the store-wide level, or a per-product override set in the product editor). Every stock change (create, edit, order, cancel, rto, return, import) is logged with who made it and the resulting quantity; the product editor shows the latest 100 entries (`GET /stores/{slug}/products/{id}/inventory-log`). A shipped order can be marked "Returned by courier" by the owner or a manager (other roles get 403 and the button is hidden); it is terminal, restocks the order once, cancels a pending payment the same as a cancellation while leaving a received advance untouched and locked from further payment changes (refunding it is manual), sends no buyer email but raises an in-app merchant notification, and shows as "returned to the shop" on the buyer's tracking page; it is not counted as a sale and is excluded from returns and reviews. Checkout locks stock rows, and a PostgreSQL-only test forces two buyers to race for the last unit.
- Transactional order confirmation, merchant new-order, and customer status emails queued in a database outbox. A worker retries temporary SMTP errors with backoff; configure SMTP credentials to deliver them.
- Store template/color themes plus editable search title/description and canonical metadata on public storefronts. Each product has a shareable link (`store.html?slug=...&product=ID`) and a Share button; the button shares the API page `/stores/{slug}/products/{id}/share`, which carries Open Graph/Twitter preview tags and Product/Offer JSON-LD for crawlers that do not run JavaScript, then redirects people to the storefront. Set `API_PUBLIC_URL` and `PUBLIC_APP_URL` so these links point at the right hosts. The sitemap lists published product URLs.
- Merchant overview shows tenant-scoped completed sales and order totals, plus how many orders in the date range were returned by the courier and that count as a rate of completed-plus-returned orders; date-filtered analytics include daily sales, top products, most-viewed products, and a shopper funnel (store views, product views, searches, bag adds, checkout starts, orders) with bag-to-order and checkout completion rates. Funnel steps are counted independently, not per session; the order count comes from order records, not browser events, so a retried or duplicated `checkout_complete` beacon cannot inflate it. Merchants can import a validated CSV catalog and export products and orders.
- Storefront analytics are anonymous: the only identifier is a per-tab UUID the browser mints in `sessionStorage`, which is not linked to an account, an order, or an IP, and no search term, checkout field or message content is ever sent. Events are deleted by the store's retention period and, in any case, 180 days after they are recorded, and a merchant can switch collection off entirely in Store settings (the storefront then stops sending, and the API drops anything that still arrives).
- Buyers of completed orders can review the products in that order (proved by order number, email and phone, sharing the order-lookup rate limit), with a 1-5 rating, an optional headline and the review text. Reviews stay pending until someone with message permissions approves them; approved reviews show a rating summary, headline and text on the storefront under a display name the buyer can edit, and the product's average rating and review count also go into the share page's Product JSON-LD. Moderation is approve or reject only - a shop can never edit a buyer's words. It can add a public reply beside a review (`PUT /stores/{slug}/reviews/{id}/reply`, empty text removes it), which shows under the review on the storefront; approvals, rejections and replies are all audited.
- Returns (off in 1.0: dormant until the API has `RETURNS_ENABLED=1`; while off, return requests get 409, Store settings hides the Returns section, and saved windows are kept): a shop publishes a return window (`return_window_days`, 0 accepts none) and policy text in Store settings, both visible on the storefront. Inside that window a buyer of a completed order can request a return from the tracking result (`POST /stores/{slug}/orders/{number}/return`, proved by order number, email and phone, sharing the order-lookup rate limit) with a reason and optional notes, one request per order. Merchants work the requests in the Orders view (`GET /stores/{slug}/returns`, `PATCH /stores/{slug}/returns/{id}`): approve or reject with a note the buyer sees, and choose whether to put the items back in stock (logged in the inventory ledger as `return`). The refund is tracked apart from the order (`none` → `pending` → `refunded`) so the order's own status and payment status never change, and repeating a decision, a restock or a refund mark does nothing. The buyer is emailed at each step, the merchant gets a notification, and every step is audited. Provider-driven refunds wait on online payments; today the money is moved by hand.
- Customers can open order-verified private conversations; merchants can reply from the inbox. WebRTC call signaling is exchanged through short-lived, tenant-scoped API records.
- Merchants can claim custom domains using a DNS TXT challenge, verify ownership, and resolve the verified domain to its storefront. A sitemap endpoint lists public store URLs.
- A public product feed CSV (`/stores/{slug}/feeds/meta.csv`) lists published, photographed products for Meta Commerce Manager and Google Merchant Center scheduled feeds; Store settings shows the feed URL with a copy button.
- Sensitive merchant changes create tenant-scoped audit entries; API responses include security headers and private resources are marked no-store.
- Responsive layout, Cloudflare Pages frontend build, Render Blueprint, and CI checks.

## Deployment

### Render API and PostgreSQL

1. In Render, create a Blueprint from this repository and select `render.yaml`.
2. Render provisions the FastAPI web service and PostgreSQL database. Keep the generated database connection string private.
3. Set `PUBLIC_APP_URL` to the public frontend origin (an `https://` URL) on both the API and the background worker (Render service `marketday-email-worker`): it is the base for password-reset, share, abandoned-cart reminder and unsubscribe links, and in production both services refuse to start without it. Set `ALLOWED_ORIGINS` to the exact frontend origin, for example `https://your-pages-project.pages.dev`. Add your custom frontend domain as another comma-separated origin if you use one.
4. Configure `SMTP_HOST`, `SMTP_PORT`, `SMTP_USERNAME`, `SMTP_PASSWORD`, and `SMTP_FROM_EMAIL` on the API and background worker. Use SMTP credentials from a transactional email provider. Do not put these credentials in frontend settings.
5. Wait for the migration pre-deploy command to succeed, then verify `https://<api-service>.onrender.com/health` returns `{"status":"ok","database":"ready","version":"1.0.0"}` — check `version` to confirm which build is live. The email worker must be running for queued transactional mail to be sent. It also runs the unconfirmed-order auto-cancel sweep every 60 seconds, so auto-cancel does not happen without the worker.

### Cloudflare Pages frontend

1. Create a Pages project connected to this GitHub repository.
2. Set the build command to `python3 scripts/build_frontend.py` and the build output directory to `dist`.
3. Set the Pages environment variable `MARKETDAY_API_URL` to the public Render API origin, such as `https://<api-service>.onrender.com`.
4. Redeploy Pages, then test registration, shop creation, product photo, public browsing, checkout, and merchant order status.
5. Add a custom domain in Cloudflare Pages when ready. Update `ALLOWED_ORIGINS` in Render to match the exact Pages and custom domain origins.
6. After deployment, run `API_BASE_URL=https://<api>.onrender.com FRONTEND_URL=https://<site>.pages.dev python scripts/smoke_test.py`.

Cloudflare Pages supports a user-specified build command and output directory; Render Blueprints define Python services and databases. See [Cloudflare Pages build configuration](https://developers.cloudflare.com/pages/configuration/build-configuration/) and [Render Blueprint reference](https://render.com/docs/blueprint-spec).

## Product photos with Cloudflare R2

Product photos are resized to a JPEG in the browser and uploaded directly to Cloudflare R2 with a short-lived, server-signed URL. The API verifies the merchant owns the store, limits the declared image size to 2 MB, checks the stored object's size/type before accepting its key, and stores only that key in PostgreSQL. The bucket should allow public reads for product images; browser uploads remain private and signed.

1. Create an R2 bucket and an R2 API token restricted to that bucket with object read/write permissions. Keep the access key and secret in Render's environment only.
2. Set Render variables `R2_ACCOUNT_ID`, `R2_ACCESS_KEY_ID`, `R2_SECRET_ACCESS_KEY`, and `R2_BUCKET_NAME`.
3. Connect the bucket to a public custom domain and set `R2_PUBLIC_BASE_URL` to its HTTPS origin (for example `https://images.example.com`). Do not expose the S3 endpoint as the public image URL.
4. Configure the bucket CORS policy with the exact Cloudflare Pages/custom storefront origins, `PUT` as an allowed method, and `Content-Type` as an allowed header. Add both the Pages preview origin and production domain if both are used.
5. Set `API_PUBLIC_URL` to the public Render API origin and redeploy. `MEDIA_SIGNING_KEY` is generated by the Render blueprint.

The API issues ten-minute, single-object presigned PUT URLs. The browser must send the signed `Content-Type` header unchanged. Direct R2 uploads require the bucket CORS rule above. Local development does not need R2 credentials: the API issues equivalent temporary upload links and saves images under `.local-media/`; set `API_PUBLIC_URL` if the local frontend uses a different API origin. Do not rely on local media storage for deployment because it is ephemeral.

See [R2 presigned URLs](https://developers.cloudflare.com/r2/api/s3/presigned-urls/), [R2 CORS](https://developers.cloudflare.com/r2/buckets/cors/), and [R2 custom domains](https://developers.cloudflare.com/r2/buckets/public-buckets/).

## Known limits and next work

- Product photos use R2 when configured, with local filesystem storage for development. Existing base64 product photos are removed by the migration and must be uploaded again.
- Checkout currently supports cash on delivery only; online payment is not implemented. Tax and delivery are merchant-configured amounts; the platform does not determine legal tax obligations.
- Transactional email depends on SMTP configuration and a running worker. Failed delivery attempts are retried up to eight times; messages are then marked failed for operator follow-up.
- Abandoned-cart reminders only send for stores whose owner has verified their email, and only if the worker has `PUBLIC_APP_URL` set (or `ENVIRONMENT=development`); the sweep runs every 5 minutes. Bags idle past 48 hours are retired without an email; saved bags and their sent/failed reminder emails are purged after 30 days, and emailed unsubscribe links stop working after 365 days. Limits: 5 new saved bags per IP per day, 50 reminder emails per store owner per day across their stores, and one reminder per inbox per week across all shops (emails are canonicalised for gmail dots/+tags before this check).
- Store team members (owner, manager, fulfillment, support) are managed by the owner from the Team section in Store settings (hidden for staff). A member's role takes effect only once their email is verified; store owners keep access without verification. Verification links (48-hour expiry) are sent after sign-up/sign-in and must be confirmed while signed in to the account that requested them; a completed password reset also verifies the email.
- Customer messaging is currently tied to a verified order. Customers need the order number, checkout email, and phone number to start a conversation. The dashboard and storefront send text messages only. The API accepts an uploaded message attachment, but no UI offers it yet. Group conversations are not supported.
- Calls are labelled beta. They use browser WebRTC with STUN signaling and require both participants to remain online. A production TURN service is not configured, so users behind restrictive NAT/firewalls may fail to connect; setting `TURN_URLS`, `TURN_USERNAME` and `TURN_CREDENTIAL` adds one without a code change. Call recordings are opt-in, require an explicit request and confirmation from the other participant, and save only the local user's camera/microphone input to that device; recordings are not uploaded.
- Custom domains require the merchant to point the domain to the Cloudflare Pages project after DNS TXT ownership verification. Cloudflare Pages routing and TLS must be configured for the domain. The domain is not provisioned automatically.
- Analytics count completed orders as sales and are not payment-settlement or payout reports. CSV export is tenant-scoped; product imports support up to 500 products, including variants. Image URLs in an import are downloaded by the background worker: only http(s) on ports 80/443, never private, loopback or link-local addresses (checked on every redirect, connection pinned to the checked address), at most 2 MB, and only JPEG, PNG or WebP by file signature. A link that fails shows its reason in the product editor and the missing-images list, and is retried only after the link is changed.
- Configure production `ENVIRONMENT=production`, a strong generated `MEDIA_SIGNING_KEY`, and explicit HTTPS `ALLOWED_ORIGINS`. The API refuses production startup if those settings are missing or unsafe.
- The platform console (`admin.html`, API `/admin/*`) is for the platform operator, not merchants. Its role is granted only by the comma-separated `PLATFORM_ADMIN_EMAILS` environment variable on the API, so no database record or tenant role can grant it, and the account's email must be verified. Tenant users get 404 on every `/admin` route. Operators can search tenants/accounts/orders (buyer emails are masked), suspend or reactivate stores and accounts, work abuse reports filed at `POST /stores/{slug}/reports`, and read support diagnostics (failed and stuck emails, unverified domains, open reports). Suspending or reactivating requires the operator to re-enter their own password and, for a suspension, a reason that the affected merchant sees. A suspended store is frozen for shoppers and its own team, but still appears in the team's store list with the reason so they can appeal; suspending an account also deletes its sessions. Every admin request and change is written to an audit trail with a null `store_id`, readable at `/admin/audit-logs` and deliberately invisible in the tenant's own audit view.
- Sign-in, registration, password-reset and verification-email requests are rate limited (HTTP 429 with `Retry-After`). Failed sign-ins are limited per email and source IP, per IP, and with a looser per-email ceiling that a completed password reset clears. Public checkout is limited to 10 placed orders per hour per client IP (IPv6 grouped by /64), and invalid discount codes to 30 per hour per IP; a shopper blocked on codes can still check out without one. There is deliberately no store-wide order ceiling, so an attacker cannot lock a whole shop out. Cart-recovery restores are limited to 30 per 15 minutes per IP. Storefront analytics events over 60 per 10 minutes per session or 300 per IP are dropped silently. Only HMAC digests of emails and IPs are stored, for one day. On Render the client IP is read from `CF-Connecting-IP`, then the rightmost `X-Forwarded-For` entry; confirm after deploying that a spoofed `CF-Connecting-IP` request header is not honoured.
- CI runs the API tests and a migration upgrade/downgrade round trip against PostgreSQL as well as SQLite. Set `TEST_DATABASE_URL` to run the tests against PostgreSQL locally.
- Both services log to stdout with stdlib `logging` (`LOG_LEVEL`, default `INFO`); every request logs one completion line (method, route template, status, milliseconds, request id - never the query string). `LOG_FORMAT=json` writes JSON lines instead of text. Setting `SENTRY_DSN` on the API and the worker sends errors, without buyer data, to a Sentry-compatible service; it is off by default. `/health` also reports whether the background worker is alive; see the [runbook](docs/PRODUCTION_RUNBOOK.md#monitoring-and-alerts). Log lines deliberately carry no buyer data and no exception message, so an unhandled 500 is traced by matching the `X-Request-Id` the caller was given against the code location in the `ERROR` line.
- Store settings take a retention period in days for messages, audit logs and storefront analytics events (0 keeps records until the store is deleted). The background worker applies each store's period once a day (and at each worker start); `POST /stores/{slug}/retention/apply` runs it on demand. `GET /stores/{slug}/retention/preview.csv` lists what will be deleted over the next day (a snapshot: later runs delete later rows, so an archive needs a fresh download), and `?retention_days=N` previews a period before it is saved: messages and audit rows one per line, analytics events as a count per day and type. Suspended stores, and stores whose owner is suspended, are skipped. A deleted message's attachment is removed from storage too, unless a message that is kept points at the same file. A conversation older than the period with no message left in it is deleted too, with the buyer name and email it holds. Orders are not deleted. Independently of that setting, the email worker sweeps hourly and deletes storefront analytics events older than 180 days, rate-limit digests older than a day, call-signalling rows older than two hours, sign-in sessions and one-time tokens (merchant and customer sessions, password-reset, email-verification and order-history links) a day after they expire, and sent or failed outbox emails older than 90 days (pending ones are kept until delivered or given up).
- Google AdSense is not enabled. Add it only to eligible platform-owned pages after account approval and privacy setup. Keep it off storefronts by default and away from checkout/account/payment flows.

## Merchant data tools

Product imports use UTF-8 CSV with a header row containing `name`, `price`, and `inventory`; optional columns are `description`, `category`, `published`, `image_url`, and `variants` (entries separated by `;`, each `name|sku|price|inventory`, matching the product export). Files are limited to 1 MB and 500 rows. Invalid files are rejected before any product is created. Exports are available from the Products and Orders pages; order exports accept optional `start_date` and `end_date` query parameters in `YYYY-MM-DD` format. Spreadsheet formula prefixes are escaped in exported text fields. Merchant product and order lists return 50 rows per page (`limit` up to 200, cursor `before_id`); CSV exports always contain every row.

## Customer messages and calls

After checkout, choose **Message the shop** to create a private conversation. Keep the browser session open or use **Open my shop conversation** later from the same browser session. The merchant inbox is under **Messages**. Calls start from a selected conversation; the other participant must accept the call and grant device permissions. Recording asks both participants for consent and downloads the local media capture to the merchant's device.

For custom domains, enter the domain in Store settings and request a verification token. Add a TXT record named `_marketday-challenge` with that token, verify it, then connect the domain to the Cloudflare Pages project. The domain root redirects to the storefront route after verification. The API exposes `/sitemap.xml`; the Pages build proxies the frontend sitemap path to this endpoint. Store settings also shows the product feed URL (`/stores/{slug}/feeds/meta.csv`) for registering as a scheduled feed in Meta Commerce Manager or Google Merchant Center; changing the store slug changes this URL and any registered feed must be updated to match.

## Architecture

```text
Shopper / merchant browser
        │ HTTPS JSON API
        ▼
Cloudflare Pages static frontend ──► Render FastAPI service ──► Render PostgreSQL
```

The API applies tenant scoping on every merchant catalog/order operation. Public storefront reads expose published catalog data; checkout accepts product IDs and quantities only, then recalculates prices and stock on the server. The frontend never decides order totals.
