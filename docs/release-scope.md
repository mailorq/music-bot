# release scope and acceptance

This document defines the first release boundary and the evidence required before calling the project production-ready. It reflects verified repository revision `78baabe` on `dev`.

## Product contract

The product is a Telegram bot that finds track metadata from supported catalogs or accepts a direct single-track URL, then returns an MP3 file when the track can be prepared and delivered.

- A user can search by a validated track title, open a result in its source client, or request an MP3.
- A user can submit one supported track URL and create a download job without a search session.
- Search catalogs are YouTube Music, SoundCloud, Spotify, iTunes metadata, and Bandcamp. A zero-result YouTube Music search may use bounded YouTube search. Spotify and iTunes provide metadata; their audio lookup uses YouTube. Artist/title matching cannot prove the identity of the audio recording and may reject valid variants.
- Direct track URLs cover YouTube and YouTube Music, Spotify, Apple Music, SoundCloud, and Bandcamp. Album, playlist, profile, unknown-host, malformed, and unsafe URLs are rejected before provider lookup.
- The output is MP3 only, with artwork when available. Accepted duration is 30 to 1200 seconds and the Telegram upload is bounded by the configured 50 MiB file limit.
- The bot identifies users through `from_user.id` carried by Telegram updates. Webhook mode authenticates the update source with its secret token. There is no local account system, web frontend, WebApp authentication, or admin API.

## First release profile

The supported deployment profile is one Docker Compose host with one bot replica, one PostgreSQL instance, two Redis instances, one RabbitMQ instance, one dispatcher, and two media worker slots. This profile has no host-level failover.

The documented 15,000 RPS figure is an architectural ceiling only. It is not a release target, tested capacity, or service-level objective. A capacity claim requires a declared reference host, traffic mix, provider quota assumptions, Telegram outbound limits, and repeatable measurements. Current cache, provider, webhook, database, broker, and media-worker limits remain part of the admission contract.

## Release gates

| Area | Acceptance condition | Current evidence | State |
|---|---|---|---|
| Search and direct-link flow | Search returns bounded result actions; a supported direct track URL creates a job without a temporary result session | Unit and integration coverage; deterministic webhook smoke covers six provider values and 15 URL forms | Implemented, regression-gated |
| Input boundary | Invalid text, unsupported URLs, album/playlist URLs, spoofed hosts, oversized payloads, and invalid DTOs cannot start provider work | Parser, DTO, and webhook rejection tests; load smoke includes invalid secrets and non-track URLs | Implemented, regression-gated |
| Abuse controls | Redis reservations are atomic; duplicate callbacks and direct requests do not create duplicate active jobs; saturation returns bounded backpressure | Redis and PostgreSQL integration tests; bounded webhook, provider, database, and queue admission | Implemented, regression-gated |
| Media output | Accepted jobs produce a valid MP3 within duration and file limits; artwork failure has an audio-only fallback; child processes and temporary files are cleaned up | CI encoder/probe and process-death gates; sample media checks are recorded in `docs/verification/` | Implemented, partially exercised end to end |
| Durable dispatch | Pending jobs recover after broker or worker interruption; stale attempts cannot overwrite newer state | Outbox, lease, fencing, retry, and broker integration coverage; CI requires a completed worker task | Implemented, regression-gated |
| Provider lifetime | Work and admission have wall deadlines; timeout/cancellation terminate the underlying call before capacity is reused | Async iTunes; guarded native contexts; persistent SDK children with bounded startup, strict readiness, cancellation, recovery and shared token-cache tests; current Linux resource smoke | Implemented, regression-gated |
| Live provider credentials | Each credentialed integration completes a positive metadata check with the real configured credential | Spotify credentialed metadata is not verified in the current evidence; missing credentials must be reported as skipped | Open verification task |
| Telegram delivery | Success, retryable rejection, permanent rejection, and uncertain send outcomes are visible and follow the documented no-blind-retry policy | Delivery is at least once; `sendAudio` and the PostgreSQL commit are not atomic | Known system boundary; operational acceptance remains open |
| Capacity envelope | A repeatable load report records latency, errors, queue wait, memory, CPU, pools, and backlog for the declared release profile | CI exercises a 10-user synthetic Locust path; it does not establish sustained production capacity or 15,000 RPS | Open measurement task |
| Operations | Backup restore, migration/rollback, secret handling, alerts, and service recovery are demonstrated on the release topology | Compose hardening and monitoring configuration exist; no production restore drill is recorded in the current evidence | Open release task |
| CI and packaging | Quality, integration, and load-test jobs pass; Compose validates with disposable test credentials; image and guarded process checks pass | [Required CI run](https://github.com/mailorq/music-bot/actions/runs/38001104121) passed all three jobs for `78baabe`: 273 unit tests, 13 integration tests, packaged SDK resource smoke, worker completion and containerized load checks | Passing at verified revision |

The CI gate passes when all required jobs complete successfully. An external image-registry error, skipped provider credentials, or a running container without task-consumption evidence leaves the corresponding gate open.

Scope definition is complete: supported flows, the deployment boundary, open release gates, and verification procedures are recorded. Provider lifetime is complete within the reviewed runtime scope. Production acceptance remains open for credentialed integrations, delivery operations, sustained network-payload capacity, and recovery drills.

## Remaining work order

1. Complete the credentialed live-provider matrix. Record each provider and URL form as passed, failed, or skipped; never count missing credentials as a pass.
2. Close delivery and operations acceptance. Exercise Telegram stub outcomes, database failure after send, queue recovery, backup restore, and migration rollback. Document operator action for `delivery_unknown`.
3. Measure the supported capacity envelope. Run cold-cache, hot-cache, download saturation, and dependency-degradation profiles on a declared reference host; record p50/p95/p99, errors, queue delay, Redis memory, PostgreSQL pool use, RabbitMQ backlog, worker RSS/CPU, and tmpfs use.
4. Perform a final scoped read-only review, rerun CI and the selected load profile, update the audit and operations docs, and state remaining limitations explicitly.

## Explicit non-goals for the first release

- No 15,000 RPS service-level claim or multi-host high availability.
- No gRPC, Kafka, or Rust URL parser without measurements that show a bottleneck these changes would remove.
- No album, playlist, profile, or multi-track download flow.
- No exactly-once Telegram file delivery; Telegram `sendAudio` has no idempotency key shared with the database transaction.
- No unconditional project-wide zero-finding statement. Audit conclusions must name the reviewed paths, runtime, and tested workload.
