# music bot

Telegram bot for searching YouTube Music, SoundCloud and Spotify metadata and delivering an MP3 with available artwork. Python 3.14, aiogram, PostgreSQL, two Redis instances, RabbitMQ and Celery run in Docker Compose.

## Architecture

```text
telegram update
      |
      v
aiogram bot (polling or webhook, :8080)
      |-- pydantic query and callback validation
      |-- redis-rate: atomic per-user and global quotas
      |-- redis-cache: search cache and user-bound result sessions
      |-- provider adapters: ytmusicapi, spotipy, soundcloud-v2
      |                     |
      |                     v
      |                 provider apis
      |
      +--> postgresql: download_jobs

celery beat --> rabbitmq: music-control (4)
                         |
                         v
                   celery dispatcher (1 slot)
                         |-- due rows and purge --> postgresql
                         v
                   rabbitmq: music-downloads (128)
                         |
                         v
                   celery media worker (2 slots)
                         |-- yt-dlp + deno/ejs
                         |-- ffmpeg + libmp3lame + ffprobe
                         +--> telegram sendAudio

bot metrics --> prometheus --> grafana
app log files --> alloy --> loki --> grafana
```

The bot validates updates, searches providers and stores a short result session. A download callback writes one job in PostgreSQL. Beat schedules the dispatcher on a separate control queue. The dispatcher publishes due job IDs to the media queue; the worker claims each row under a transaction and sends the MP3. The database row is the dispatch record. No separate gRPC service is deployed; the only remote APIs use HTTPS.

## Tech stack

| Layer | Technology |
|---|---|
| Frontend | Telegram messages, inline buttons and track links; no local web frontend |
| Backend | Python 3.14, aiogram 3.31, Pydantic, SQLAlchemy 2, Celery, httpx, ytmusicapi, spotipy, soundcloud-v2, yt-dlp |
| Storage | PostgreSQL 18; Redis 8 for quotas; Redis 8 for cache and result sessions; RabbitMQ 4 |
| Infra | Docker Compose, ffmpeg with libmp3lame, Deno and yt-dlp-ejs, concurrent-log-handler, Prometheus, Grafana, Loki, Alloy |
| Quality | pytest, ruff, strict mypy, Alembic, Locust, GitHub Actions |

Spotify supplies track metadata, not an audio stream. Its MP3 path searches YouTube by title and artist, requires meaningful tokens in both fields and rejects candidate titles with unexplained extra tokens. This can reject valid titles with additional context and cannot prove audio identity. Provider APIs, quotas and source availability remain external dependencies.

## Security

### Accounts

- Telegram identity is `from_user.id` from a bot update. There is no account database, WebApp InitData, role model, admin endpoint or FSM.
- Webhook mode validates `X-Telegram-Bot-Api-Secret-Token` with aiogram's constant-time comparison. The secret has 32-256 ASCII letters, digits, `_` or `-`. Polling mode does not expose a webhook.
- Search results use a random 12-character token with a 300-second TTL. Callback lookup checks the stored owner and result index. A callback cannot supply an audio URL.
- SHA-256 hashes the normalized query in cache keys and the user/token/index tuple in the job key. These hashes are identifiers, not authentication. No application HMAC is used because WebApp InitData and signed client payloads are absent.

### Abuse control

- Redis Lua token buckets are atomic across bot replicas. An ingress message gets 6 tokens per 10 seconds; searches get 3 per 10 seconds and 30 per hour; callbacks get 10 per 10 seconds; download attempts get 2 per minute and 5 per hour per user plus 20 per second globally. An attempt admitted by Redis spends a token even if later database admission fails; a rate-limited attempt does not. Cache misses share an upstream budget of 100 per second by default.
- PostgreSQL admission permits at most 20 active downloads globally and 2 per user. RabbitMQ limits `music-downloads` to 128 messages and rejects overflow. The separate `music-control` queue holds at most 4 control messages and drops older periodic dispatch requests. Media worker concurrency is 2; the hard task limit is 360 seconds.
- Redis has a one-second connect/read timeout and a 128-connection pool per client. Async PostgreSQL uses a one-second pool wait, three-second connection and command timeouts. Download callbacks hold one of eight database admission slots; status lookup and enqueue have separate two- and three-second deadlines. Webhook processing admits at most 128 concurrent handlers and waits at most 50 ms for a slot. Telegram receives HTTP 503 when that slot budget is exhausted.
- Redis failure closes the affected search, callback and download paths. PostgreSQL failure closes download admission while Redis-backed search can continue. Redis rate counters use a separate 128 MB `noeviction` instance; cache and result sessions use a 256 MB `allkeys-lru` instance. Cache eviction can expire a result session early, so the user must repeat the search.
- The bot does not read `X-Forwarded-For` or `X-Real-IP` and does not derive identity from a client IP. No trusted-proxy hop count or IPv6 /64 grouping is configured. A public TLS ingress may additionally restrict Telegram source CIDRs; that policy is outside this Compose stack and does not replace the webhook secret.

