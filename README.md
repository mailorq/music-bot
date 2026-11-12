# music bot

Telegram bot for music search and downloads from single-track links. Search covers YouTube Music, YouTube fallback, Apple Music and configured Spotify and SoundCloud catalogs. Bandcamp supports direct track links. Search results provide open-track and download actions. Direct links create a download job without a result session. Spotify and iTunes supply metadata; audio is matched on YouTube by artist, title and duration. Output preserves compatible source audio, includes available artwork and stays within 30-1200 seconds and 50,000,000 bytes.

Bot messages and buttons are in English. Track titles and artist names retain their original language.

Track tags belong to the original catalog entry. Available metadata includes artist and album credits, release date precision, track/disc numbers, explicit flag and ISRC. Missing optional fields remain absent. Downloaded source tags and chapters are discarded before catalog tags are written; an exact `release_date` tag preserves partial dates in ID3v2.3 files.

## Architecture

```text
telegram webhook or polling
          |
          v
aiogram bot
  |-- strict text, URL and callback validation
  |-- redis-rate: atomic quotas and reservations
  |-- redis-cache: catalog cache and result sessions
  |-- provider host gates and circuit breakers
  |-- guarded SDK children; bounded HTTP and yt-dlp metadata
  |
  v
postgresql download_jobs (durable state and outbox)
  ^                   |
  |                   v
celery beat -> dispatcher -> rabbitmq music-downloads
                              |
                              v
                       media worker (2 slots)
                         |-- yt-dlp
                         |-- native copy/remux, FLAC or libmp3lame; ffprobe
                         |-- durable delivery-start marker
                         +-- Telegram sendAudio

bot metrics -> prometheus -> grafana
service logs -> alloy -> loki -> grafana
```

One Compose host contains one bot, two media slots and single datastore instances. PostgreSQL is the authority for job status. RabbitMQ carries job IDs; expired messages can be reconstructed from due rows. There is no gRPC service or Kafka transport. Host-level failover requires a separate deployment.

## Tech stack

| Layer | Technology |
|---|---|
| Frontend | Telegram private messages and inline actions |
| Backend | Python 3.14, aiogram, Pydantic, SQLAlchemy, Celery, httpx |
| Providers | ytmusicapi, spotipy, soundcloud-v2, iTunes REST, yt-dlp |
| Media metadata | Mutagen for M4A freeform tags; FFmpeg for catalog tags and artwork |
| Storage | PostgreSQL 18, Redis 8 for rate limits, Redis 8 for cache, RabbitMQ 4 |
| Infra | Docker Compose, ffmpeg/libmp3lame, Deno/EJS, Prometheus, Grafana, Loki, Alloy |
| Quality | pytest, Ruff, strict mypy, Alembic, Locust, GitHub Actions |

SoundCloud uses an unofficial frontend API. Provider availability, credentials and platform quotas constrain catalog results. Artist/title matching with a duration tolerance of five seconds or two percent, whichever is greater, cannot prove recording identity and may reject valid variants. The keyless iTunes API has no documented ISRC field; ISRC remains optional.

## Audio output

| Actual source | Automatic output |
|---|---|
| Compatible mono/stereo MP3 | MP3 stream copy |
| Mono/stereo AAC-LC up to 96 kHz | M4A remux without audio encoding |
| Native FLAC at 16/24/32 bits | FLAC stream copy when enabled |
| Integer PCM16/24 or ALAC16/24 | FLAC at compression level 5 when enabled |
| Opus, Vorbis or incompatible supported lossy profile | MP3 at a 320 kbps target |
| Lossless with FLAC disabled | MP3 at a 320 kbps target |
| Explicit smaller-file request | MP3 at a 128 kbps target |

Actual codecs come from ffprobe, not file extensions. Automatic mode rejects unsupported PCM32 and floating-point PCM instead of silently reducing precision. Compatible copy/lossless paths preserve sample rate and channels; MP3 conversion uses a supported rate no higher than the source and at most two channels. yt-dlp retains its preferred eligible source; a compatible alternative can replace Opus only within a known equal provider quality tier with matching measured dimensions and preferences. This does not establish perceptual equivalence between lossy codecs.

