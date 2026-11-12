# architecture

## boundaries

The bot owns Telegram ingress, strict DTOs, search result sessions and admission. Provider metadata runs through bounded HTTP or guarded child processes. PostgreSQL owns job state; RabbitMQ transports identifiers. Workers own temporary media and Telegram delivery. There is no remotely deployed provider RPC service.

Aiogram FSM middleware is disabled: message and callback routing does not require conversation state. Redis owns expiring result sessions and rate limits; PostgreSQL owns durable download state. Dispatch does not allocate persistent records for each user or chat.

`bot/main.py` owns shared clients, provider gates and application lifetime. `bot/handlers.py` receives those dependencies at startup and owns Telegram messages, callbacks and cached-search orchestration. `jobs/admission.py` returns typed outcomes for quota reservation and durable job creation. Its local semaphore covers database admission only; Telegram acknowledgements run after capacity is released. Cancellation or an ambiguous commit retains the reservation, and a failed acknowledgement does not roll back a committed job.

`bot` composes catalog, storage and runtime clients for Telegram handlers. `catalog` owns provider integrations, URL parsing and SDK IPC; `media` owns stream extraction and conversion. `storage` owns PostgreSQL and Redis access. `jobs` composes storage, media and bounded broker publication for Celery. `runtime` owns processes, logging and metrics. Shared settings and DTOs remain at the package root. Package initializers do not create clients or start processes.

## data and dispatch

Track snapshots retain optional original-platform metadata through Redis, SDK IPC and JSONB. Old snapshots without those fields remain valid. Strict consumers reject unknown fields: pause admission during mixed-version deployments and start updated consumers before producers. Spotify relinking requires `linked_from` to match the requested ID; requested and resolved identities are stored separately. Artist lists retain up to 20 bounded credits, with a separate bounded display label. SDK batches may return fewer tracks to fit the fixed 64 KiB frame; media input has a 64 KiB ceiling. Album credits and ISRC are never inferred from another recording. FFmpeg clears inherited global/audio metadata and chapters, then writes only catalog fields; partial release dates also use an exact custom tag.

`download_jobs` stores a unique request key, track snapshot, user/chat, status, attempt, retry availability, dispatch deadline, processing lease, delivery-start marker, result file ID and terminal error code. Canonical `media_options` JSONB stores output mode, policy version, the captured FLAC gate and an optional compact reference size. Empty options select legacy MP3 192. Nullable `prepared_data` contains verified output facts, without filesystem paths. Indexes serve status/dispatch, status/created and status/updated queries. Job status is pending, processing, sent or failed.

A transaction-scoped advisory lock serializes admission, deduplicates request keys and active direct tracks within the same media policy, and checks the 20-global / 2-user active budget. Redis quota reservation precedes admission; ambiguous commits retain the token. Search cache does not depend on PostgreSQL.

`download_request_aliases` binds each admitted active-track duplicate's request key to its existing job within the admission transaction. Admission checks a maximum of 128 aliases per job under the same PostgreSQL advisory lock. Existing request keys resolve before the capacity check. Status lookup resolves original keys and aliases through indexed lookups, including terminal and unknown-delivery results. Aliases have an indexed cascading foreign key and expire when their terminal job is deleted after seven days.

The row is the transactional outbox. Dispatcher selects due rows with `FOR UPDATE SKIP LOCKED`, commits a 120-second deadline and publishes persistent JSON task messages with confirmation. Publication failure re-arms in five seconds. Message expiration is 125 seconds. A broker loss does not remove committed rows; retry delay bounds recovery time rather than guaranteeing uninterrupted availability.

Each publication owns a connection under a five-second POSIX main-thread deadline covering setup, declaration and confirmation. Synchronous broker retries are disabled. Abortive collection closes invalid publisher connections. Beat bounds each tick and rebuilds the scheduling heap after timeout. Runtime and integration checks target Linux.

Hard invalidation of an asyncpg connection terminates its transport before pool cleanup. It cannot hold admission slots while waiting for an unavailable server to process cancellation. Normal connection return remains managed by SQLAlchemy contexts. An ambiguous INSERT/commit retains the Redis quota reservation.

