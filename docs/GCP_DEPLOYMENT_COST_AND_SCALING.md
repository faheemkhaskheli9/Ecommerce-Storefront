# GCP Deployment, Cost, and Scaling Plan

> Last updated: 2026-09-25
> Project: Ecommerce Storefront
> Goal: Low-cost MVP that can evolve toward millions of users.

## Recommended Architecture

```text
                         Cloudflare
                    DNS / CDN / WAF / Cache
                             |
                 +-----------+-----------+
                 |                       |
              Frontend                 Backend
              Cloud Run               Cloud Run
                                          |
                  +-----------------------+-----------------------+
                  |                       |                       |
              Cloud SQL              Cloud Storage          Realtime
              PostgreSQL             Images/Video         WebSocket/WebRTC
                  |                       |
              Memorystore             Cloud CDN
                 Redis
                  |
               Pub/Sub
          Async jobs / events
```

## MVP Configuration

### Region
Keep Cloud Run, Cloud SQL, and storage geographically aligned where practical.

Candidate regions:
- `asia-south1` — Mumbai
- `asia-southeast1` — Singapore

### Backend
- Cloud Run
- 1 vCPU
- 512 MiB-1 GiB RAM
- Minimum instances: 0
- Maximum instances: 5 initially
- Request-based autoscaling

### Frontend
- Cloud Run when SSR/server execution is needed
- Minimum instances: 0
- Move static assets behind CDN/cache where possible

### Database
- Cloud SQL PostgreSQL
- Small instance initially
- 10-20 GB storage initially
- Backups enabled
- Do not store images/video blobs in PostgreSQL

### Media
Use Cloud Storage for:
- product images
- store logos/banners
- user uploads
- video recordings
- audio recordings
- attachments

Store only object paths/URLs and metadata in PostgreSQL.

### Secrets
Use Secret Manager for:
- database credentials
- API keys
- OAuth secrets
- third-party credentials

### CI/CD
```text
GitHub Actions -> Artifact Registry -> Cloud Run
```

## Estimated Monthly Cost

These are planning estimates, not guaranteed prices.

| Component | MVP / Low Traffic | Early Growth |
|---|---:|---:|
| Cloud Run backend/API | $0-$5 | $10-$40 |
| Cloud Run frontend | $0-$3 | $5-$20 |
| Cloud SQL PostgreSQL | $12-$20 | $30-$80 |
| Cloud Storage | $1-$3 | $5-$20 |
| Artifact Registry | <$1 | $1-$3 |
| Secret Manager | ~$0 | <$1 |
| Logging / Monitoring | $0-$3 | $5-$20 |
| Internet bandwidth | $0-$10 | $10-$100+ |
| **Estimated total** | **$15-$40/month** | **$70-$250/month** |

Planning exchange rate used on 2026-09-25:

```text
1 USD ~= 276.86 PKR
$15-$40  ~= PKR 4,150-11,100/month
$70-$250 ~= PKR 19,400-69,200/month
```

## MVP Budget Target

```text
Target operating budget: $30/month
Billing alert: $50/month
```

Expected MVP bill with low traffic:

```text
$15-$30/month
~PKR 4,150-8,300/month
```

## Video and Audio Calls

Prefer:

```text
Browser A <---- WebRTC P2P ----> Browser B
```

Use TURN only when direct peer-to-peer connectivity fails.

Why:
- P2P keeps media bandwidth off the application servers.
- TURN-relayed video can become one of the largest bandwidth costs at scale.
- Signaling can run through the backend/WebSocket layer.

For group calls or large-scale video, introduce an SFU/media service instead of routing media through the normal application backend.

## Can This Scale to Millions of Users?

Yes, but "1 million users" needs to be separated into different cases.

### 1 Million Registered Users
This is straightforward for the proposed architecture. Registered users mostly affect persistent storage rather than concurrent compute.

### 1 Million Monthly Active Users
Also realistic on GCP. The architecture should evolve with:
- Cloud Run horizontal autoscaling
- Redis/Memorystore caching
- Cloud CDN for static/media delivery
- database connection pooling
- Cloud SQL HA
- read replicas
- Pub/Sub for async/event workloads
- background workers
- optimized indexes and queries
- object storage for all large files
- rate limiting
- observability and load testing

### 1 Million Concurrent Users
This is a much more demanding target. It requires dedicated performance engineering, aggressive caching, partitioned workloads, globally distributed traffic handling, capacity tests, and potentially a database architecture beyond a single Cloud SQL primary.