All outputs use `sendAudio`; document and voice delivery are absent. The [documented Telegram contract](https://core.telegram.org/bots/api#sendaudio) covers MP3 and M4A. FLAC delivery requires `FLAC_DELIVERY_ENABLED=true` and client acceptance for the deployment. The default is false. A rejected or uncertain FLAC upload does not trigger a second MP3 upload.

Final tags, embedded JPEG artwork and M4A freeform tags precede the 50,000,000-byte check. Oversized artwork is reduced before a lossy size fallback when artwork alone accounts for the overflow. Oversized lossless/copy output falls back to MP3 320, then 256 if required. Candidates are deleted before replacement. Files are never made to fit by truncating duration or stopping the muxer at a byte limit.

A delivered automatic file offers `Smaller file` only when a 128 kbps estimate saves at least 20 percent and 256 KiB. Preparation checks the actual reduction again; an already compact source produces a notice without another audio upload. The action re-extracts the bounded source using the original catalog snapshot. Parent job ownership, chat, successful delivery, eligibility and seven-day retention are checked in PostgreSQL before reserving quota. Replayed clicks share one durable request key and use the same rate limits as normal downloads.

## Security

### Accounts

Telegram identity comes from `from_user.id`; there is no local account system, WebApp or admin API. Webhooks require a 32-256 character secret verified by aiogram. A result token uses HMAC-SHA-256 over user/chat/message IDs. Stored result ownership and index are checked before callback processing. The result session lasts 300 seconds.

### Abuse control

| Boundary | Limit |
|---|---|
| Messages | 6 per 10 seconds per user |
| Search | 3 per 10 seconds and 30 per hour per user |
| Callbacks | 10 per 10 seconds per user |
| Downloads | 2 per minute and 5 per hour per user; 20 per second globally |
| Direct metadata | 3 per 10 seconds per user; 20 per second globally |
| iTunes | One global call per four seconds |
| Active jobs | 20 globally, 2 per user |
| Webhooks | 128 concurrent handlers; immediate overload rejection; 64 KiB uncompressed body and a five-second body read deadline |
| Database admission | 8 handlers; 100 ms admission wait |

The database admission slot is released before sending the Telegram acknowledgement. A failed acknowledgement does not refund a committed job. Redis Lua reservations spend download quotas atomically. Replayed request keys share a reservation. Confirmed admission rejection refunds it; an ambiguous database commit retains it. Redis failure closes affected paths. Cache misses share a 100-per-second upstream budget. YouTube, Spotify and SoundCloud each admit one concurrent path; other provider hosts admit four. Search, direct lookup and short-link resolution share each host's gate. Three provider failures open its circuit for 30 seconds. Local capacity rejection and caller cancellation do not change the failure count.

Each synchronous SDK has one persistent child and executes one operation at a time. Local startup has a ten-second budget; search has four seconds and SDK direct lookup eight seconds. Timeout/cancellation reaps the child before capacity is reused. YouTube fallback and direct extractors share one metadata slot. An occupied metadata slot rejects new extraction immediately as busy without changing circuit state. Raw SDK response allocations remain subject to the bot cgroup.

Provider HTTP errors, child transport failures and extractor failures count toward circuit opening. Direct Spotify lookups treat HTTP 400/404 as an invalid or missing track; SoundCloud lookups treat HTTP 404 the same way. These rejections do not open the circuit. A valid empty response and a confirmed invalid track remain separate outcomes. YouTube fallback reads flat search entries without expanding each video; the downloader performs full extraction before fetching audio.

### Input and uploads

Title queries contain 2-100 validated characters; emoji, controls, unsupported whitespace, compatibility characters and URL entities do not enter search. URLs contain at most 2048 characters and eight query fields. Track DTOs are strict, reject extra fields and enforce 30-1200 seconds.

Direct input requires HTTPS, exact approved hosts, no credentials, explicit port, fragment or encoded authority. Unknown, malformed, album, playlist and phishing input is silently acknowledged without provider work. Playlist and tracking parameters are discarded. Unicode/encoded Apple display slugs are validated then removed.

| Source | Accepted path |
|---|---|
| YouTube Music / YouTube | `watch?v=<11-character id>` on music, www, bare or mobile hosts; `youtu.be/<id>` |
| Spotify | `/track/<22-character id>`, optional `/intl-xx/`; `spotify.link/<id>` after fixed oEmbed validation |
| Apple Music | `/{country}/song/[slug/]{id}`; album path requires `?i={song id}` |
| SoundCloud | Public artist/track path on bare, `www` or `m` hosts, normalized to `soundcloud.com`; `on.soundcloud.com` requires one canonical-track HEAD redirect |
| Bandcamp | `{artist}.bandcamp.com/track/<slug>` |

Short-link calls have two-second deadlines and do not follow arbitrary redirects. Spotify oEmbed responses are bounded to 16 KiB. Apple HTTP responses are bounded to 64 KiB. Provider identity and playlist-shaped extractor results are checked before media work. Shorts links, sets, private tracks and arbitrary Bandcamp custom domains are outside the contract.

The media child has a 450-second wall deadline; Celery has a 600-second hard limit. Source, completed output and artwork limits are 100 MiB, 50,000,000 bytes and 2 MiB. Catalog audio selection has a shared 12-second deadline. Artwork fetching and probing have a separate 12-second total deadline, three-second HTTP timeouts and a five-second probe timeout. Artwork requires identity HTTP encoding, a matching JPEG/PNG/WebP signature, at most 2048 pixels per dimension and a restricted native image demuxer/decoder. ffmpeg accepts local file/pipe protocols for conversion. Artwork normalization and thumbnail generation each have a five-second timeout. Embedded artwork is one normalized JPEG; the separate upload thumbnail is JPEG, at most 320x320 pixels and below 200,000 bytes. Artwork failure permits an audio-only output within the media deadline. Native probes are bounded to 8 KiB, decoding checks to 90 seconds per pass and conversion to 240 seconds per attempt; the shared 450-second deadline bounds all retries.

Source and final duration checks use complete native decoding with strict error handling. Accurate stream timestamps take precedence over rounded container duration. MP3/AAC may include at most two codec frames of encoder padding (1152/1024 samples per frame). Raw ADTS duration estimates are replaced by the decoded sample count. Declared and decoded sample completion must agree for other containers; catalog matching tolerance cannot admit an incomplete file. The upload duration is supplied explicitly from the verified result.

### Configuration and perimeter

Application containers run as UID 10001 with read-only rootfs, dropped capabilities, no-new-privileges, an init process and PID/CPU/memory bounds. Dependencies are installed at build time; the runtime image excludes pip and ensurepip. A native Linux supervisor owns Python, Deno, ffmpeg and ffprobe process groups. Parent-death signals stop owned work when its caller dies; the supervisor reaps descendants before returning. Startup and cleanup finish before metadata capacity is released, including cancellation during launch. These processes share the service privilege and network boundary.

PostgreSQL bootstrap/migration uses `music`; bot and Celery use the separate non-superuser `music_runtime` login with job-table DML grants and a different password. Existing volumes require explicit role provisioning. Stores have no production host ports. Webhook and Grafana bindings use loopback. Redis has no persistence: rate storage uses 128 MiB/noeviction, cache uses 256 MiB/allkeys-lru.

The bot does not derive identity from forwarded IP headers. Public webhook TLS and optional Telegram source-CIDR restrictions belong to the ingress deployment. HTTP clients and SDK sessions ignore environment proxy routes. Owned Python children inherit only runtime paths, locale, temporary directories and certificate settings. Configured provider credentials travel to the corresponding SDK over its initialization pipe. Public deployments use the namespace policy below or an equivalent verified network control to constrain redirects and DNS destinations. Images use tags; deployments requiring reproducible supply-chain controls must pin approved digests and run image vulnerability scans; CI checks locked Python dependencies against known advisories.

### Outbound network policy

`compose.egress.yaml` adds fail-closed startup and namespace-local nftables rules for bot and worker on rootful Linux Docker. Base Compose alone does not enable these rules. Application UID 10001 retains zero capabilities. Each one-shot policy helper has only `NET_ADMIN`, shares the protected namespace, writes a root-owned readiness record and exits; no Docker socket or host firewall access is mounted.

The output policy runs before Docker DNS DNAT. It permits Docker DNS, exact configured upstream DNS endpoints on port 53 for daemon-owned UID 0 sockets, role-specific backend IP/port pairs and public TCP 80/443. Private, loopback, link-local, shared, multicast, documentation and reserved IPv4 destinations are denied outside explicit exceptions. IPv6 permits global unicast within 2000::/3 except special ranges; transition prefixes, ULA and loopback are denied. Narrow IPv6 neighbor discovery remains available. Inbound webhook/metrics reply traffic is permitted without grandfathering outbound connections.

| Role | Private TCP exceptions |
|---|---|
| Bot | PostgreSQL 5432; both Redis stores 6379 |
| Worker | PostgreSQL 5432; RabbitMQ 5672 |

SDK and media descendants share their owner's exceptions. This is destination filtering, not an HTTP hostname proxy: public port 80 remains available for provider/CDN requests. Backend and DNS exceptions precede optional `EGRESS_DENY_CIDRS`, which restricts additional site-specific public ranges. Configured DNS servers are trusted infrastructure; private DNS addresses are permitted only for the exact daemon-owned DNS exception.

Startup verifies policy version, role, kernel boot ID and network namespace cookie before importing the application. Missing, stale or invalid readiness prevents startup. A recreated namespace requires reapplying the helper; backend IP changes require protected application recreation and rebootstrap. Unsupported kernels, rootless Docker and alternative container runtimes are outside this deployment contract. See [operations](docs/operations.md#namespace-egress) for commands and recovery.

## Caching and logging

Normalized search results expire after 60 seconds; successful empty results after 15 seconds. A Redis fill key coalesces misses with bounded follower wait. Cache eviction can expire result sessions early. Search does not query PostgreSQL.

Telegram dispatch is stateless with FSM middleware disabled. Result sessions and quotas reside in Redis; the bot does not retain per-user conversation records in process memory.

Redacted log snapshots enter a nonblocking queue of 1024 records. One writer owns JSON output and interprocess rotation. Files rotate at 10 MiB with three backups. Shutdown drains for at most two seconds. Overflow, sink failure and forced exit can lose logs. Prefork children create independent writer state. Worker records include queue wait and complete processing duration. Queries, titles and raw provider payloads are not logged.

## Background tasks

| Task | Queue | Trigger |
|---|---|---|
| `music_bot.dispatch_downloads` | `music-control` (4 messages) | Beat every second |
| `music_bot.purge_downloads` | `music-control` | Beat every 10 seconds; terminal retention 7 days |
| `music_bot.media.download` | `music-downloads` (128 messages) | Due outbox rows |

Dispatch commits a 120-second republish deadline before publishing with confirms. Socket writes and confirms have three-second timeouts. A five-second POSIX deadline bounds the complete publication, including connection and declarations; failed connections close without a broker handshake. Synchronous publisher retries are disabled; outbox recovery schedules a five-second retry. Beat discards its cached producer and connection and rebuilds the scheduling heap after publication failures or deadlines, then retries scheduling after one second. Media messages expire after 125 seconds. Durable messages, late acknowledgements and prefetch 1 support broker handoff; PostgreSQL row locks and attempt fencing suppress concurrent duplicate processing.

Worker and dispatcher database scopes share a five-second client budget from pool checkout through transaction cleanup. Expiry closes the psycopg connection without waiting for server cancellation; the pool discards it. Pool checkout is limited to one second, connection attempts to three seconds and server statements to three seconds. A connection attempt started before expiry can extend the scope to eight seconds. System DNS resolution is outside these socket deadlines; use a numeric `hostaddr` when a bounded resolver is unavailable. A lost commit response remains an uncertain outcome.

A worker claims a 720-second lease, prepares media and validates an 8 KiB sidecar with fixed format-derived paths and MIME types. Opened regular audio/thumbnail descriptors pass exact-size checks before the worker commits prepared facts and `delivery_started_at` under the attempt fence. The same descriptors are checked again before POST and remain open through delivery. Connection establishment failures and HTTP 429 may retry up to three attempts. A 429 `retry_after` up to 300 seconds is respected; a longer delay ends the job as `failed/telegram_rate_limited` without a Telegram notification. Retry transitions clear the marker. HTTP 5xx, ambiguous transport outcomes and unusable success responses terminate as `failed/delivery_unknown` without a failure notice or automatic resend. A successful send retries only database persistence. Expired marked claims become unknown; expired unmarked claims can resume.

A crash between the marker commit and POST can leave an unsent track unknown. Telegram provides no shared idempotency key. The bot reports an unknown outcome for operator reconciliation. Recovery procedures are in [operations.md](docs/operations.md).

Messages merged into an active direct download retain their own request keys in PostgreSQL. Each job admits up to 128 aliases and returns a queue-busy response for new aliases at capacity. Replaying admitted messages returns the original job's state after completion as well. These aliases share the job's seven-day terminal retention; a new message can request a completed track again.

## Architecture decisions

| Where | Problem | Solution | Trade-off |
|---|---|---|---|
| Metadata/audio | Spotify and iTunes expose metadata for this integration | Search YouTube Music first, then YouTube after successful empty/rejected results; verify title, artists, version and duration before and after download | Conservative matching can reject valid recordings; metadata cannot prove audio identity |
| Provider runtime | Synchronous SDKs can outlive caller cancellation | Persistent guarded children with strict bounded IPC | Child startup and one-call serialization limit throughput |
| Outbound network | SDKs choose downstream destinations before metadata validation | Optional namespace output ACL and startup gate with one-shot privileged helper | Rootful Linux Docker; exact backend exceptions are shared by children and need rebootstrap after address changes |
| Job admission | Concurrent replay and overload | Redis reservation plus PostgreSQL advisory admission lock | Durable admissions serialize at the configured 20-per-second cap |
| Dispatch | Database and broker do not share a transaction | Job row outbox, publisher confirms and repeated due dispatch | At-least-once messages and delayed recovery |
| Database waits | Server timeouts cannot release a client waiting on lost replies | Shared client budget and connection discard on expiry | Commit outcome can remain unknown; DNS requires a separate bound |
| Delivery | External send and database completion are not atomic | Durable start marker and conservative unknown recovery | Possible abandoned unsent job requires reconciliation |
| Media CPU | Encoding must not block ingress | Native ffmpeg/libmp3lame in isolated worker children | Two slots and upstream downloads bound throughput |
| Audio quality | Re-encoding compatible lossy audio discards information | Actual codec probes, stream copy/remux and bounded lossless conversion | Unsupported high-precision PCM is rejected; compatibility/size conversion is disclosed |
| Output state | Retries must retain the chosen policy | Durable media options and fenced prepared facts separate from catalog Track | Updated workers must precede automatic-mode ingress |
| Compact action | Search sessions expire before delivered files | Parent-owned PostgreSQL action and deterministic request key | Seven-day availability; source extraction can fail |
| Transport | No independent provider-service requirement | RabbitMQ/Celery for durable jobs; local provider adapters | Operational cost of broker and scheduler |

## Repository layout

```text
src/music_bot/
  config.py        runtime settings
  models.py        shared validated track and request DTOs
  bot/
    main.py        resource ownership, startup, webhook and polling
    handlers.py    Telegram messages, callbacks and cached-search orchestration
    views.py       track presentation and inline keyboards
  catalog/         search, metadata adapters and URL validation
    sdk/           guarded provider client, IPC protocol and child entry point
  storage/         PostgreSQL jobs and Redis quotas, cache and sessions
  jobs/
    admission.py   bounded quota reservation and durable job admission
    worker.py      Celery tasks and bounded outbox publication
  media/           downloading, conversion and media child entry point
  runtime/         process management, structured logging and metrics
tests/
  unit/            tests grouped by application package
  integration/     real PostgreSQL, Redis and RabbitMQ checks
loadtest/
  fixtures/        deterministic catalogs, Telegram stub and fixture worker
  scenarios/       direct flow, delivery, recovery and runtime checks
  locustfile.py    load workload
  live_sources.py  opt-in live provider checks
migrations/        PostgreSQL schema
scripts/           PostgreSQL role provisioning
native/            Linux child-process guard
observability/     Prometheus, Grafana, Loki and Alloy configuration
docs/              current architecture and operating procedures
.github/           quality, integration and container gates
```

## Getting started

Copy `.env.example` to `.env` and provide independent URL-safe random passwords. Use test credentials only with load-test overlays.

| Variable | Purpose |
|---|---|
| `RABBITMQ_HOSTNAME` | Stable broker node hostname; defaults to `rabbitmq`, preserve the existing name for an occupied volume |
| `BOT_TOKEN` | Telegram token |
| `FLAC_DELIVERY_ENABLED` | Opt-in FLAC through sendAudio; false by default, captured when a job is admitted |
| `POSTGRES_PASSWORD` | Bootstrap/migration credential |
| `POSTGRES_RUNTIME_PASSWORD` | Runtime DML credential, distinct from bootstrap |
| `REDIS_RATE_PASSWORD`, `REDIS_CACHE_PASSWORD`, `RABBITMQ_PASSWORD` | Datastore credentials |
| `GRAFANA_ADMIN_PASSWORD` | Local dashboard administrator |
| `SPOTIFY_CLIENT_ID`, `SPOTIFY_CLIENT_SECRET`, `SOUNDCLOUD_CLIENT_ID` | Enable configured catalogs |
| `WEBHOOK_BASE_URL`, `WEBHOOK_SECRET` | Public HTTPS webhook mode; default polling |
| `SEARCH_TIMEOUT_SECONDS`, `MAX_SEARCH_RESULTS` | Direct runtime search controls |
| `TELEGRAM_API_BASE_URL`, `TELEGRAM_TIMEOUT_SECONDS` | Operator-controlled worker origin and socket timeout; defaults official API / 120 seconds |

Run `docker compose up --build`. For webhook mode route public HTTPS `/webhook` to `127.0.0.1:8080`. Existing PostgreSQL volumes require the role procedure in [operations.md](docs/operations.md) before enabling runtime services.

## Testing

```text
uv sync --locked --extra dev --extra loadtest
uv run ruff check src tests migrations loadtest
uv run ruff format --check src tests migrations loadtest
uv run mypy
uv run pytest -q -m "not integration"
```

Integration requires PostgreSQL, Redis and RabbitMQ. Set `TEST_DATABASE_URL`, `TEST_DATABASE_SYNC_URL`, `TEST_DATABASE_RUNTIME_URL`, `TEST_REDIS_URL`, `TEST_RABBITMQ_URL` and matching worker URLs. Apply `alembic upgrade head`, then run `uv run pytest -q -m integration`. CI builds the packaged image and tests guarded imports, media codecs, SDK lifecycle/resource bounds and prefork task consumption. Native media tests require Linux and FFmpeg; run `tests/unit/media` in the built runtime with the test dependencies installed. They verify decoded sample hashes for copy/lossless paths, catalog tags, artwork, truncation rejection and sample-rate fallback.

Offline SDK smoke checks run `loadtest/scenarios/sdk_runtime.py` and `loadtest/scenarios/sdk_contention.py` sequentially in one container without network access. They cover SDK reuse, shared admission, partial IPC cancellation, shutdown, child reaping and descriptor recovery.

Live checks are opt-in: `uv run python loadtest/live_sources.py --output tmp/live-sources.json`. The script checks URL forms and direct metadata. `--catalog-search` exercises each configured catalog and the YouTube fallback adapter. Spotify and SoundCloud credentials come from the normal environment or `.env`; missing credentials are skipped and do not certify an integration.

`--download-providers bandcamp youtube_music itunes spotify` prepares every resolved canonical sample for the selected providers through the guarded production media process. Automatic format selection is the default; `--legacy-mp3` selects the legacy profile and `--flac-enabled` permits FLAC in automatic mode. The report compares the prepared manifest with the actual codec, duration, sample rate, channels, lossless bit depth and catalog tags, records embedded artwork and checks temporary-directory cleanup. ffmpeg and ffprobe are required; the production image includes both. `--download-bandcamp` selects only the Bandcamp sample. These checks make real external requests and do not send files to a real Telegram user. `--require-complete` exits unsuccessfully on any skipped or failed check; a successful optional run with skips does not establish complete provider coverage.

## Load testing

Use the isolated Compose overlay with deterministic providers and a Telegram stub. `LOAD_PROFILE=hot` or `cold` selects query reuse. Shared provider gates and admission checks, including the iTunes four-second interval, remain active. Delivery profile runs real Celery/outbox transitions and ffmpeg fixture conversion; synthetic catalogs do not reproduce external latency, availability or quotas enforced by the platforms.

The fixture media job runs under the production native supervisor and uses the same request, manifest and upload contracts. Generated MP3, AAC, integer PCM and Opus sources exercise copy, lossless and compatibility conversion. `FLAC_DELIVERY_ENABLED=true` enables lossless output only in the test deployment when that path is required. Stub callback capture is bounded to 4,096 chats. `accepted_audio_total` and `accepted_formats` count accepted audio effects, including uncertain responses; `audio_bytes` counts all uploaded audio bytes, including rejected attempts. Per-chat counts retain only the most recent 4,096 chats.

```text
docker compose --env-file loadtest/.env.example -p music-bot-loadtest -f compose.yaml -f compose.loadtest.yaml --profile loadtest run --build --rm locust
docker compose --env-file loadtest/.env.example -p music-bot-loadtest -f compose.yaml -f compose.loadtest.yaml --profile loadtest --profile delivery up --build -d bot worker dispatcher beat telegram-stub
docker compose --env-file loadtest/.env.example -p music-bot-loadtest -f compose.yaml -f compose.loadtest.yaml --profile loadtest --profile delivery exec -T worker python /loadtest/scenarios/delivery_smoke.py
```

Only remove volumes belonging to the disposable test project. Record webhook latency separately from stub polling, accepted jobs separately from backpressure, completed media, queue delay, RSS/CPU, tmpfs, pool use and dependency faults. Two media slots complete at most `2 / mean complete-job seconds` jobs per second. The 15,000 RPS figure is outside the current single-host capacity contract. Rust/PyO3 or gRPC requires profiling that shows a CPU or service boundary they can improve.

Ingress HTTP 503 responses remain load-test failures and identify rejected updates. Outcome polling runs only after an accepted webhook; a rejected first download is not replayed by the test. Controlled saturation runs must report rejected requests separately from successful searches and completed media.

`loadtest/soak.py` runs 300 seconds at 10 virtual users and 1,200 seconds at 30, including spawn ramps. Run it with the same delivery stack and `locust -f /mnt/loadtest/soak.py --headless --host http://bot:8080 --csv /tmp/soak`. Read/write virtual-user weights are 9:1 with different waits; measure the resulting request mix rather than interpreting those weights as request percentages. Each operation uses a fresh test identity to exercise aggregate admission; per-user quotas require separate tests. Optional `LOAD_PAUSE_WRITES_FILE` and `LOAD_PAUSE_ALL_FILE` suspend generated traffic while those files exist, allowing state-gated fault probes. Record these windows separately.

Reconcile database job deltas, terminal states and monotonic stub delivery totals after draining both database work and broker messages. Expected backpressure is not completed work. Pool gauges `loadtest_db_checked_out`, `loadtest_redis_in_use` and `loadtest_cache_in_use` are exposed only by the synthetic ingress harness. Worker-loss probes distinguish unmarked retries from marked unknown delivery; natural recovery uses the 720-second lease. Expiring a test row manually checks accelerated recovery, not that production timing.

For state-gated faults, mount a test control directory read-only into the fixture worker and set `LOAD_FAULT_CONTROL_DIRECTORY` to its container path. Tracks titled `fault-before-marker`, `fault-after-marker` and `fault-db-after-marker` wait on files `before`, `after` and `database` respectively. The controller creates files before enqueueing and releases them only after observing the required state. Each barrier has a 180-second deadline. These controls are confined to the fixture entry points.
