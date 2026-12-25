# Load test and performance budgets

`scripts/load_test.py` fills a local PostgreSQL database with a large shop and measures the storefront API. The commands
are at the top of the script. It refuses any address other than this machine: never run it against staging or production.

**Data:** 51 shops. The one measured has 5,000 products (a third with three options), 20,000 orders, 5,000 reviews and
500,000 storefront events.

**Traffic mix:** 15% store page, 25% catalog, 15% search, 20% price sort and filters, 15% browsing events, 5% checkout,
5% order tracking. Product details come with the catalog, so there is no separate product request to measure.

## Budgets and results

Measured on 2026-12-25 with PostgreSQL 16, one API process on one CPU core, 45 seconds a run. Times are p95 in
milliseconds; no request failed in any run.

| Scenario | p95 target | 5 at once | 10 at once | 20 at once | 40 at once |
| --- | --- | --- | --- | --- | --- |
| Store page | 100 | 38 | 92 | 222 | 456 |
| Catalog, newest | 200 | 53 | 123 | 240 | 491 |
| Catalog, search | 300 | 72 | 138 | 268 | 477 |
| Catalog, filters | 300 | 72 | 138 | 263 | 487 |
| Catalog, by price | 300 | 62 | 133 | 255 | 506 |
| Browsing event | 150 | 49 | 129 | 265 | 517 |
| Checkout | 500 | 105 | 232 | 412 | 649 |
| Order tracking | 200 | 48 | 115 | 244 | 463 |

- The targets hold with 10 requests always in flight. The script exits with an error when one is missed.
- One core serves about 115 to 125 requests a second. More clients only wait longer, so the limit is the API's CPU and
  not the database. The next step for more traffic is a larger API plan or a second process, not an index.
- Production runs on a different and smaller CPU share. Use these numbers to compare one release with another on the
  same machine, not as a promise for production.

## Slow queries looked at

| Query, on the 5,000-product shop | Time in the database | Decision |
| --- | --- | --- |
| Search (`LIKE '%text%'` on name and description) | 15 ms | Reads every product of the shop. Fine at this size; consider a trigram index above about 20,000 products in one shop. |
| Sort by price (lowest option price worked out per product) | 12 ms | A stored `lowest_price` column is **not needed**: it would add a value to keep in step for no visible gain. |
| Shop analytics over 30 days (173,000 events) | 245 ms | Only the merchant's dashboard runs it. Acceptable. |

## Growth of `storefront_events`

500,000 events take 126 MB with their indexes, about 250 bytes each. Events are deleted after 180 days, so the table
settles at 180 days of traffic:

| Events a day, all shops | Size once settled |
| --- | --- |
| 1,000 | 45 MB |
| 10,000 | 450 MB |
| 100,000 | 4.5 GB |

It is the fastest growing table. Above about 10,000 events a day, shorten `EVENT_RETENTION` in `api/email_worker.py` or
plan for the disk.

## Orders export

The CSV is streamed 500 orders at a time. Exporting 21,204 orders took 2 seconds and raised the process from 99 MB to
107 MB.