### Input and uploads

- Private-chat text is limited to 2-100 characters. The original text and its NFKC form are checked; compatibility symbols, keycap marks, URLs, emoji, control characters, unsupported whitespace and non-text updates do not enter search. Pydantic track and session DTOs forbid unknown fields and unintended coercion; a track duration cannot exceed 900 seconds before Redis JSON serialization. YouTube and Spotify payload DTOs enforce field types while ignoring unrelated fields; the SoundCloud adapter checks required attributes. A malformed catalog item is skipped without dropping valid items from the same result batch.
- Callback payloads match a fixed action, a 12-character token and one digit. Redis binds the token to the Telegram user. Provider track links and artwork URLs require HTTPS, allowlisted hosts, no URL credentials and no explicit port; the URL returned by yt-dlp metadata is checked again before download.
- Users do not upload files. The worker requires a finite source duration above zero and at most 15 minutes, and limits a source to 100 MiB, artwork to 2 MiB and the final MP3 to 50 MiB. yt-dlp applies a progress bound and an ffmpeg output bound for external downloader formats. The conversion process allows only `file,pipe` input protocols, has a 120-second timeout and discards stderr. `ffprobe` verifies the MP3 codec. A malformed cover is dropped and audio conversion is retried once without it.

### Configuration and perimeter

- Compose requires the bot token and separate PostgreSQL, RabbitMQ, Redis and Grafana passwords. Use URL-safe secrets. The bot receives provider credentials; the worker receives the bot token and broker/database URLs; Beat and migrations do not receive the bot token.
- PostgreSQL, Redis and RabbitMQ are on an internal backend network. The bot and media worker have a separate outbound network for required external APIs. Grafana, Loki, Alloy and Prometheus use an observability network. Only webhook port 8080 and Grafana port 3000 bind to `127.0.0.1`.
- Application containers run as UID 10001 with a read-only root, `cap_drop: ALL`, `no-new-privileges`, a PID limit and bounded memory/CPU. The worker uses a 512 MiB temporary filesystem for media. Alloy reads an application log volume and has no Docker socket mount.
- A public webhook needs an external TLS reverse proxy and a random `WEBHOOK_SECRET`. Compose does not install a public proxy or trust forwarded IP headers. The webhook body limit is 64 KiB. Secrets are passed as container environment values and are visible to a Docker administrator.

## Caching and logging

A normalized query is cached for 60 seconds; an empty successful result for 15 seconds. A Redis fill key in the `noeviction` rate instance coalesces concurrent misses, with a bounded wait by followers. Its TTL is at least 15 seconds and exceeds the configured search deadline by ten seconds to cover surrounding Redis calls. Search data resides in the evictable cache instance. Provider failures return a busy result when no provider succeeds. The global cache-miss quota bounds upstream traffic across replicas. Cache/session eviction affects availability, not callback ownership.

The application emits redacted JSON to stderr and stable per-service files, 10 MiB with three backups. Concurrent file rotation uses an interprocess lock; Celery children reopen the handler after fork. Alloy tails bot, worker, dispatcher and Beat files into Loki. Docker rotates container logs at 10 MiB with three files. Loki retention is seven days. Prometheus collects request outcomes, cache status and provider latency. Track titles and raw queries are not logged.

## Background tasks

| Task | Queue | Trigger |
|---|---|---|
| `music_bot.dispatch_downloads` | `music-control` | Beat every second; selects due PostgreSQL rows in batches of 100 |
| `music_bot.purge_downloads` | `music-control` | Beat every 10 seconds; deletes up to 1,000 terminal rows older than seven days |
| `music_bot.download` | `music-downloads` | Dispatch of a pending job or an expired processing lease |

