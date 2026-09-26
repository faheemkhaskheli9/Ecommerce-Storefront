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
cd api && pip install -r requirements.txt -r requirements-dev.txt && pytest -q
cd .. && node --check app.js && node --check store.js && python scripts/build_frontend.py
```

## Current features

- Merchant registration, sign-in, 30-day revocable sessions, email-based one-time password reset, shop creation, and multiple shops per account.
- Per-shop catalog management, create/edit/remove products, merchant-defined categories, per-option SKU/price/stock, webcam/file photo capture, and previews.
- Public shop page with catalog search, a browser-persisted cart, and buyer order tracking by order number, email, and phone.
- Cash-on-delivery checkout with configured USD/PKR currency, product options, delivery fees, tax rates, and discount codes. The server validates the code and computes all totals from stored settings and product prices.
- Consent-based abandoned-cart email reminders: an opt-in checkbox at checkout saves the bag (products, options, quantities, no prices) for stores whose owner has verified their email; the worker sends at most one reminder, with then-current prices, 4 hours after the bag was last touched. Unticking, emptying the bag, clearing the email, or placing the order withdraws or cancels it; an unsubscribe link in the email stops reminders for that address at every Marketday shop.
- Merchant store profile/settings, order list and status updates, tenant-scoped in-app notifications, and low-stock alerts (notification + email) when an item's stock drops below the store's alert level.
- Transactional order confirmation, merchant new-order, and customer status emails queued in a database outbox. A worker retries temporary SMTP errors with backoff; configure SMTP credentials to deliver them.
- Store template/color themes plus editable search title/description and canonical metadata on public storefronts.
- Merchant overview shows tenant-scoped completed sales and order totals; date-filtered analytics include daily sales and top products. Merchants can import a validated CSV catalog and export products and orders.
- Customers can open order-verified private conversations; merchants can reply from the inbox. WebRTC call signaling is exchanged through short-lived, tenant-scoped API records.
- Merchants can claim custom domains using a DNS TXT challenge, verify ownership, and resolve the verified domain to its storefront. A sitemap endpoint lists public store URLs.
- Sensitive merchant changes create tenant-scoped audit entries; API responses include security headers and private resources are marked no-store.
- Responsive layout, Cloudflare Pages frontend build, Render Blueprint, and CI checks.

## Deployment

### Render API and PostgreSQL

1. In Render, create a Blueprint from this repository and select `render.yaml`.
2. Render provisions the FastAPI web service and PostgreSQL database. Keep the generated database connection string private.
3. Set `PUBLIC_APP_URL` to the public frontend origin for password-reset links. Set `ALLOWED_ORIGINS` to the exact frontend origin, for example `https://your-pages-project.pages.dev`. Add your custom frontend domain as another comma-separated origin if you use one.
4. Set `PUBLIC_APP_URL` to the public frontend origin so password-reset links point to the deployed app. Configure `SMTP_HOST`, `SMTP_PORT`, `SMTP_USERNAME`, `SMTP_PASSWORD`, and `SMTP_FROM_EMAIL` on the API and email worker. Use SMTP credentials from a transactional email provider. Do not put these credentials in frontend settings. The email worker also needs `PUBLIC_APP_URL` for abandoned-cart reminder and unsubscribe links; the blueprint sets `ENVIRONMENT=production` on the worker, so without `PUBLIC_APP_URL` it skips the reminder sweep entirely.
5. Wait for the migration pre-deploy command to succeed, then verify `https://<api-service>.onrender.com/health` returns `{"status":"ok","database":"ready"}`. The email worker must be running for queued transactional mail to be sent.

### Cloudflare Pages frontend

