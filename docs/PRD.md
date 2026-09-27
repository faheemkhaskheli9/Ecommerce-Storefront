# Marketday Storefront PRD

## 1. Overview

Marketday Storefront is a multi-store ecommerce MVP for small merchants who need a lightweight online shop without managing hosting, checkout logic, or custom backend software. Merchants can create one or more stores, manage a product catalog, publish a public storefront, accept cash-on-delivery orders, communicate with customers, and run basic operations from a browser-based dashboard.

The product is currently optimized for early sellers who need a fast path from account creation to a shareable storefront. The first production release should prioritize trust, tenant isolation, reliable order capture, durable product media, and simple merchant workflows over marketplace discovery or advanced payment automation.

## 2. Product Goals

- Enable a merchant to create an account, create a store, add products, and publish a storefront in under 10 minutes.
- Allow shoppers to browse a public catalog, add items to a cart, apply a valid discount code, and place a cash-on-delivery order with clear totals.
- Give merchants enough operational tooling to fulfill orders: order management, status updates, notifications, customer communication, and CSV import/export.
- Keep store data isolated between merchants and calculate prices, discounts, tax, shipping, and stock changes on the server.
- Support low-friction deployment using Cloudflare Pages for the static frontend, Render for the FastAPI service and worker, PostgreSQL for persistence, and Cloudflare R2 for product images.

## 3. Non-Goals

- Online card, wallet, or bank payment processing.
- Marketplace-wide product discovery across multiple merchants.
- Automatic shipping labels, carrier integrations, payouts, refunds, or settlement reports.
- Automatic custom-domain DNS provisioning.
- Native mobile apps.
- Full CRM or marketing automation beyond the single consent-based abandoned-cart reminder email.

## 4. Target Users

### Merchant Owner

A small business owner or solo seller who wants to publish a store quickly, manage products, receive COD orders, and communicate with customers. They may not have technical knowledge and expect simple forms, clear validation, and recoverable mistakes.

### Shopper

A customer who receives a store link directly from a merchant or social channel. They want to browse products, choose options, place an order, track status, and contact the shop if needed.

### Operator

A deployment or support owner responsible for production configuration, uptime, data recovery, email delivery, media storage, and security settings.

## 5. Success Metrics

- Merchant activation: percentage of registered merchants who create a store and publish at least one product.
- Time to first product: median time from registration to first published product.
- Checkout completion: percentage of storefront sessions with cart items that place an order.
- Order reliability: duplicate checkout submissions should not create duplicate orders when an idempotency key is provided.
- Support deflection: percentage of customer order lookups and conversations resolved without manual operator intervention.
- Operational readiness: production deployments pass health checks, smoke tests, and migration checks before release.

## 6. Core User Journeys

### Merchant Onboarding

1. Merchant registers with email and password.
2. Merchant signs in and creates a store with name, slug, and description.
3. Merchant configures basic commerce settings such as currency, shipping fee, tax rate, discount code, SEO metadata, and low-stock threshold.
4. Merchant adds products manually or imports a CSV catalog.
5. Merchant opens or shares the public storefront URL.

### Shopper Checkout

1. Shopper opens a public storefront by store slug or verified custom domain.
2. Shopper searches/browses products and selects product variants where required.
3. Shopper adds items to the cart and enters contact/delivery information.
4. Shopper optionally applies a merchant-defined discount code.
5. API recalculates subtotal, discount, tax, shipping, stock, and total from stored product and store settings.
6. Shopper receives an order number and can later track the order using order number, email, and phone.

### Merchant Order Fulfillment

1. Merchant receives an in-app notification and transactional email for a new order.
2. Merchant reviews order details in the dashboard.
3. Merchant updates order status through the supported order lifecycle.
4. Customer receives status email when status changes.
5. Inventory is reduced on order placement and restored when an order is cancelled.

### Customer Conversation and Call