`storage/sync_database.py` owns worker session scopes and the psycopg wait adapter. A five-second monotonic budget starts before checkout and includes pre-ping, statements, commit, rollback and session closure. Nested scopes retain the earlier deadline. Timeout or interrupted waits close the connection before SQLAlchemy cleanup; a failed pre-ping cannot start a reconnect after expiry. The adapter checks the same budget before each resolved-address connection attempt. Pool checkout is one second, each connection attempt three seconds and server statement execution three seconds. An in-flight connection attempt can extend the scope to eight seconds. Blocking system DNS resolution precedes these socket waits and needs a bounded resolver or numeric `hostaddr` for a complete wall-clock bound. Closing a connection does not establish whether COMMIT reached the server.

Workers lock the row, reject live leases and early retries, and fence transitions by attempt. The 720-second lease outlives the 600-second hard task limit. Media preparation is bounded to 450 seconds.

## delivery boundary

The child accepts a strict MediaRequest and writes a bounded PreparedMedia sidecar only after verification. Paths and MIME types derive from a closed format enum. The parent validates mode and FLAC permission, rejects nonregular/symlink artifacts and opens exact-size audio/thumbnail descriptors. Before `sendAudio`, the worker commits prepared facts and `delivery_started_at` under an unexpired fenced claim. The same descriptors are checked again immediately before POST; ExitStack owns their complete lifetime. Failure to persist the marker prevents POST. A confirmed successful response yields a bounded nonempty file ID; completion persistence may retry without sending another file. Same-attempt/same-file completion is idempotent.

A known retry response clears the marker in the pending transition. HTTP 5xx, ambiguous transport or unusable success responses terminate as delivery_unknown without failure notification or automatic resend. Expired marked processing becomes unknown before attempt-limit handling. Expired unmarked processing can run again. A crash after the marker but before POST can therefore abandon an unsent job.

The `compact:<parent UUID>` action requires the same Telegram user/chat, a sent automatic parent and a verified size-reduction estimate. Its parent lookup and admission share the bounded database semaphore. Authorization is independent of Redis search-session TTL. Compact requests have a deterministic parent-derived key and no cross-parent active dedupe. Actual preparation must save 20 percent and 256 KiB; otherwise no audio is sent. Terminal rows expire after seven days. Reconciliation must happen within that retention window. A new Telegram message can request a terminal track again; exact message replay continues to share its original request key.

## provider runtime

YouTube Music, Spotify and SoundCloud have one guarded persistent SDK process each. The parent validates required readiness, request IDs, operation/provider identity and 4 KiB / 64 KiB IPC frames. Spotify search/direct lookup share the same client/token cache. Warmup is ten seconds, search four seconds and SDK lookup eight seconds; gate waiting is part of the search deadline. SDK-backed host gates each admit one operation, including short-link resolution and the shared YouTube fallback. Other host gates retain four slots. SDK calls bypassing the gate reject lock contention immediately as busy. Busy outcomes neither increment nor reset circuit failures; operation timeouts and broken IPC remain failures. The SDK lock and host slot stay occupied through process cleanup. Direct metadata outcomes are exposed by `music_direct_provider_requests_total` with fixed provider/outcome labels.

The native supervisor arms parent-death signals, owns a target process group and adopts orphaned descendants. It holds the target PID until group termination is issued, then reaps descendants before exit. Python, Deno, ffmpeg and ffprobe use this supervisor; Deno's real executable resides under `/usr/local/libexec`. Launchers pass the expected parent PID, and cancellation waits for both subprocess creation and cleanup. This prevents metadata capacity from being released while owned descendants remain. Container init reaps a supervisor orphaned by caller death.

One bot-owned metadata slot bounds transient YouTube fallback and direct extractor overlap in the 512 MiB bot. Admission to an occupied slot fails immediately as busy; no subprocess starts and the host circuit is unchanged. Process deadlines apply after admission, with slot ownership retained through cleanup. Each guarded invocation adds a small native supervisor process. Children receive an allowlisted runtime environment and share the service UID, cgroup and network boundary. Separate UID and network controls are required for a distinct privilege boundary.

