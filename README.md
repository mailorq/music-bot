# music bot

Telegram bot for searching YouTube Music, SoundCloud, Spotify, iTunes and Bandcamp tracks or accepting one direct track link from those sources and YouTube. Search results provide "open track" and "download mp3" actions. A direct link skips search and creates a download job. Spotify and SoundCloud share links are resolved into canonical track URLs before metadata lookup. A successful empty YouTube Music search triggers a bounded YouTube search. The bot sends MP3 files with available artwork. Python 3.14, aiogram, PostgreSQL, two Redis instances, RabbitMQ and Celery run in Docker Compose.

## Architecture

```text
telegram update
      |
      v
aiogram bot (polling or webhook, :8080)
      |-- query or strict direct url parsing; callback validation
      |-- Spotify locale removal; Apple country/song ID normalization
      |-- spotify.link -> bounded Spotify oEmbed -> canonical track ID
      |-- on.soundcloud.com -> one HEAD -> canonical public track URL
      |-- shared per-host slots and circuit breakers
      |-- redis-rate: atomic quotas and callback reservations
      |-- redis-cache: search cache and 300-second result sessions
      |-- warmed sdk children: ytmusicapi, spotipy, soundcloud-v2 (one per sdk)
      |-- one shared metadata extractor slot (Bandcamp, YouTube, direct)
      |-- iTunes Search API and bounded Bandcamp subprocess
      |-- ytsearch fallback in a four-second child process
      |-- direct metadata: apple lookup, spotify, soundcloud, yt-dlp child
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
                         |-- 450-second media child and parent-death process guard
                         |-- 512 MiB tmpfs and orphan cleanup
                         +--> telegram sendAudio

bot metrics --> prometheus --> grafana
app log files --> alloy --> loki --> grafana
```

The bot separates title queries from URLs before catalog search. Search results use 300-second result sessions; the direct link path resolves one track and skips the session. Both paths reserve a download token and write a PostgreSQL job. Beat schedules the dispatcher on a separate control queue. The dispatcher publishes due job IDs to the media queue; the worker claims each row under a transaction and sends the MP3. The database row is the dispatch record. No separate gRPC service is deployed; the only remote APIs use HTTPS.

Release boundaries, current evidence, and remaining acceptance gates are tracked in [release-scope.md](docs/release-scope.md).

## Tech stack

| Layer | Technology |
|---|---|
| Frontend | Telegram messages, inline buttons and track links; no local web frontend |
| Backend | Python 3.14, aiogram 3.31, Pydantic, SQLAlchemy 2, Celery, httpx, ytmusicapi, spotipy, soundcloud-v2, yt-dlp, iTunes REST |
| Storage | PostgreSQL 18; Redis 8 for quotas; Redis 8 for cache and result sessions; RabbitMQ 4 |
| Infra | Docker Compose, ffmpeg with libmp3lame, Deno and yt-dlp-ejs, concurrent-log-handler, Prometheus, Grafana, Loki, Alloy |
| Quality | pytest, ruff, strict mypy, Alembic, Locust, GitHub Actions |