1. Customer verifies an order using order number, email, and phone.
2. Customer starts a private text conversation with the merchant.
3. Merchant replies from the inbox.
4. Either party can exchange WebRTC call signaling through tenant-scoped API records.
5. Call recording requires explicit consent and remains local to the recording user's device.

### Custom Domain Setup

1. Merchant submits a custom domain from store settings.
2. System generates a DNS TXT verification token.
3. Merchant adds `_marketday-challenge` TXT record.
4. System verifies ownership.
5. Verified domain resolves to the merchant storefront after Cloudflare Pages routing/TLS is configured.

## 7. Functional Requirements

### 7.1 Authentication and Account Management

- Users must be able to register with a normalized, valid email address and password of at least 10 characters.
- Users must be able to sign in and receive a revocable session token.
- Sessions must expire after 30 days.
- Users must be able to sign out, invalidating the active session.
- Users must be able to request a password reset without revealing whether the email exists.
- Password reset tokens must be one-time use and expire.
- Resetting a password must invalidate existing login sessions for that user.
- Users must confirm an email verification link while signed in to the account that requested it.
- Completing a password reset must also mark the account's email verified.

### 7.2 Store Management

- A merchant may own multiple stores.
- Store slugs must be globally unique, URL-safe, and reject reserved values.
- Store profile must include name, slug, description, template, palette, currency, commerce settings, SEO metadata, and optional custom domain.
- Only the owning merchant may edit or view private store resources.
- Public storefront reads must expose only published product data and public store metadata.
- A store owner may add team members by email with a role (`manager`, `fulfillment`, or `support`); a member's role takes effect only once that account's email is verified, while the owner keeps access without verification.

### 7.3 Storefront Design

- Merchants must be able to choose from supported templates: `botanical`, `modern`, and `editorial`.
- Merchants must be able to choose from supported palettes: `sage`, `ocean`, `terracotta`, `lavender`, `midnight`, and `sunshine`.
- Invalid template or palette values must be rejected by the API.
- Public storefront rendering must use saved template and palette values.

### 7.4 Product Catalog

- Merchants must be able to create, update, delete, publish, and unpublish products.
- Product fields must include name, description, category, price, inventory, optional image, and variants.
- Product prices must be positive currency values with at most two decimal places.
- Inventory must be non-negative.
- Products may have up to 30 variants.
- Variant names must be unique per product.
- Variant SKUs, when provided, must be unique per product.
- Variant-specific price and inventory must be used for checkout when a variant is selected.
- Products with variants must require a valid variant selection during checkout.
- Product images must be uploaded through signed URLs and stored by object key rather than base64 database fields.
- Image uploads must be scoped to the owning store and limited to approved image MIME types and size.

### 7.5 CSV Import and Export

- Merchants must be able to import products from UTF-8 CSV.
- Product import must require `name`, `price`, and `inventory` columns.
- Product import may accept `description`, `category`, and `published` columns.
- CSV imports must be limited to 1 MB and 500 products.
- Invalid imports must fail before creating products.
- Merchants must be able to export product and order CSV files.
- CSV exports must be tenant-scoped.
- Exported text fields must escape spreadsheet formula prefixes.

### 7.6 Cart and Checkout

- Shoppers must be able to maintain a browser-persisted cart per storefront.
- Checkout must accept product IDs, optional variant IDs, quantities, buyer contact details, delivery address, optional discount code, and optional idempotency key.
- The API must calculate all totals from persisted store settings and product/variant prices.
- Supported currency values are `USD` and `PKR`.
- Shipping fee, tax rate, and discount percentage must be merchant-configured.
- Discount codes must be case-insensitive at checkout.
- Checkout must reject out-of-stock items.
- Checkout must reject products or variants that do not belong to the storefront.
- Successful checkout must decrement stock atomically.
- Repeating a checkout request with the same valid idempotency key must return the original order rather than creating a duplicate.

### 7.7 Orders