Bandcamp enters the pipeline through canonical single-track links. The direct extractor validates track identity and duration before job admission.

HTTP failures and broken SDK transport are operational failures for the shared host circuit. Direct Spotify HTTP 400/404 and SoundCloud HTTP 404 responses are semantic invalid-track rejections, retaining their classification through SDK IPC. The direct yt-dlp child reports ambiguous track extraction errors separately from crashes and timeouts. These errors affect only direct-operation metrics. Rate limits, authentication errors and server failures from SDK calls remain operational failures. YouTube Music search validates initial and continuation response envelopes. Flat catalog YouTube fallback entries supply validated single-video identities without per-video expansion.

Spotify/iTunes media selection runs inside the existing synchronous Linux media child. It checks up to three YouTube Music candidates, then up to three ordinary YouTube candidates only after a successful empty search or semantic rejections. A shared 12-second signal deadline includes client setup, discovery and full candidate extraction; network/parser failures abort selection. Ordered artist/title matching retains version terms; known explicit/ISRC conflicts are rejected. Unknown flags do not prove a match. Full extraction and downloaded metadata must retain the selected single-video ID, title, artist evidence, non-live status and duration within five seconds or two percent of the catalog, whichever is greater. All metadata-based matching remains heuristic.

## input and network

Canonical direct URLs are HTTPS single-track paths with exact hosts, no explicit port, credentials or fragments. Playlist/tracking fields are discarded. Apple display slugs are validated and discarded. Unknown/non-track input does not invoke providers. Spotify short links use one fixed oEmbed call; SoundCloud uses one HEAD and parses Location without fetching the target.

The exact mobile host `m.soundcloud.com` uses the same public artist/track path rules as the canonical host and is normalized before provider lookup. Extra private path segments, sets and suffix lookalikes are rejected. Shorts paths and arbitrary Bandcamp custom domains are outside the supported URL contract.

Provider libraries can resolve/follow downstream destinations outside the ingress parser. The opt-in compose.egress.yaml installs a namespace-local inet output policy for the complete bot/worker process trees. A one-shot NET_ADMIN helper publishes root-owned readiness only after one atomic nftables transaction. The non-root application checks boot ID, namespace cookie, role and policy version before exec; app capabilities remain empty. The configurable Telegram API origin is operator-owned; user input cannot select it. Worker HTTP disables environment proxies and redirects.

Output filtering runs at priority -150, after conntrack and before Docker DNS DNAT. Reply-direction established packets preserve webhook/metrics responses; original-direction packets always pass destination checks. Docker DNS is permitted at 127.0.0.11:53, and daemon UID 0 may forward only to configured upstream DNS endpoints on TCP/UDP 53. Exact backend exceptions are resolved at bootstrap: bot PostgreSQL/Redis and worker PostgreSQL/RabbitMQ. IPv4 special ranges and non-global/transition IPv6 destinations are denied; remaining public TCP 80/443 and narrow IPv6 neighbor discovery are permitted. Media children retain their worker's exact backend exceptions. Public TCP does not enforce remote hostname or TLS.

The base Compose topology has no strict outbound policy. The overlay supports rootful Linux Docker with nftables and SO_NETNS_COOKIE. Namespace recreation invalidates readiness; changed backend addresses require application recreation and helper rerun. Policy helpers exit after bootstrap; no resident reconciler updates backend snapshots. The configured DNS endpoints and deployment-specific public internal ranges remain operator inputs.

## failure policy

| Dependency | Behavior |
|---|---|
| Rate Redis | Fail closed, no local counter replacement; restart resets nonpersistent buckets |
| Cache Redis | Affected cache/session path unavailable; sessions may expire through eviction |
| PostgreSQL | Download admission closes; committed outbox remains authoritative |
| RabbitMQ | Due rows retry; confirms/acknowledgements address separate handoff boundaries |
| Provider | Host slots, total deadlines and local circuits isolate degradation |
| Telegram | Confirmed rejection may retry; uncertain delivery requires reconciliation |
| Host | Single failure domain; Compose restart handles exited services only |
| Logging | Bounded best effort; output stalls do not block ingress |