Do not design the MVP for one million simultaneous users. Design the system so components can be replaced or scaled independently.

## Scaling Roadmap

### Stage 1 — MVP: 0-10K users
Use:
- Cloud Run
- Cloud SQL PostgreSQL
- Cloud Storage
- Cloudflare
- Secret Manager
- GitHub Actions

Keep infrastructure simple and inexpensive.

### Stage 2 — Growth: 10K-100K users
Add:
- Memorystore Redis
- Cloud CDN
- connection pooling
- Pub/Sub
- background workers
- stronger monitoring
- load testing
- database query/index optimization
- Cloud SQL HA

### Stage 3 — Large Scale: 100K-1M+ active users
Add or expand:
- multiple Cloud Run services by domain
- independent worker services
- Cloud SQL read replicas
- aggressive Redis caching
- CDN media delivery
- event-driven processing
- autoscaling controls
- database connection limits and pools
- queue-based expensive workloads
- dedicated search service if catalog search becomes large
- partitioning/archive strategies for high-volume tables
- regional resilience and disaster recovery

Possible service decomposition:

```text
API Gateway / Edge
        |
+-------+---------+----------+-----------+------------+
|                 |          |           |            |
Auth            Catalog    Orders     Messaging    Stores
Service         Service    Service     Service      Service
|                 |          |           |            |
+-----------------+----------+-----------+------------+
                         |
                 Pub/Sub / Events
                         |
            +------------+-------------+
            |                          |
         Workers                    Analytics

Shared supporting infrastructure:
- PostgreSQL / replicas
- Redis
- Cloud Storage
- CDN
- Search
- Monitoring
```

Do not split into microservices too early. Start as a well-structured modular monolith and extract services when traffic, team size, deployment isolation, or reliability requirements justify it.

## Database Scaling Strategy

The database is more likely to become a bottleneck than Cloud Run.

Recommended progression:

```text
Small Cloud SQL
      |
Larger Cloud SQL
      |
Connection pooling + Redis
      |
Cloud SQL HA
      |
Read replicas
      |
Table partitioning / workload separation
      |
Evaluate distributed database only if measurements justify it
```

Key requirements:
- index all major lookup/filter paths
- prevent N+1 query patterns
- paginate all large collections
- cache hot catalog/store data
- use asynchronous processing for non-critical work
- avoid opening one database connection per request
- monitor slow queries and connection saturation

## Cloud Run Scaling Notes

Cloud Run automatically scales instances based on incoming workload, CPU, and request concurrency. Configure maximum instances intentionally so application scaling cannot overwhelm PostgreSQL.

A larger maximum instance count is not sufficient by itself. Every additional application instance can create additional downstream connections, so database connection pooling and backpressure are mandatory before aggressive scale-out.

## Realtime Messaging

For small scale:
- WebSocket connections handled by dedicated Cloud Run realtime service

At larger scale:
- separate realtime service from REST API
- Redis for presence/ephemeral state
- Pub/Sub for asynchronous events
- durable messages persisted to PostgreSQL or a dedicated messaging datastore if scale requires it

## Media Scaling

Never proxy normal product images through Django/FastAPI.

Use:

```text
Browser -> CDN -> Cloud Storage
```

Prefer signed upload/download URLs where appropriate so large file traffic bypasses application servers.

## Cost Control

Configure:
- GCP billing budgets
- billing alerts
- Cloud Run max instances
- storage lifecycle rules
- log retention policies
- CDN caching
- request/rate limits
- media upload limits
- quotas for expensive features

Track cost per:
- active store
- active customer
- order
- GB stored
- GB delivered
- video-call minute

## Reliability Targets

MVP:
- automated backups
- health checks
- structured logs
- error reporting

Growth:
- HA database
- uptime checks
- alerting
- point-in-time recovery
- load tests
- deployment rollback

Large scale:
- regional failover plan
- disaster recovery exercises
- SLOs/SLIs
- tracing
- capacity forecasting
- chaos/failure testing

## Architecture Principle

Build for millions of users by making the system **stateless, cacheable, asynchronous where possible, and independently scalable**.

Do not pay today for infrastructure required only after product-market fit.

The recommended path is:

```text
Modular monolith
      ->
Cloud Run horizontal scaling
      ->
Cache + queues + CDN
      ->
Database replicas/HA
      ->
Extract high-load services
      ->
Distributed architecture only when measurements require it
```