- Orders must include order number, buyer details, delivery address, status, totals, currency, created timestamp, and item snapshots.
- Merchants must be able to list orders for their stores.
- Merchants must be able to update order status using supported lifecycle values.
- Customers must be able to track an order using order number, email, and phone.
- Customer tracking responses must avoid exposing sensitive fields such as full delivery address where not needed.
- Order lookup must be rate-limited to reduce guessing attacks.
- Cancelling an order must restore stock for affected products and variants.
- Completed orders should count toward merchant analytics.

### 7.8 Notifications and Email

- New orders must create tenant-scoped merchant notifications.
- Order status changes must create customer-facing notification/email events where configured.
- Low-stock alerts must fire when checkout or manual product updates cross the configured threshold.
- Low-stock alerts must not duplicate for the same unrecovered low-stock condition.
- Low-stock alerts should re-arm after inventory is restocked above the threshold.
- Transactional emails must be queued in a database outbox.
- Email worker must retry temporary SMTP failures with backoff and eventually mark permanently failed messages.

### 7.9 Analytics

- Merchants must see order count, gross sales, daily sales, and top products for a selected date range.
- Analytics must be tenant-scoped.
- Invalid date ranges must be rejected.
- Analytics are operational reports, not payout or payment-settlement reports.

### 7.10 Customer Messaging and Calls

- Customers must start conversations only after order verification.
- Conversations must be scoped to a store and order.
- Customer access must use a conversation token.
- Merchant access must use the merchant session token.
- Messages must be text-only for the MVP.
- WebRTC signaling records must be short-lived and scoped to the conversation.
- Calls must support browser audio/video permission flow.
- Recording must require consent and must not upload recorded media to the platform.

### 7.11 Custom Domains and SEO

- Merchants must be able to claim a custom domain.
- Domain ownership must be verified through DNS TXT challenge.
- Unverified domains must not resolve to storefronts.
- Verified domains must resolve to the associated store slug.
- Sitemap endpoint must list public store URLs.
- Storefront pages must support merchant-defined SEO title, description, and canonical metadata.
- A public product feed CSV must list published, photographed products for Meta Commerce Manager and Google Merchant Center scheduled feeds, with one row per variant and stock/pricing consistent with checkout.

### 7.12 Security and Tenant Isolation

- Private API operations must require authentication.
- Store ownership must be enforced on every merchant catalog, order, notification, conversation, analytics, import/export, and audit operation.
- Cross-tenant resource access must return not found or unauthorized responses without leaking private data.
- API responses must include security headers.
- Authenticated/private responses must be marked no-store.
- Sensitive merchant actions must create audit log entries.
- Production startup must require explicit HTTPS origins and safe production secrets.

## 8. User Experience Requirements

- Dashboard must be usable on desktop and mobile browsers.
- Primary merchant navigation must expose overview, products, orders, messages, settings, and storefront access.
- Product creation should support both file upload and camera capture where the browser allows it.
- Public storefront must prioritize product browsing, search, cart access, and checkout.
- Forms must show validation feedback in plain language.
- Empty states must guide the merchant toward the next action, such as adding a first product or configuring store settings.
- Shopper checkout must make order totals, delivery fee, tax, discount, and COD payment method clear before submission.

## 9. Data Model

Core persisted entities:

- `User`: merchant account identity, password hash, and email verification time.
- `LoginSession`: revocable auth session.
- `PasswordResetToken`: one-time password reset credential.
- `EmailVerificationToken`: one-time email verification credential.
- `AuthAttempt`: HMAC-digested rate-limit record for sign-in, registration, reset, and verification requests.
- `Store`: tenant/store profile, design, commerce settings, SEO settings, domain settings, and low-stock threshold.
- `StoreMember`: store-scoped role grant tied to an invited email; a role applies only once that account's email is verified.
- `Product`: store-scoped catalog item.
- `ProductVariant`: product option with optional SKU, price override, and inventory.
- `Order`: customer order with totals and lifecycle status.
- `OrderItem`: order line item snapshot.
- `Notification`: merchant-facing event.
- `EmailOutbox`: queued transactional email.
- `OrderLookupAttempt`: rate-limiting record for customer tracking.
- `Conversation`: private customer-merchant thread tied to an order.
- `Message`: text message in a conversation, with an optional attachment key (API only; no UI yet).
- `CallSignal`: short-lived WebRTC signaling payload.
- `AuditLog`: tenant-scoped record of sensitive actions.
- `StorefrontEvent`: anonymous storefront funnel event (store view, product view, search, cart add, checkout start/complete) keyed by a per-tab browser session id.
  The session id is a UUID minted in `sessionStorage`, never tied to an account, order or IP, and no search term or checkout field is stored. Rows are deleted by the store's retention period, and a store can set `analytics_enabled` to false to stop collection.