The dispatch row is marked with a new deadline before publishing. A failed publish or process crash is retried after 120 seconds. The worker uses a row lock, an attempt number and a 480-second lease; an old attempt cannot overwrite a newer result. A separate `available_at` prevents an old broker message from bypassing the next retry time. Telegram 429 and 5xx replies retry up to three total attempts, with a bounded `retry_after` delay. Connection failures retry; an uncertain read/write timeout is recorded as `delivery_unknown` without an automatic duplicate send. RabbitMQ uses publisher confirms, late acknowledgements, prefetch 1 and a 360-second hard task limit. An exhausted processing lease sends a best-effort failure notice. Delivery is at least once: Telegram can accept a file before the PostgreSQL status commit fails, and Telegram `sendAudio` provides no idempotency key.

## Architecture decisions

| Where | Problem | Solution | Trade-off |
|---|---|---|---|
| Provider result and `download_jobs.track_data` | External catalogs change independently of download state | Strict `Track` DTO stores provider metadata in Redis and JSONB; relational columns hold job status, attempts and lease | A stored track is a snapshot; a provider link can expire |
| `models.py`, `state.py`, `providers.py` | External JSON and callback state can contain wrong types or extra fields | Validate each boundary with bounded Pydantic DTOs and a fixed callback grammar | A provider field change can discard one malformed result until its adapter is updated |
| `db.py`, `worker.py` | Commit and broker publish cannot be atomic | The job row acts as an outbox; Beat dispatches due rows and retries missed publishes | Dispatch may repeat; the worker must claim idempotently |
| `db.py`, `worker.py` | A delayed broker message can ignore a Telegram retry deadline | Separate `available_at` from the dispatch lease; the worker checks it under a row lock | One more state field and migration |
| `worker.py`, RabbitMQ | Slow media tasks can block periodic dispatch messages | A dedicated `music-control` queue and one dispatcher worker feed the bounded media queue | One more container process and queue |
| `db.py`, `worker.py` | Terminal jobs retain user IDs and metadata indefinitely | Purge `sent` and `failed` rows older than seven days in indexed batches at a rate above admission capacity | Old job status is unavailable after retention; cleanup can lag during a database outage |
| `logging_config.py`, Alloy | Container recreation leaves files with new names and prefork workers rotate concurrently | Stable service filenames, interprocess rotation and Alloy file targets | Shared file locking adds I/O to log writes |
| `db.py`, `state.py` | Parallel callbacks can bypass capacity or update stale attempts | PostgreSQL advisory admission lock, row locks and attempt fencing; Redis Lua token buckets | Download admission serializes at the database and is capped below search traffic |
| `state.py`, `main.py` | Cache expiry can fan out identical provider calls | Fill key on noeviction Redis, short negative cache and global upstream quota | A follower can receive busy when the leader fails or the wait expires |
| `main.py`, Redis | A missing limiter can turn failure into unlimited work | Search, callback and download admission fail closed; the data cache may evict entries | Redis outages interrupt user actions until recovery |
| `search.py`, `providers.py` | Three synchronous provider libraries can hold the event loop | Bounded thread calls, per-provider semaphores, network timeouts and partial results | Threads cannot be force-cancelled; external client timeouts bound slot retention |
| `download.py` | Spotify metadata does not identify a YouTube audio file | Require meaningful artist and title tokens, exact token correspondence except limited presentation terms, then verify the URL | Valid titles with extra context can be rejected; title equality cannot prove audio identity |
| `main.py`, `db.py` | PostgreSQL degradation can fill webhook slots with download callbacks | Eight callback DB slots and explicit pool, connection, command and operation deadlines | Download requests fail quickly during database failure while Redis-only search remains available |
| Internal transport | A dedicated RPC service would add a hop to one deployed application | In-process calls plus RabbitMQ for media jobs; httpx for external HTTP | A separately scaled provider service would require a new transport contract |

## Repository layout

```text
.
+-- src/music_bot/
|   +-- main.py             telegram handlers and webhook admission
|   +-- models.py           validated query and track DTOs
|   +-- providers.py        three catalog adapters
|   +-- search.py           bounded provider fan-out and ranking
|   +-- state.py            redis sessions, cache and token buckets
|   +-- db.py               jobs, admission, locks and dispatch state
|   +-- worker.py           celery dispatch and mp3 delivery
|   +-- download.py         yt-dlp, ffmpeg and artwork handling
|   +-- queue.py            rabbitmq queue configuration
|   +-- logging_config.py   redaction and concurrent log rotation
+-- migrations/             alembic schema changes
+-- tests/                  unit and service integration tests
+-- loadtest/               synthetic provider, telegram stub and locust
+-- observability/          prometheus, loki, alloy and grafana config
+-- docs/                   design limits and audit record
+-- Dockerfile
+-- compose.yaml
+-- compose.loadtest.yaml
+-- pyproject.toml
+-- uv.lock
+-- .github/workflows/ci.yml
+-- .env.example
```

