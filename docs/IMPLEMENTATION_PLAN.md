# v1.0.0 release plan

Goal: freeze scope, verify what is on `main`, close the small production gaps,
then deploy to staging, soak, tag `v1.0.0` and go live. No large new features.
Autonomous runs take items from `docs/backlog.md`; each item links its GitHub
issue, which holds the acceptance criteria.

## 0. Scope

In v1: everything on `main` (merchant auth and teams, catalog with variants and
R2 photos, storefront search/filter/paging, buyer accounts and wishlist, COD
checkout with advances, confirmation and buyer cancellation, tracking,
inventory ledger and low-stock alerts, reviews with replies, messaging,
abandoned-cart reminder, funnel analytics, custom domains, feeds, admin
console) plus the per-product low-stock threshold if it lands.

Deferred past v1: online payments (#7), refund money flow (#39), plans and
billing (#17), integrations (#19), AdSense (#1), automatic domain
provisioning, scheduled retention, importing images from URLs, splitting
`api/main.py`.

Scale assumed: ~1-5 RPS at launch, ~20-50 at six months; ~50k orders,
1-5M `storefront_events` rows. No LLM calls. Slow work already runs in
`email_worker.py`.

## 1. Data

No new models. Keep a single Alembic head (`alembic heads`), with
upgrade/downgrade/upgrade clean on SQLite and PostgreSQL 16. Add a worker
purge for `storefront_events` older than 180 days and check the cleanup of
`auth_attempts`, `order_lookup_attempts` and `call_signals` (#53).

## 3. API changes

1. Production startup requires an HTTPS `PUBLIC_APP_URL` (API and worker);
   version `1.0.0`; `/health` returns `version` (#50).
2. stdlib logging: unhandled 500s at ERROR with method, route and request id;
   order placed at INFO with store id and order number; worker retries at
   WARNING, permanent failures at ERROR. Never log emails, phones, addresses
   or tokens (#51).

Failure modes: DB down -> 500 and `/health` 503; stock race -> 409 "sold
out"; SMTP errors -> outbox retry x8 then `failed` (visible in admin
diagnostics); R2 errors -> upload error message; no TURN -> calls may not
connect.

## 6. Security

Re-verify tenant scoping on `/customers/*`, `/admin/*`, favorites and reviews;
no secret or digest fields in response models; escaped rendering of review
headlines and replies; no interpolated raw SQL; `pip-audit` clean (#52).
After deploy, confirm a spoofed `CF-Connecting-IP` is not honoured (#56).

## 7. Tests

Full suite green on SQLite and PostgreSQL (the Postgres-only stock race test
must run). New tests for the startup guard, `/health` version, the event
purge and PII-free logging (`caplog`). `scripts/smoke_test.py` passes on
staging and production.

## 9. Observability

Render `/health` uptime alert; watch Render logs for ERROR; check failed
outbox rows weekly in the admin console.

## 10. Order

1. #50 startup guard + version
2. #51 logging
3. #52 verification, review and security audit of unverified commits
4. #53 data purges
5. #54 docs, release checklist, changelog
6. #55 price sort by lowest buyable price (optional for v1)
7. #56 owner steps: CI billing, scope and calls decisions, staging soak,
   backup restore rehearsal, tag and deploy

## 11. Open questions (owner)

- GitHub Actions billing is failing; nothing is verified by CI until fixed.
- Does v1 include returns (#39), or cancellation only?
- Calls: provision TURN, label beta, or hide for v1?
- Does the Render `basic-256mb` Postgres plan give enough backup/restore?

## 12. Definition of done

- Migrations clean on a fresh DB; single head.
- CI green on `main` including api-postgres and pip-audit.
- Docs match the code; shipped issues commented; deferred ones labelled.
- Production startup guard covers ENVIRONMENT, MEDIA_SIGNING_KEY,
  ALLOWED_ORIGINS, PUBLIC_APP_URL.
- Backup restore rehearsed; uptime alert configured.
- Manual smoke test (staging, then production): register + verify email;
  create shop + product with photo; storefront search/filter/load more;
  checkout with discount + confirmation email; confirm, add tracking,
  complete; buyer cancels an unconfirmed order (stock restored); buyer
  account claims guest orders + wishlist sync; review approve + reply;
  CSV export and `meta.csv` links point at production hosts; admin suspend
  and reactivate with re-auth and audit; spoofed `CF-Connecting-IP` ignored;
  375px and keyboard-only pass on storefront and checkout.