- `AbandonedCart`: consented bag snapshot (no prices) kept for one reminder email per store per shopper.
- `CartReminderSuppression`: canonical-email hash that opted out of cart reminders at every store, kept permanently.
- `CartReminderLog`: per-canonical-email record used to cap reminders to one per inbox per week.
- `CartUnsubscribeToken`: hash of an emailed unsubscribe token, kept after its store or bag is gone so the link keeps working.

## 10. Technical Architecture

- Frontend: static HTML, CSS, and JavaScript built by `scripts/build_frontend.py`.
- Frontend hosting: Cloudflare Pages.
- API: FastAPI service.
- Database: PostgreSQL in production; SQLite for local development.
- Migrations: Alembic.
- Media: Cloudflare R2 in production; local media folder in development.
- Email: SMTP-backed database outbox worker.
- Deployment: Render Blueprint provisions API service, background worker, and PostgreSQL.

## 11. API Surface

Key endpoint groups:

- Auth: `/auth/register`, `/auth/login`, `/auth/me`, `/auth/logout`, `/auth/password-reset/request`, `/auth/password-reset/confirm`, `/auth/email-verification/request`, `/auth/email-verification/confirm`.
- Stores: `/stores`, `/stores/{slug}`, `/stores/{slug}/catalog`, `/stores/{slug}/settings`, `/stores/{slug}/design`, `/stores/{slug}/team`, `/stores/{slug}/team/{member_id}`.
- Domains: `/stores/{slug}/domain`, `/stores/{slug}/domain/verify`, `/domains/resolve`.
- Products/media: `/stores/{slug}/products`, `/stores/{slug}/products/{product_id}`, `/stores/{slug}/media/upload-url`, `/media/{key}`.
- Orders: `/stores/{slug}/orders`, `/stores/{slug}/orders/{order_number}`, `/stores/{slug}/orders/track`.
- Notifications: `/stores/{slug}/notifications`, `/stores/{slug}/notifications/read`.
- Conversations/calls: `/stores/{slug}/conversations`, `/stores/{slug}/conversations/{conversation_id}/messages`, `/stores/{slug}/conversations/{conversation_id}/calls`.
- Analytics: `/stores/{slug}/analytics`.
- CSV: `/stores/{slug}/products/import.csv`, `/stores/{slug}/exports/products.csv`, `/stores/{slug}/exports/orders.csv`.
- Operations: `/health`, `/sitemap.xml`, `/stores/{slug}/feeds/meta.csv`.

## 12. Acceptance Criteria

- A merchant can register, log in, create a store, add a product, open the public storefront, and place a test COD order locally.
- A public order uses database prices and rejects client-side price manipulation.
- Inventory is decremented on successful checkout and restored on cancellation.
- Product variant checkout uses variant price and inventory, and rejects missing or invalid variant choices.
- Duplicate checkout with the same idempotency key returns the same order number and does not decrement stock twice.
- A merchant cannot access another merchant's products, orders, analytics, conversations, exports, notifications, or store settings.
- Password reset is non-enumerating, one-time use, and invalidates existing sessions.
- Customer order tracking requires matching order number, email, and phone, and is rate-limited.
- CSV import/export works for valid inputs and escapes spreadsheet formulas in exported values.
- Low-stock notifications trigger once on threshold crossing and re-arm after restock.
- Custom domains remain unroutable until DNS TXT verification succeeds.
- The product feed CSV includes only published products with a photo, and reports availability using the same stock rule as checkout.
- Production build rejects unsafe non-HTTPS API origins except localhost.
- CI checks pass: API tests, JavaScript syntax checks, frontend build, Alembic migration checks, and dependency audit.