## Getting started

Copy `.env.example` to `.env`. Fill all required passwords with URL-safe random values, for example `python -c "import secrets; print(secrets.token_urlsafe(48))"`. Do not use a production bot token in the load test.

| Variable | Purpose |
|---|---|
| `BOT_TOKEN` | Telegram bot token; required for bot and delivery worker |
| `POSTGRES_PASSWORD` | PostgreSQL user `music`; required by Compose |
| `RABBITMQ_PASSWORD` | RabbitMQ user `music`; required by Compose |
| `REDIS_RATE_PASSWORD`, `REDIS_CACHE_PASSWORD` | Separate quota and cache Redis credentials |
| `GRAFANA_ADMIN_PASSWORD` | Local Grafana administrator password |
| `SPOTIFY_CLIENT_ID`, `SPOTIFY_CLIENT_SECRET` | Enable Spotify metadata search together |
| `SOUNDCLOUD_CLIENT_ID` | Enable SoundCloud search |
| `UPSTREAM_SEARCH_PER_SECOND` | Global cache-miss quota, default 100 |
| `WEBHOOK_BASE_URL`, `WEBHOOK_SECRET` | Enable webhook instead of polling; requires external HTTPS and a random secret |
| `DATABASE_URL`, `DATABASE_SYNC_URL`, `REDIS_URL`, `CACHE_REDIS_URL`, `RABBITMQ_URL` | Direct local runs; Compose supplies service URLs |

Run `docker compose up --build`. By default one bot replica polls Telegram. Grafana listens at `http://localhost:3000`. For webhook mode set the public HTTPS `WEBHOOK_BASE_URL`, set `WEBHOOK_SECRET` and route `/webhook` through a TLS proxy to `127.0.0.1:8080`. Horizontal webhook replicas require a shared ingress and measured provider quotas. The local `docker compose` deployment is one host. Its 128 MiB rate Redis cannot retain an hour of quota keys for 15,000 distinct users per second, so this load profile is outside the current capacity design.

## Testing

```text
uv sync --locked --extra dev --extra loadtest
uv run ruff check src tests migrations loadtest
uv run ruff format --check src tests migrations loadtest
uv run mypy
uv run pytest -q -m "not integration"
```

Integration tests require PostgreSQL, Redis and RabbitMQ with the `TEST_DATABASE_URL`, `TEST_DATABASE_SYNC_URL`, `TEST_REDIS_URL` and `TEST_RABBITMQ_URL` variables. Run `uv run alembic upgrade head`, then `uv run pytest -q -m integration`. CI runs both suites, an offline migration check, Compose and Alloy configuration validation, image import and real ffmpeg MP3 smoke tests, plus a worker/dispatcher/Beat Compose runtime smoke test. Live provider requests and a real Telegram token are not part of CI.

## Load testing

The containerized Locust scenario uses the real webhook handler, database and Redis with a deterministic provider and a local Telegram Bot API stub. The test overlay removes the bot's outbound network, disables the media and control workers by default and uses an isolated Compose project. Its workload includes hot-cache reads, optional unique cold reads, invalid webhook secrets and duplicate download callbacks. Each search verifies that the stub received a result button; HTTP 200 alone is insufficient. Synthetic IDs are random across generators and the stub consumes callback records. The short CI run checks the upper bound of 20 active jobs; it does not certify 15,000 requests per second or real media delivery.

```text
docker compose --env-file loadtest/.env.example -p music-bot-loadtest -f compose.yaml -f compose.loadtest.yaml --profile loadtest run --build --rm locust
docker compose --env-file loadtest/.env.example -p music-bot-loadtest -f compose.yaml -f compose.loadtest.yaml --profile loadtest down --volumes
```

Set `LOAD_USERS`, `LOAD_SPAWN_RATE`, `LOAD_RUN_TIME` and `LOAD_PROFILE=cold` in a separate copy of the load-test env file for manual profiles. A 15,000 RPS evaluation needs multiple Locust generators and recorded generator CPU, webhook p95/p99, provider quotas, Redis memory, PostgreSQL connections and RabbitMQ backlog. See [docs/architecture.md](docs/architecture.md) for capacity assumptions and [docs/audit.md](docs/audit.md) for audit evidence and verification limits.