## capacity model

There is one bot CPU and two media CPUs/slots in the release topology. Webhook admission rejects excess requests when 128 handlers are active and owns each slot until dispatch returns. Authentication precedes the five-second, 64 KiB body read; server-side request decompression is disabled. Direct metadata admission is eight; database admission is eight. One synchronous SDK executes at a time per provider. iTunes admits one call every four seconds.

MP3 at 320 kbit/s for 1200 seconds is about 48 MB before metadata. Each slot can retain a 100 MiB source and one output candidate of approximately the same size, plus bounded artwork. Rejected candidates are deleted before fallback; two slots leave room within the 512 MiB tmpfs for these files, but decoder memory and temporary download fragments still require cgroup headroom. The 512 MiB tmpfs counts against the 1 GiB worker cgroup. The bot has a 512 MiB cgroup; raw SDK allocations precede IPC caps.

Artwork HTTP reads raw identity-encoded bytes up to 2 MiB without redirects or environment proxies. MIME and signature select a fixed JPEG/PNG/WebP demuxer and decoder. Fetch and probe share a 12-second deadline; the native probe has five seconds. Both probing and conversion restrict images to 2048 pixels per dimension, 4 MiPixels and one decoder thread; native individual allocations are capped at 64 MiB. The cgroup bounds aggregate memory. A separate normalization process produces one JPEG before audio muxing. The thumbnail is bounded to 320x320 and below 200,000 bytes. Audio muxing copies that one picture with attached_pic disposition; no global frame limit can terminate audio early. Cover conversion failure or timeout permits one audio-only retry inside the existing media deadline.

Native source and output decoding establish actual duration and detect corrupt/incomplete audio. Header completion is checked against decoded duration, except for estimated raw ADTS headers. Exact stream timestamps avoid millisecond rounding in ALAC/M4A. MP3/AAC encoder padding is bounded to two 1152/1024-sample frames. Copy/lossless paths retain decoded sample completion and sample rate/channels/bit depth; conversion cannot use -t or -fs to hide missing content. An actual completed-file limit of 50,000,000 bytes includes all metadata and artwork.

Automatic output copies compatible MP3 and AAC-LC (M4A), copies native FLAC or encodes supported PCM16/24 and ALAC16/24 to FLAC level 5 when enabled, and otherwise uses compatible MP3. Unsupported PCM32/float is rejected in automatic mode. The FLAC gate defaults false because Telegram documents only MP3/M4A for sendAudio. Legacy callbacks retain MP3 192; new auto callbacks have a separate request namespace. Direct message identity remains stable across media policy deployment. Apply the additive migration, drain or replace download workers, then enable updated ingress; old workers must not consume automatic or compact requests.

Higher throughput needs declared workloads, provider agreements, real download measurements and generator resource accounting. Rust/PyO3 is appropriate only for a profiled Python CPU hotspot with enough batch work to repay FFI overhead. ffmpeg/libmp3lame, RapidFuzz and orjson already perform CPU work natively. gRPC does not remove upstream quotas or make durable delivery atomic. RabbitMQ remains suitable for the bounded job queue; Kafka would require a separate replay/event-stream need.

## verification surfaces

Unit tests cover schemas, cancellation, cleanup, protocol identity, callbacks and ambiguous delivery. Integration tests exercise actual PostgreSQL locks, runtime privileges, Redis Lua and RabbitMQ publication. Container checks exercise guarded imports, prefork consumers, codecs and a local Telegram API.

The fixture worker replaces external extraction with generated audio, retaining actual encoding, Celery, outbox, DB transitions, temporary cleanup and HTTP delivery. Hot/cold Locust profiles use deterministic catalog responses while retaining shared provider gates and Redis admission quotas. Busy and queue-backpressure replies are recorded separately; an empty deterministic catalog is a test failure. Neither surface certifies live catalog availability, full yt-dlp throughput, platform quotas or long-run memory behavior. Operations are described in [operations.md](operations.md).
