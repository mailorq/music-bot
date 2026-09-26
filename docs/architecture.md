# capacity and state model

## load target

15,000 incoming requests per second is an architectural ceiling, not a measured service level. The current Compose deployment has one bot, two media worker slots and single PostgreSQL, Redis and RabbitMQ instances. It does not provide host-level failover.

At 15,000 search updates per second, a 100-per-second global cache-miss quota requires at least 99.33% cache hits before provider capacity is considered. Each miss can call three external catalogs. One bot process permits four concurrent calls per provider; a provider taking 500 ms would complete at most about eight calls per second in that process. Every accepted search also sends a Telegram response. Provider and Telegram quotas are independent of inbound webhook capacity.

At 15,000 distinct Telegram users per second, the per-user one-hour quota creates about 54 million live hour keys. The current `redis-rate` has a 128 MiB `noeviction` limit, so that identity distribution cannot be served by this Compose design even if every query hits cache. The target requires an explicit user distribution, sharded or differently modeled counters, external quota agreements and a measured deployment. No 15,000 RPS service level is claimed.

The default download admission cap is 20 active jobs, two per user. Two worker slots and a 360-second hard task limit imply a worst-case throughput near 20 jobs per hour. The cap protects memory, disk and broker queues at the cost of rejecting excess downloads. More workers require measured storage, CPU and outbound capacity and a revised admission cap.

## data and dispatch

`download_jobs` has a unique request key, a validated track snapshot, status, attempt count, next dispatch time, retry availability and processing lease. `enqueue_download` takes a transaction-scoped advisory lock before checking the global and per-user active counts. A repeated callback returns the existing row. Beat sends one periodic task to the bounded `music-control` queue. The dedicated dispatcher selects due rows ordered by dispatch time with `FOR UPDATE SKIP LOCKED`, moves their next dispatch deadline and publishes IDs to `music-downloads`. The media worker locks a row to claim it, rejects an early duplicate while `available_at` is in the future and checks the attempt number before finishing or failing it. A separate periodic task removes at most 1,000 `sent` or `failed` rows older than seven days every ten seconds. Each status receives up to 500 deletions per pass, above the global admission rate of 20 per second under steady operation. Cleanup can lag after database downtime.

The database row is a transactional outbox. A failed publish or a crash before publish leaves a row due again after 120 seconds. Broker delivery and Telegram `sendAudio` remain at least once. A successful Telegram send followed by a database failure can produce a duplicate after lease expiry. Telegram has no idempotency key for `sendAudio`; this cannot be removed by a local transaction.

## dependency failure behavior

| Dependency | Behavior |
|---|---|
| Redis rate | Ingress and download admission fail closed; no in-memory replacement counter |
| Redis cache | Search and callback sessions fail closed; an evicted session requires a new search |
| PostgreSQL | Download admission fails closed; committed pending rows survive broker outage; sync worker and dispatcher calls have one-second pool, three-second connect and statement deadlines |
| RabbitMQ | Beat feeds a four-message control queue; dispatcher retries due rows; media queue length 128 rejects overflow |
| Search provider | Timed calls return partial results; all unavailable providers yield a busy response |
| Telegram API | 429 and 5xx retry at most three attempts; uncertain transport outcome is recorded separately |
| Container or host | Compose restarts a failed container, but a single host or datastore has no automatic failover |

The search handler does not query PostgreSQL. Download callbacks acquire one of eight database slots before status lookup; a full slot set returns busy after 100 ms. Async pool wait is one second, connect and command timeouts are three seconds, and individual status/enqueue operations have two- and three-second deadlines. Sync worker and dispatcher sessions cap pool wait at one second and connect and statement time at three seconds. Database degradation therefore consumes at most eight webhook handlers on this path. The current `/health` endpoint checks all datastores; an external ingress must choose its readiness policy with this partial-service behavior in mind.

## load methodology

The CI Locust smoke uses an isolated Compose overlay, a deterministic provider and a local Telegram Bot API stub. It verifies the webhook secret and hot search result buttons, exercises callback replay and checks aggregate active job bounds without external calls. Database integration separately verifies idempotent enqueue. Random positive 63-bit IDs distinguish distributed generators; consumed stub callbacks bound its retained state. It measures an implementation path, not production provider limits, media delivery or 15,000 RPS.

A larger study must record workload mix, cache-hit ratio, unique queries, provider latency, Telegram outbound rate, p50/p95/p99 webhook latency, HTTP and domain errors, active handlers, thread occupancy, Redis memory and evictions, PostgreSQL pool wait and active connections, RabbitMQ ready/unacknowledged messages, worker duration, cgroup RSS and CPU throttling. Run cold-cache, synchronized cache expiry, write bursts and Redis/RabbitMQ degradation separately. Distributed Locust generators need their own CPU and network measurements so generator saturation is not attributed to the bot. A production claim requires repeated measurements and the external platforms' actual quotas.

## remaining operational limits

The official provider libraries are imported and tested against fixtures on Python 3.14; live catalog and download behavior needs credentials and permitted test tracks. SoundCloud uses an unofficial API and can change independently. yt-dlp requires updates when YouTube changes extraction. No local Docker daemon is available on the audit workstation; GitHub Actions runs the container checks. The Compose backend remains a single-failure domain until a separate deployment adds managed database, Redis and broker failover.

Telegram can replay a search update if its webhook acknowledgement is lost after the bot sends a result. The handler does not deduplicate `update_id`; the replay may send another result card and spend another rate token. Download callbacks use a stable database request key. Failure notifications are best effort: a worker can terminate after committing `failed` and before Telegram accepts `sendMessage`.