1. Create a Pages project connected to this GitHub repository.
2. Set the build command to `python3 scripts/build_frontend.py` and the build output directory to `dist`.
3. Set the Pages environment variable `MARKETDAY_API_URL` to the public Render API origin, such as `https://<api-service>.onrender.com`.
4. Redeploy Pages, then test registration, shop creation, product photo, public browsing, checkout, and merchant order status.
5. Add a custom domain in Cloudflare Pages when ready. Update `ALLOWED_ORIGINS` in Render to match the exact Pages and custom domain origins.\n6. After deployment, run `API_BASE_URL=https://<api>.onrender.com FRONTEND_URL=https://<site>.pages.dev python scripts/smoke_test.py`.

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
- Team invites are matched by email, so a member role only takes effect once that account has verified its email. A verification link must be confirmed while signed in to the same account, and a completed password reset also counts as verification. Owners do not need to verify. Existing members who never verified lose access until they do.
- Customer messaging is currently tied to a verified order. Customers need the order number, checkout email, and phone number to start a conversation. Messages are text only; photo attachments and group conversations are not supported.
- Calls use browser WebRTC with STUN signaling and require both participants to remain online. A production TURN service is not configured, so users behind restrictive NAT/firewalls may fail to connect. Call recordings are opt-in, require an explicit request and confirmation from the other participant, and save only the local user's camera/microphone input to that device; recordings are not uploaded.
- Custom domains require the merchant to point the domain to the Cloudflare Pages project after DNS TXT ownership verification. Cloudflare Pages routing and TLS must be configured for the domain. The domain is not provisioned automatically.
- Analytics count completed orders as sales and are not payment-settlement or payout reports. CSV export is tenant-scoped; product imports support up to 500 products and do not import images or variants.
- Configure production `ENVIRONMENT=production`, a strong generated `MEDIA_SIGNING_KEY`, and explicit HTTPS `ALLOWED_ORIGINS`. The API refuses production startup if those settings are missing or unsafe.
- Sign-in, registration, password-reset and verification-email requests are rate limited (HTTP 429 with `Retry-After`). Failed sign-ins are limited per email and source IP, per IP, and with a looser per-email ceiling that a completed password reset clears. Only HMAC digests of emails and IPs are stored, for one day. On Render the client IP is read from `CF-Connecting-IP`, then the rightmost `X-Forwarded-For` entry; confirm after deploying that a spoofed `CF-Connecting-IP` request header is not honoured.
- CI runs the API tests and a migration upgrade/downgrade round trip against PostgreSQL as well as SQLite. Set `TEST_DATABASE_URL` to run the tests against PostgreSQL locally.
- Audit events and messages are retained until the store owner deletes the store; a configurable retention and export deletion workflow is future work.
- Google AdSense is not enabled. Add it only to eligible platform-owned pages after account approval and privacy setup. Keep it off storefronts by default and away from checkout/account/payment flows.

## Merchant data tools

Product imports use UTF-8 CSV with a header row containing `name`, `price`, and `inventory`; optional columns are `description`, `category`, and `published`. Files are limited to 1 MB and 500 rows. Invalid files are rejected before any product is created. Exports are available from the Products and Orders pages; order exports accept optional `start_date` and `end_date` query parameters in `YYYY-MM-DD` format. Spreadsheet formula prefixes are escaped in exported text fields. Merchant product and order lists return 50 rows per page (`limit` up to 200, cursor `before_id`); CSV exports always contain every row.

## Customer messages and calls

After checkout, choose **Message the shop** to create a private conversation. Keep the browser session open or use **Open my shop conversation** later from the same browser session. The merchant inbox is under **Messages**. Calls start from a selected conversation; the other participant must accept the call and grant device permissions. Recording asks both participants for consent and downloads the local media capture to the merchant's device.

For custom domains, enter the domain in Store settings and request a verification token. Add a TXT record named `_marketday-challenge` with that token, verify it, then connect the domain to the Cloudflare Pages project. The domain root redirects to the storefront route after verification. The API exposes `/sitemap.xml`; the Pages build proxies the frontend sitemap path to this endpoint.

## Architecture

```text
Shopper / merchant browser
        │ HTTPS JSON API
        ▼
Cloudflare Pages static frontend ──► Render FastAPI service ──► Render PostgreSQL
```

The API applies tenant scoping on every merchant catalog/order operation. Public storefront reads expose published catalog data; checkout accepts product IDs and quantities only, then recalculates prices and stock on the server. The frontend never decides order totals.