## 13. Operational Requirements

- Production must configure `ENVIRONMENT=production`, exact `ALLOWED_ORIGINS`, `PUBLIC_APP_URL`, `API_PUBLIC_URL`, strong `MEDIA_SIGNING_KEY`, SMTP credentials, and R2 credentials if durable media is required.
- API health check must validate database connectivity.
- Release process must run migrations before app startup.
- Production release must run smoke tests against API and frontend origins.
- Operators must maintain database backups and rehearse restore procedures.
- Failed email outbox records must be visible for operator follow-up.
- Custom storefront domains must be added to Cloudflare Pages and API allowed origins after verification.

## 14. Risks and Mitigations

- No online payment support may limit merchants who need prepaid checkout. Mitigation: keep COD explicit and design payment-provider integration as a future module.
- WebRTC calls may fail on restrictive networks because TURN is not provisioned. Mitigation: document the limitation and add TURN before relying on calls for critical support.
- Custom domains require manual Cloudflare configuration. Mitigation: provide clear in-app instructions and operator runbook steps.
- SMTP failures can delay order emails. Mitigation: use database outbox, retries, and operator monitoring.
- R2 or local media misconfiguration can break product photos. Mitigation: signed upload validation, public image origin configuration, and smoke testing.
- Analytics may be misread as financial settlement. Mitigation: label analytics as operational and based on completed orders.

## 15. Roadmap

### MVP Production Readiness

Tracked in `docs/IMPLEMENTATION_PLAN.md`; the release steps are in `docs/RELEASE_CHECKLIST.md`.

- Finalize deployment configuration for Render, Cloudflare Pages, R2, SMTP, and allowed origins.
- Add production monitoring and alerting outside the repository.
- Run full release smoke test and manual happy path before launch.
- Validate backup and restore process.

### Shipped since the first MVP

- Email verification for merchant accounts; merchant team roles and staff permissions, with an owner-only Team section in Store settings.
- CSV variant import and image URL capture; per-store retention period for messages, audit logs and analytics events.
- Funnel event collection and API totals; the conversion funnel, most-viewed products, bag-to-order and checkout completion rates in the dashboard, counting completed orders from order records; and a per-store analytics off switch.
- Buyer accounts per shop: password sign-in, persistent order history, saved delivery addresses that prefill checkout, and guest orders claimed after email confirmation. Guest checkout and the emailed history link still work unchanged.
- Wishlist: a per-shop saved list kept in the browser for guests and synced to the buyer's account at sign-in.
- Catalog discovery at scale: server-side search, category, in-stock, price-range and option filters, newest/name/price sorting, and keyset or offset paging, with the filter state kept in the URL.
- Verified product reviews: purchase-proved submission, a rating, optional headline and text, approve/reject moderation, storefront rating summary, a merchant reply beside a review, and the aggregate rating in the product share page's JSON-LD.
- Order cancellation and returns: a buyer cancels an unconfirmed order, or requests a return inside the store's published return window; merchants approve or reject, optionally restock, and track the refund state apart from the order.
- Platform admin, support and abuse console (`admin.html`, API `/admin/*`) for the platform operator, with re-authenticated suspensions and its own audit trail.

### Near-Term Enhancements

- Import images from captured URLs into R2 (today they are listed as missing images for re-upload).
- Retention export before delete, and scheduled retention instead of a manual apply.
- Sort the catalog by the lowest buyable price, including variant prices, rather than the base price only.

### Future Enhancements

- Online payments, and provider-driven refunds for the returns flow (refunds are recorded by hand today).
- Shipping/carrier integrations.
- TURN service and more reliable call infrastructure.
- Automated custom-domain provisioning.
- Marketing integrations such as email campaigns.