Spotify and iTunes supply metadata, not an audio stream. Their MP3 path searches YouTube by title and artist, requires meaningful tokens in both fields and rejects candidate titles with unexplained extra tokens. This can reject valid titles with additional context and cannot prove audio identity. The [keyless iTunes Search API](https://developer.apple.com/library/archive/documentation/AudioVideo/Conceptual/iTuneSearchAPI/Searching.html) documents an approximate 20-call-per-minute limit. Bandcamp uses a public, undocumented search endpoint without cookies or account tokens; the [official Bandcamp API](https://bandcamp.com/developer) does not expose public catalog search, while [yt-dlp supports direct track pages](https://github.com/yt-dlp/yt-dlp/blob/master/yt_dlp/extractor/bandcamp.py). Search may lose this provider if the endpoint changes. Provider APIs, quotas and source availability remain external dependencies.

## Security

### Accounts

- Telegram identity is `from_user.id` from a bot update. There is no account database, WebApp InitData, role model, admin endpoint or FSM.
- Webhook mode validates `X-Telegram-Bot-Api-Secret-Token` with aiogram's constant-time comparison. The secret has 32-256 ASCII letters, digits, `_` or `-`. Polling mode does not expose a webhook.
- A 12-character result token is an HMAC-SHA-256 of the Telegram user, chat and message IDs using the bot secret. Redis stores the first result set for 300 seconds; a replay of the same update reuses its buttons. Callback lookup checks the stored owner and result index. A callback cannot supply an audio URL.
- SHA-256 hashes the normalized query in cache keys and the user/token/index tuple in the job key. These hashes are identifiers, not authentication. WebApp InitData is not used.

### Abuse control

- Redis Lua token buckets are atomic across bot replicas. An ingress message gets 6 tokens per 10 seconds; searches get 3 per 10 seconds and 30 per hour; callbacks get 10 per 10 seconds; download attempts get 2 per minute and 5 per hour per user plus 20 per second globally. A request-key reservation makes replay consume one download token. A confirmed full queue or failure before database insert refunds the reservation; an ambiguous commit outcome retains it. Cache misses share an upstream budget of 100 per second by default. iTunes receives one global token every four seconds.
- Valid direct links get a separate metadata lookup budget of 3 per 10 seconds per user and 20 per second globally. iTunes direct lookups also use its one-per-four-second global budget after taking a provider slot. Eight direct metadata calls may run in one bot process; admission waits at most 50 ms and the caller waits at most nine seconds. Search, direct metadata and short-link resolution share four concurrent slots per external host in each bot process. Three consecutive provider failures open a 30-second local circuit; an earlier in-flight success cannot close it, and a success after cooldown resets the failure count. Spotify and SoundCloud short-link requests each have a two-second total deadline. PostgreSQL deduplicates active jobs for the same user, provider and track under the admission lock. A new Telegram message can retry a terminal job.
- Synchronous SDK execution uses at most three persistent child processes, one per configured provider. Before polling or webhook admission, a ten-second local warmup requires a strict ready frame; no catalog or token request runs during warmup. Each child serializes search and direct lookup and retains its client/token cache. A failed warmup is logged without disabling successful providers; health checks cover Redis/PostgreSQL and do not certify provider readiness. Search includes lock wait and cold startup in the configured deadline (four seconds by default); SDK direct lookup has an eight-second deadline. Timeout, cancellation or protocol failure kills and reaps the child before releasing capacity. All native metadata extractors share one slot in the 512 MiB / one-CPU bot; their four/eight-second deadlines include waiting for that slot. Cold startup can consume the search budget and return busy.
- PostgreSQL admission permits at most 20 active downloads globally and 2 per user. RabbitMQ limits `music-downloads` to 128 messages and rejects overflow. The separate `music-control` queue holds at most 4 control messages and drops older periodic dispatch requests. Media worker concurrency is 2; the MP3 preparation child has a 450-second wall deadline and the Celery hard task limit is 600 seconds.
- Redis has a one-second connect/read timeout and a 128-connection pool per client. Async PostgreSQL uses a one-second pool wait, three-second connection and command timeouts. Download callbacks hold one of eight database admission slots; status lookup and enqueue have separate two- and three-second deadlines. Webhook processing admits at most 128 concurrent handlers and waits at most 50 ms for a slot. Telegram receives HTTP 503 when that slot budget is exhausted.
- Redis failure closes the affected search, callback and download paths. PostgreSQL failure closes download admission while Redis-backed search can continue. Redis rate counters use a separate 128 MB `noeviction` instance; cache and result sessions use a 256 MB `allkeys-lru` instance. Cache eviction can expire a result session early, so the user must repeat the search.
- The bot does not read `X-Forwarded-For` or `X-Real-IP` and does not derive identity from a client IP. No trusted-proxy hop count or IPv6 /64 grouping is configured. A public TLS ingress may additionally restrict Telegram source CIDRs; that policy is outside this Compose stack and does not replace the webhook secret.

### Input and uploads

- Private-chat title queries are limited to 2-100 characters. The original text and its NFKC form are checked; compatibility symbols, keycap marks, URLs, emoji, control characters, unsupported whitespace and non-text updates do not enter search. Direct URLs are capped at 2048 characters. Only the decorative Apple song/album slug accepts Unicode or strict percent-encoded UTF-8; that slug is discarded before lookup. Other provider paths remain ASCII. Pydantic track and session DTOs forbid unknown fields and unintended coercion. Duration is required within 30-1200 seconds; millisecond fields are checked before integer conversion. Provider payload DTOs ignore unrelated fields and skip malformed records. iTunes ISRC is optional because the keyless Search API does not document it.
- Direct URL parsing requires `https`, exact hosts, no explicit port, URL credentials, fragment, encoded authority or control characters. Percent encoding is rejected outside the Apple display slug; decoded separators, nested percent encoding, invalid UTF-8 and controls are rejected inside it. The parser accepts one track path, strips tracking and playlist query fields, and passes only a canonical URL to providers. `spotify.link` uses a fixed Spotify oEmbed endpoint with redirects disabled, a 16 KiB response limit and exact single-track embed validation. `on.soundcloud.com` receives one body-free HEAD request with redirects disabled; its absolute `Location` must parse as a public SoundCloud track. The redirect target is never fetched directly. Unknown, malformed, phishing, album and playlist URLs receive HTTP 200 without a Telegram reply or provider lookup. Hidden Telegram text links and mixed text containing URL entities cannot enter title search. YouTube, Bandcamp and SoundCloud download metadata is checked again against provider and track identity before media extraction. A playlist-shaped yt-dlp result is rejected even when `noplaylist` is enabled.

| Source | Accepted direct path | Rejected resource |
|---|---|---|
| YouTube Music, YouTube | `music.youtube.com/watch`, `youtube.com/watch`, `m.youtube.com/watch` with one `v=<11-character id>`; `youtu.be/<id>` | Playlist pages and Shorts; `list` and `index` are discarded |
| Spotify | `open.spotify.com/track/<22-character id>`; optional `/intl-xx/` prefix; `spotify.link/<short id>` after oEmbed track validation | Album, playlist, artist, episode and collection, including localized paths |
| Apple Music | `/{country}/song/[slug/]{song id}` or `/{country}/album/[slug/]{album id}?i={song id}`; optional Unicode/encoded slug | Album without a song ID and playlists |
| SoundCloud | `soundcloud.com/{artist}/{track}`; `on.soundcloud.com/{short id}` after one checked redirect | Profiles, sets, playlists, private secret-token links and multi-hop redirects |
| Bandcamp | `{artist}.bandcamp.com/track/{slug}` | Album pages, root artist pages and unmapped custom domains |

Spotify and Apple links resolve metadata first; the worker searches for a matching YouTube audio source under the existing title/artist policy. Apple normalizes to `/{country}/song/{id}` and sends that country to the fixed keyless iTunes Lookup endpoint, with a three-second wall deadline and a 64 KiB decoded response cap. Existing queued Apple album URLs retain their song identity. SoundCloud resolve requires `SOUNDCLOUD_CLIENT_ID`; Spotify requires both client credentials. A valid URL without configured provider credentials receives a temporary-source error. Direct yt-dlp metadata runs in a separate process with an eight-second deadline. The app-level allowlist rejects client-supplied local/private IP forms before external calls. yt-dlp and provider-controlled redirect chains are not pinned to resolved public IP ranges; outbound network policy is required where that trust boundary must be enforced.
- Callback payloads match a fixed action, a 12-character token and one digit. Redis binds the token to the Telegram user. Provider track links and artwork URLs require HTTPS, allowlisted hosts, no URL credentials and no explicit port; the URL returned by yt-dlp metadata is checked again before download.
- Users do not upload files. The worker requires a finite source duration of 30-1200 seconds, limits a source to 100 MiB, artwork to 2 MiB and the final MP3 to 50 MiB. yt-dlp applies a progress bound and an ffmpeg output bound for external downloader formats. The conversion process allows only `file,pipe` input protocols, has a 240-second timeout and discards stderr. `ffprobe` verifies the MP3 codec and duration against source metadata. A malformed cover is dropped and audio conversion is retried once without it. The full media preparation child is terminated after 450 seconds. A native Linux wrapper kills child Python and ffmpeg/ffprobe processes if their parent dies. A replacement worker removes temporary directories left by dead worker PIDs.

### Configuration and perimeter

- Compose requires the bot token and separate PostgreSQL, RabbitMQ, Redis and Grafana passwords. Use URL-safe secrets. The bot receives provider credentials; the worker receives the bot token and broker/database URLs; Beat and migrations do not receive the bot token.
- PostgreSQL, Redis and RabbitMQ are on an internal backend network. The bot and media worker have a separate outbound network for required external APIs. Grafana, Loki, Alloy and Prometheus use an observability network. Only webhook port 8080 and Grafana port 3000 bind to `127.0.0.1`.
- Application containers run as UID 10001 with a read-only root, `cap_drop: ALL`, `no-new-privileges`, a PID limit and bounded memory/CPU. The worker uses a 512 MiB temporary filesystem for media. Alloy reads an application log volume and has no Docker socket mount.
- A public webhook needs an external TLS reverse proxy and a random `WEBHOOK_SECRET`. Compose does not install a public proxy or trust forwarded IP headers. The webhook body limit is 64 KiB. Secrets are passed as container environment values and are visible to a Docker administrator.

## Caching and logging

A normalized query is cached for 60 seconds; an empty successful result for 15 seconds. A Redis fill key in the `noeviction` rate instance coalesces concurrent misses, with a bounded wait by followers. Its TTL is at least 15 seconds and exceeds the configured search deadline by ten seconds to cover surrounding Redis calls. Search data resides in the evictable cache instance. Provider failures return a busy result when no provider succeeds. The global cache-miss quota bounds upstream traffic across replicas. Cache/session eviction affects availability, not callback ownership.

The application sends redacted snapshots to a process-local queue of 1024 records. A QueueListener thread writes JSON to stderr and UTF-8 service files, 10 MiB with three backups. Messages are capped at 4096 characters and permitted extra fields at 128; traceback objects and unrelated payloads are not retained. Enqueue never waits for output. Queue overflow drops the new record and increments local accounting; the listener reports losses after output resumes. Sink/format errors do not print an unsanitized fallback. Bot/parent Prometheus counters expose `music_log_records_dropped_total` and `music_log_sink_errors_total`; prefork children use local accounting and overflow notices because inherited metric mutexes are unsafe.

Concurrent file rotation retains its interprocess lock inside the writer. Celery setup routes task and multiprocessing errors to the queue; each child constructs fresh state after fork and retains inherited sinks without flushing or unlocking them. Graceful shutdown closes admission and waits up to two seconds for the writer. A stalled writer prevents reconfiguration; process exit can lose undrained records. Logs are best effort. Alloy tails bot, worker, dispatcher and Beat files into Loki. Docker rotates container logs at 10 MiB with three files. Loki retention is seven days. Prometheus also collects request outcomes, cache status, provider latency, active provider calls and circuit state. Track titles and raw queries are not logged.

Production stderr output uses its own duplicated descriptor and buffer. A full stderr pipe cannot lock the global `sys.stderr` buffer during interpreter finalization. Only the owning writer closes that duplicate; injected capture streams retain caller ownership. Linux regression tests fill the real pipe and verify bounded process exit.

## Background tasks

| Task | Queue | Trigger |
|---|---|---|
| `music_bot.dispatch_downloads` | `music-control` | Beat every second; selects due PostgreSQL rows in batches of 100 |
| `music_bot.purge_downloads` | `music-control` | Beat every 10 seconds; deletes up to 1,000 terminal rows older than seven days |
| `music_bot.download` | `music-downloads` | Dispatch of a pending job or an expired processing lease |

The dispatch row is marked with a new deadline before publishing. A confirmed publish error schedules a five-second retry; a dispatcher crash or uncertain publish can delay retry up to 120 seconds. Published task messages expire after 125 seconds, limiting duplicate ready messages during a backlog. The worker uses a row lock, an attempt number and a 720-second lease; an old attempt cannot overwrite a newer result. A separate `available_at` prevents an old broker message from bypassing the next retry time. Telegram 429 and 5xx replies retry up to three total attempts, with a bounded `retry_after` delay. Connection failures retry; an uncertain read/write timeout is recorded as `delivery_unknown` without an automatic duplicate send. RabbitMQ uses publisher confirms, late acknowledgements, prefetch 1 and a 600-second hard task limit. An exhausted processing lease sends a best-effort failure notice. Delivery is at least once: Telegram can accept a file before the PostgreSQL status commit fails, and Telegram `sendAudio` provides no idempotency key.

## Architecture decisions

| Where | Problem | Solution | Trade-off |
|---|---|---|---|
| Provider result and `download_jobs.track_data` | External catalogs change independently of download state | Strict `Track` DTO stores provider metadata in Redis and JSONB; relational columns hold job status, attempts and lease | A stored track is a snapshot; a provider link can expire |
| `models.py`, `state.py`, `providers.py` | External JSON and callback state can contain wrong types or extra fields | Validate each boundary with bounded Pydantic DTOs and a fixed callback grammar | A provider field change can discard one malformed result until its adapter is updated |
| `providers.py`, `download.py` - iTunes | The keyless Search API supplies metadata but not audio or guaranteed ISRC | Parse bounded iTunes results, keep ISRC optional, search YouTube audio by artist and title at download time | Apple quota and title matching can limit delivery; no proof of recording identity |
| `providers.py`, `bandcamp_search.py` - Bandcamp | Public search has no documented stable catalog API and sequential metadata calls can exceed the request deadline | Use unauthenticated public autocomplete and yt-dlp inside a subprocess with a four-second wall deadline; validate direct track pages | Search can break after an upstream change; each miss starts one Python process |
| `search.py` - YouTube fallback | YouTube Music can return no songs for live or remix queries; yt-dlp has no whole-operation deadline | Run one `ytsearch` in a child process with a four-second wall limit after a successful empty Music result | A subset of empty searches adds a Python process and one YouTube request; provider errors do not trigger fallback |
| `models.py`, `download.py`, `worker.py` - duration | Twenty-minute sources can exceed former DTO and conversion limits | Require 30-1200 seconds in DTO and source metadata; cap ffmpeg at 1200 seconds, allow 240 seconds conversion and a 600-second task | Two workers can use about 304 MiB of nominal source/output/artwork data within 512 MiB tmpfs; this needs measured headroom for fragments and slow encodes |
| `db.py`, `worker.py` | Commit and broker publish cannot be atomic; a failed publish can wait 120 seconds and repeat messages can fill the queue | The job row acts as an outbox; a known publish error retries after five seconds and broker messages expire after 125 seconds | An uncertain publish or crash still waits up to 120 seconds; dispatch remains at least once |
| `url_parser.py`, `main.py` - direct links | A user URL can reach an extractor or accidentally enter text search | Classify URL-shaped input first; accept exact host and single-track paths, canonicalize identity parameters and silently drop untrusted links | Short links outside the allowlist and unusual valid URLs require the user to use a canonical source link |
| `url_parser.py`, `url_resolver.py` - mobile shares | Mobile links lack a canonical track ID at ingress | Normalize strict `m.youtube.com/watch`; resolve `spotify.link` through fixed Spotify oEmbed; accept one `on.soundcloud.com` HEAD redirect only when `Location` is an exact public track path | Each short link adds one bounded HTTPS call; SoundCloud HEAD behavior is not documented as a stable API |
| `url_parser.py`, `direct.py` - localized links | Locale prefixes and localized slugs can hide a valid track ID; default Apple lookup changes storefront | Strip Spotify's two-letter locale prefix; normalize validated Apple paths to country/song ID and pass country to bounded lookup | Display slugs are discarded; catalog availability and audio matching remain external limits |
| `native/ffmpeg_guard.c`, CI - Python children | Original wrapper `argv[0]` makes Python lose its virtualenv | Set `argv[0]` to the selected interpreter before `execv`; test guarded package imports and virtualenv prefix | Fixed image paths require a container regression gate |
| External share domains | Bandcamp custom domains and YouTube Shorts do not establish a verified music track within the current allowlist | Keep custom domains and Shorts outside direct ingestion | Some legitimate shares require a canonical track link |
| `direct.py`, `direct_extract.py` - metadata | Direct links need track identity and duration before queue admission | Resolve metadata with eight slots, bounded network deadlines and an isolated yt-dlp child; recheck identity before and after worker extraction | Provider API drift and upstream quotas can reject otherwise valid tracks |
| `db.py`, `state.py` - direct replay | Replayed messages or simultaneous links can create duplicate jobs | Hash user/chat/message for exact replay; reserve tokens with Redis Lua and deduplicate active user/provider/track rows under the PostgreSQL admission lock | A terminal job needs a fresh Telegram message to retry; admission remains serialized |
| `db.py`, `worker.py` | A delayed broker message can ignore a Telegram retry deadline | Separate `available_at` from the dispatch lease; the worker checks it under a row lock | One more state field and migration |
| `worker.py`, RabbitMQ | Slow media tasks can block periodic dispatch messages | A dedicated `music-control` queue and one dispatcher worker feed the bounded media queue | One more container process and queue |
| `db.py`, `worker.py` | Terminal jobs retain user IDs and metadata indefinitely | Purge `sent` and `failed` rows older than seven days in indexed batches at a rate above admission capacity | Old job status is unavailable after retention; cleanup can lag during a database outage |
| `logging_config.py`, Alloy | Output I/O and rotation locks can block event loop handlers; prefork inherits a queue without its writer | Bounded process-local queue, writer-owned sinks, fresh child state and stable Alloy file targets | Overflow drops new records; a stuck sink stops output and a two-second drain can leave an undelivered tail |
| `queue.py` - Celery control/events | RabbitMQ 4.3 rejects default transient non-exclusive queues, causing worker reconnect loops | Require Celery 5.6 and use exclusive pidbox/reply/event queues; retain durable shared work queues | Temporary management queues belong to one connection and require unique worker hostnames |
| `db.py`, `state.py`, `main.py` | Parallel callbacks can bypass capacity, debit quota twice or update stale attempts | PostgreSQL advisory admission lock, row locks and attempt fencing; Redis Lua request-key reservation and HMAC message token | Download admission serializes at the database; a quota reservation on an ambiguous database outcome is retained |
| `state.py`, `main.py` | Cache expiry can fan out identical provider calls | Fill key on noeviction Redis, short negative cache and global upstream quota | A follower can receive busy when the leader fails or the wait expires |
| `main.py`, Redis | A missing limiter can turn failure into unlimited work | Search, callback and download admission fail closed; the data cache may evict entries | Redis outages interrupt user actions until recovery |
| `search.py`, `direct.py`, `provider_gate.py` | Search and direct metadata can overload the same upstream independently | Share host admission slots and a 30-second circuit; serialize each synchronous SDK in its own child | SDK execution is one call per provider; replicated bots multiply local capacity |
| `sdk_provider.py`, `sdk_worker.py`, `search.py`, `direct.py` | Cancelling a thread cannot terminate a stuck SDK or guarantee shutdown | One persistent guarded child per SDK; ten-second startup warmup; share search/direct clients; terminate and reap on timeout, cancellation or invalid IPC | Three children consume memory; startup waits for readiness; recreating a killed child consumes its request budget and loses cached tokens |
| `main.py`, `processes.py` | Parallel extractor initialization approaches the bot memory limit | Share one metadata extractor slot across Bandcamp, YouTube fallback and direct extraction; include queue wait in the deadline | Reduced uncached metadata throughput; higher parallelism requires measured memory headroom |
| `search.py` - provider admission | The iTunes token can be spent while its local provider slot is unavailable; an empty partial result can be cached as no match | Acquire the slot before spending the shared token, bound admission by the remaining deadline and treat incomplete empty searches as busy | A partial outage returns busy instead of a definitive empty result |
| `providers.py` - SoundCloud | The client owns thread-local curl sessions | Create and close the session within the same provider call | Repeated searches pay client setup cost |
| `native/ffmpeg_guard.c`, `worker.py`, `media_job.py` | yt-dlp has no whole-operation timeout and a killed worker can leave child processes running | Run media preparation in a 450-second child; Linux parent-death signals kill the Python child and codec; the next worker removes abandoned directories | Two extra Python child processes consume memory under load; the wrapper is Linux-specific |
| `download.py` | Spotify and iTunes metadata do not identify a YouTube audio file | Require meaningful artist and title tokens, exact token correspondence except limited presentation terms, then verify the URL | Valid titles with extra context can be rejected; title equality cannot prove audio identity |
| `main.py`, `db.py` | PostgreSQL degradation can fill webhook slots with download callbacks | Eight callback DB slots and explicit pool, connection, command and operation deadlines | Download requests fail quickly during database failure while Redis-only search remains available |
| Internal transport | Current search has no separate service and media jobs require durable dispatch | Keep in-process search and PostgreSQL outbox with RabbitMQ; no gRPC contract or server is deployed | Independent provider scaling would require a measured boundary and a versioned RPC contract |
| Broker choice | PostgreSQL already stores the durable queue while Celery, Beat and RabbitMQ add processes and a second delivery state for two media slots | Retain Celery for its prefork hard limit until a PostgreSQL worker proves equivalent crash recovery and lower measured cost; do not replace RabbitMQ with Kafka | RabbitMQ remains a single-node failure domain; current actual memory and latency overhead are not measured |
| Direct URL parser | Parsing is bounded string and regex work; provider calls and media processing dominate latency | Keep parsing in Python and use native ffmpeg/libmp3lame for transcoding; do not add a Rust or gRPC service without measured CPU or network saturation | Python remains the ingress runtime; a later split would require contracts and deployment work |

## Capacity

The [container load gate on `c02e054`](https://github.com/mailorq/music-bot/actions/runs/36447660705) completed 819 webhook POSTs in about 20 seconds, about 41 per second, with ten Locust users, synthetic providers, a Telegram stub and no media delivery. Its 1,507 aggregate HTTP requests include 688 local stub GETs; aggregate p95 was 11 ms, p99 was 28 ms and no HTTP assertion failed. Of 152 valid direct-link requests, six created a job, two reused an active job and 144 received explicit queue backpressure. The deterministic smoke and other load tasks had already occupied the 20-job admission budget, while the media worker was disabled. These are regression and saturation observations, not a 15,000 RPS measurement. At 128 concurrent webhook slots, one bot replica would need mean slot occupancy at or below 8.53 ms to complete 15,000 requests per second. The 100-per-second upstream search quota would require at least 99.33% cache hits for 15,000 searches per second. Two media worker slots complete at most `2 / mean task seconds` jobs per second; at 60 seconds per task this is 120 per hour. Tasks that reach the 600-second hard limit may fail rather than complete. The 128 MiB rate Redis cannot retain an hour of per-user counters for 15,000 distinct users per second.

Near-term measurement priorities are provider cold-start and queue wait, complete media job duration, worker cgroup RSS, Redis memory, database admission wait, and RabbitMQ ready/unacknowledged depth. The 512 MiB media tmpfs counts against the worker's 1 GiB memory limit; two jobs can nominally use 304 MiB for source, output and artwork before process memory and fragments. Message expiration bounds repeated ready messages but does not remove a 720-second processing lease after an abrupt worker loss. [RabbitMQ acknowledgements and publisher confirms](https://www.rabbitmq.com/docs/confirms) protect broker handoff; they do not increase worker throughput. [Celery lists RabbitMQ as a stable broker and Kafka as experimental](https://docs.celeryq.dev/en/stable/getting-started/backends-and-brokers/). gRPC would add a service boundary to in-process search and would not replace durable job dispatch. The current transport decision is to retain RabbitMQ and avoid gRPC and Kafka until profiling identifies a workload they solve. Detailed assumptions are in [docs/architecture.md](docs/architecture.md).

Celery, Beat and RabbitMQ are operationally expensive for two media slots, but their actual RSS and queue latency are unmeasured. A replacement should use separate PostgreSQL-polling media processes, `FOR UPDATE SKIP LOCKED`, the current lease and attempt fencing, and a hard child-process deadline. Accept it only after identical workload runs show lower RSS and no worse p95 queue wait, plus broker-off recovery, worker-death and replay tests. An in-process `asyncio.Queue` loses committed jobs on a bot crash. ARQ or SAQ require a persistent Redis instance; both current Redis instances disable persistence.

## Repository layout

```text
.
+-- src/music_bot/
|   +-- main.py             telegram handlers and webhook admission
|   +-- models.py           validated query and track DTOs
|   +-- url_parser.py       canonical direct track URL allowlist
|   +-- url_resolver.py     bounded Spotify and SoundCloud short-link lookup
|   +-- provider_gate.py    shared upstream slots and circuit state
|   +-- direct.py           bounded metadata lookup and child process
|   +-- direct_extract.py   isolated yt-dlp metadata extraction
|   +-- providers.py        catalog adapters and youtube fallback
|   +-- sdk_provider.py     async persistent sdk child ownership
|   +-- sdk_protocol.py     strict bounded request/response DTOs
|   +-- sdk_worker.py       serial synchronous sdk client loop
|   +-- bandcamp_search.py  bounded bandcamp metadata subprocess
|   +-- youtube_search.py   bounded youtube fallback subprocess
|   +-- search.py           bounded provider fan-out and ranking
|   +-- state.py            redis sessions, cache and atomic reservations
|   +-- db.py               jobs, admission, locks and dispatch state
|   +-- worker.py           celery dispatch and mp3 delivery
|   +-- media_job.py        bounded mp3 preparation child
|   +-- processes.py        guarded python child command
|   +-- download.py         yt-dlp, ffmpeg and artwork handling
|   +-- queue.py            rabbitmq queue configuration
|   +-- logging_config.py   bounded queue, redaction and concurrent log rotation
+-- migrations/             alembic schema changes
+-- tests/                  unit and service integration tests
+-- loadtest/               synthetic providers, telegram stub, locust and opt-in live checks
+-- native/                 ffmpeg parent-death guard
+-- observability/          prometheus, loki, alloy and grafana config
+-- docs/                   design limits and audit record
+-- Dockerfile
+-- compose.yaml
+-- compose.loadtest.yaml
+-- compose.ci.yaml
+-- compose.integration.yaml
+-- pyproject.toml
+-- uv.lock
+-- .github/workflows/ci.yml
+-- .github/actions/prepare-docker/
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
| `UPSTREAM_SEARCH_PER_SECOND` | Global cache-miss quota, default 100; iTunes separately receives one token every four seconds |
| `SEARCH_TIMEOUT_SECONDS`, `MAX_SEARCH_RESULTS` | Total provider deadline, default 4 seconds; result cap, default 5 |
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

Integration tests require PostgreSQL, Redis and RabbitMQ with the `TEST_DATABASE_URL`, `TEST_DATABASE_SYNC_URL`, `TEST_REDIS_URL` and `TEST_RABBITMQ_URL` variables. Run `uv run alembic upgrade head`, then `uv run pytest -q -m integration`. CI runs both suites, an offline migration check, Compose and Alloy configuration validation, image import, real ffmpeg MP3 and parent-death smoke tests for codec and Python children, plus a worker/dispatcher/Beat Compose runtime smoke test. Live provider requests and a real Telegram token are not part of CI.

CI uses Ubuntu 24.04 and prepares Docker before starting test services. Public pulls use a fresh Docker client config for each job. The runner keeps its existing daemon settings and adds the [official Google Docker Hub cache](https://docs.cloud.google.com/artifact-registry/docs/pull-cached-dockerhub-images). Upstream image pulls have three attempts with a 120-second timeout each and a ten-minute preparation limit; test failures fail the job. Cache misses fall back to Docker Hub, and cached tags are not guaranteed to remain available. Quality and load jobs each build one app image, then `compose.ci.yaml` selects it for all app services and the Telegram stub. Host integration tests add `compose.integration.yaml`, which enables a normal bridge and binds PostgreSQL 25432, Redis 26379, and RabbitMQ 25672 to `127.0.0.1`. A TCP gate checks those ports before migration. Quality and load tests retain the internal backend network without datastore host ports. All jobs clean up their isolated Compose project.

Logging tests cover full queues, stuck/erroring sinks, interpreter exit, redaction before truncation and Celery routing. Linux tests fork while holding the parent's rotation and metric locks; these cases are skipped on Windows. The Compose gate delivers a real maintenance task to the prefork worker and validates JSON files for all three services. Container startup alone does not prove task consumption. `uv run python loadtest/logging_probe.py` compares event-loop lag for ten records with a synthetic 20 ms sink delay; it does not measure production throughput.

CI also imports the extractor and media modules through `python-guard` in a non-root read-only container and asserts the virtualenv prefix. Importing only stdlib modules cannot detect a lost virtualenv.

The same gate exercises the async Python child helper through the native guard. Process tests verify timeout, startup cancellation, repeated cancellation, shutdown, queued-call isolation, bounded IPC, response identity, nonzero exit and recreation. The SDK resource smoke uses network isolation, 512 MiB, one CPU and real SDK/extractor initialization with offline metadata and authentication. It checks token reuse, stuck-call termination, descriptor cleanup and a peak below 90% of the container limit. The probe uses production ten-second warmup followed by the default four-second search deadline. Raw HTTP/JSON allocations inside third-party SDKs and sustained network load remain separate capacity checks.

Live checks are opt-in and send sequential requests to public provider endpoints:

```text
uv run python loadtest/live_sources.py --output tmp/live-sources.json
uv run python loadtest/live_sources.py --download-bandcamp --output tmp/live-sources.json
```

The corpus covers 17 positive input variants, four real short-link checks and 12 rejected inputs. Equivalent URLs share one metadata lookup. The audio option checks the public Bandcamp sample through the production downloader and records MP3 tags, artwork and temporary-directory cleanup; ffmpeg and ffprobe must be installed. Supply Spotify and SoundCloud credentials as environment variables. Missing credentials are recorded as `skipped`, never `passed`; a zero exit code does not certify skipped SDK paths. URLs, fixtures and results are public data. Current evidence is in [docs/live-links.md](docs/live-links.md).

## Load testing

The containerized Locust scenario uses the real webhook handler, database and Redis with deterministic catalog and direct metadata providers and a local Telegram Bot API stub. The test overlay removes the bot's outbound network and disables media delivery by default. A deterministic smoke verifies 15 accepted URL forms from six providers, including localized Spotify and Apple paths, silent phishing and album/set rejection, a wrong webhook secret and exact-message replay. Locust mixes hot-cache reads, catalog routes, direct links, invalid secrets and callback/direct replay. The stub verifies result buttons, source labels and direct responses; Locust records new direct jobs, duplicates and queue backpressure separately, since HTTP 200 alone does not establish admission. CI checks 1-20 active jobs, six distinct direct providers, no duplicate active user/provider/track rows and manual outbox dispatch to a ready RabbitMQ media queue. The short run does not certify 15,000 requests per second, long-run memory stability or real media delivery.

```text
docker compose --env-file loadtest/.env.example -p music-bot-loadtest -f compose.yaml -f compose.loadtest.yaml --profile loadtest run --build --rm locust
docker compose --env-file loadtest/.env.example -p music-bot-loadtest -f compose.yaml -f compose.loadtest.yaml --profile loadtest down --volumes
```

Set `LOAD_USERS`, `LOAD_SPAWN_RATE`, `LOAD_RUN_TIME` and `LOAD_PROFILE=cold` in a separate copy of the load-test env file for manual profiles. A 15,000 RPS evaluation needs multiple Locust generators and recorded generator CPU, webhook p95/p99, provider quotas, Redis memory, PostgreSQL connections and RabbitMQ backlog. See [docs/architecture.md](docs/architecture.md) for capacity assumptions and [docs/audit.md](docs/audit.md) for audit evidence and verification limits.
