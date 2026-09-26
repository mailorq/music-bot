# reliability and security audit

Scope: repository state on `dev`, Docker Compose topology, Telegram handlers, Redis/PostgreSQL/RabbitMQ state transitions, provider adapters, media processing, tests and CI. Phase 1 used seven independent read-only audits. No live third-party service was probed. Findings below were validated against reachable code paths before implementation.

## Remediation order

| Order | Area | Confirmed failure | Implemented control |
|---|---|---|---|
| 1 | Perimeter | Docker socket, shared backend network and known credentials | Removed socket; split networks; required independent passwords and bounded application containers |
| 2 | Ingress and state | Unbounded responses, download backlog, duplicate callback publish and recovery starvation | Redis admission, PostgreSQL active caps and row locks, database dispatch record, bounded broker queues |
| 3 | Delivery and media | Telegram transient loss, HLS size bypass, second URL trust and missing YouTube EJS runtime | Attempt fencing, bounded retry, native ffmpeg limits, URL recheck and Deno/EJS |
| 4 | Cache and search | Cache stampede, false empty results and Redis pool exhaustion | Noeviction fill locks, upstream quota, provider deadlines and bounded Redis pools |
| 5 | Long-running operation | Retry deadline bypass, terminal row growth and control queue starvation | Separate retry availability, seven-day retention, dedicated control queue and dispatcher |
| 6 | Verification | HTTP-only Locust success, duplicate generator IDs and retained stub callbacks | Semantic result assertion, random IDs, consumed callbacks and CI load smoke |

## Phase 1 findings and disposition

| Area | Failure hypothesis and reproduction | Impact | Disposition and evidence |
|---|---|---|---|
| AppSec and Docker | Alloy mounted `/var/run/docker.sock`; a read-only socket mount still allowed Docker API requests | Host and container control after Alloy compromise | Removed socket, switched to a bounded app log volume and Alloy file source; `compose.yaml`, `observability/alloy.alloy` |
| AppSec and Docker | All services shared one network and DB/RabbitMQ used known passwords | Lateral access to stores from monitoring containers | Split internal backend, observability and outbound networks; required independent passwords; Compose config and CI runtime smoke |
| AppSec and Docker | App and media worker lacked dropped capabilities, read-only roots and PID budgets | Wider blast radius for a malformed media decoder or process burst | UID 10001, `cap_drop: ALL`, `no-new-privileges`, read-only root, tmpfs and resource limits in Compose |
| Telegram logic | `/start`, malformed messages and unknown callbacks replied before any quota | Unlimited bot responses from one Telegram user | Added ingress token bucket before replies; silent reject after quota; `main.py`, `state.py` |
| Telegram logic | Repeated callback published a Celery message for an existing job | Broker amplification and duplicate attempts | Callback reads existing state; `enqueue_download` is idempotent; only Beat publishes due rows; `main.py`, `db.py` |
| Telegram delivery | Telegram 429/5xx became a terminal job failure | MP3 lost during transient provider load | Bounded retry with `retry_after`, a three-attempt limit and separate uncertain-timeout state; `worker.py`, worker and DB tests |
| Rate and network | Redis calls had no socket deadline or practical connection cap; webhook handlers had no concurrency cap | Request pileup during Redis blackhole or burst | One-second Redis timeouts, 128-connection pools and 128 webhook slots with 50 ms admission wait; `main.py` |
| Rate and network | One user could enqueue more downloads than two worker slots could drain | Unbounded PostgreSQL and RabbitMQ backlog | Atomic Redis download quota, PostgreSQL active caps of 20 global and 2 per user, RabbitMQ queue length 128; `state.py`, `db.py`, `queue.py` |
| Rate and network | Concurrent misses for one cache key each spent upstream quota | Cache stampede, provider saturation and false empty replies | Redis fill key, bounded follower wait, negative cache and provider slot deadline; `state.py`, `main.py`, `search.py` |
| State and concurrency | Recovery republished the same first 100 rows by immutable creation time | Starvation and broker amplification | Due rows ordered by mutable dispatch deadline and claimed with `FOR UPDATE SKIP LOCKED`; `db.py`, integration test |
| State and concurrency | `claim_download` admitted `failed` rows | A duplicate message restarted a notified failure | Terminal `failed` rows cannot be claimed; `db.py`, integration test |
| State and concurrency | Commit succeeded before broker publish; a broker failure gave a contradictory request response | Lost or delayed publish with an incorrect immediate status | Job row acts as an outbox; Beat dispatches after commit and retries due rows; `main.py`, `db.py`, `worker.py` |
| State and validation | Pydantic accepted `True` as a duration and silently dropped unknown fields | Corrupt or ambiguous provider/session data | Strict DTOs and JSON-mode validation at persisted boundaries; `models.py`, `state.py`, search tests |
| QA and load | 20 searches against a 250 ms provider yielded 16 empty results from a 100 ms semaphore wait | Valid titles appeared absent under burst | Provider waits within the request deadline and reports unavailable separately; concurrent unit test |
| QA and load | No webhook or load scenario; fake MP3 bytes did not verify native encoder | Capacity and media behavior unmeasured | Isolated Locust overlay, webhook stub, callback replay scenario, CI native ffmpeg encode and probe |
| Tech stack | yt-dlp package lacked EJS scripts and the image lacked a JavaScript runtime | Some YouTube streams unavailable | `yt-dlp[default]`, matching EJS package, pinned Deno image and CI smoke; `pyproject.toml`, `Dockerfile` |
| Tech stack | ytmusicapi network timeout was 30 s while the bot waited 4 s | Four hung calls held all provider slots | Requests session timeout 3 s; `providers.py` |
| Media | External ffmpeg downloader could complete a large HLS stream before the Python progress hook fired | Worker tmpfs exhaustion | `ffmpeg_o -fs 100 MiB`, source postcheck and bounded worker tmpfs; `download.py`, Compose |
| Media | Extractor `webpage_url` was trusted on the second yt-dlp call | SSRF if upstream metadata was manipulated | Revalidated scheme, provider host, port and credentials; regression test with metadata IP URL |
| Media | Malformed optional cover failed the whole conversion | MP3 loss despite usable audio | Retry conversion without cover; bounded ffmpeg stderr and local protocol allowlist; `download.py`, regression test |
| Media | Spotify fuzzy title matching accepted alternate versions as sufficiently close | Wrong audio version sent | Require the artist and title tokens, permit limited presentation terms and skip matches without a valid URL; `download.py`, regression tests |

## Rejected or non-applicable hypotheses

- WebApp InitData, HMAC validation, admin roles, login lockout and FSM replay are not present in this bot. Their absence is not an exposed endpoint.
- Client IP headers are ignored; the quota identity is Telegram `from_user.id`. A proxy hop count and IPv6 /64 aggregation would not affect current admission.
- Callback IDOR was not reproduced: result tokens are random, expire and are checked against the stored Telegram user ID.
- A missing webhook secret check was not reproduced: aiogram compares the configured header in constant time.
- Concurrent PostgreSQL claim does not overwrite a newer attempt: row locking and attempt fencing are present. The single job table has no N+1 query path.
- No specific vulnerable dependency or exploitable yt-dlp SSRF response was proven by the static review. Version and image scanning remain a CI improvement rather than a confirmed exploit.

## Independent post-fix review

Three additional read-only agents reviewed the repaired security perimeter, transactional state and QA/media paths. The security review found no new reachable blocking vulnerability. The state and QA reviews confirmed the following regressions in the first repair pass; the lead agent reproduced and fixed each one.

| Hypothesis | Reproduction | Impact | Correction |
|---|---|---|---|
| RabbitMQ duplicate bypasses Telegram `retry_after` | `fail_download` deferred `next_dispatch_at`, but `claim_download` accepted a stale pending message immediately | Premature retry and Telegram rate violations | Separate `available_at` from publication deadline; claim and dispatch check it under database locks; integration test |
| Terminal jobs remain forever | No deletion path existed for `sent` and `failed` rows with user IDs and JSONB metadata | Storage growth and unnecessary retention | Indexed, locked purge of up to 1,000 rows every ten seconds after seven days; integration test |
| Cache fill lock can be evicted | Lock key used `allkeys-lru` cache Redis | Concurrent upstream searches during memory pressure | Fill lock moved to `noeviction` rate Redis; eviction regression test |
| Long media jobs block dispatch | Beat and media tasks shared `music-downloads` with two worker slots | Control messages could fill the 128-message queue | Four-message `music-control` queue and dedicated dispatcher; queue routing test and CI Compose smoke |
| Locust labels busy search as success | Webhook returned HTTP 200 while the handler produced no result card | False zero-failure report | Each search polls the Telegram stub for a result callback; final absence is a Locust failure |
| Distributed Locust IDs collide | Process-local sequence restarted at one on each generator | Interference in quotas and result sessions | Random positive 63-bit IDs; uniqueness test |
| Telegram stub retains every result | `latest` map had no removal | Stub memory rises with total requests | Callback records are consumed and empty user entries removed; unit test |
| Artwork URL accepts a custom port | `https://i.ytimg.com:444/a` passed the DTO | Unintended outbound destination at an allowlisted host | Reject explicit ports and URL credentials on artwork and track links; regression test |
| Spotify first extraction accepts a custom port | An upstream YouTube result at `https://www.youtube.com:444/...` reached the first `yt-dlp` call | Unintended outbound destination before the second URL check | Apply the same source URL validator before the first extraction; regression test |
| PostgreSQL can occupy webhook slots | Download status lookup ran before its semaphore and had no application deadline | Database degradation could starve Redis-only search | Eight callback slots around the whole database path; bounded pool, connection, command and operation waits; stalled lookup test |
| Purge pace below write ceiling | 500 rows per status per minute versus 1,200 admitted download attempts per minute | Old terminal rows could accumulate during fast failures | Run the 1,000-row purge every ten seconds; each status can drain 50 rows per second |
| Query compatibility symbols bypass validation | NFKC turned information and trademark symbols into letters before the character check | Emoji-like input entered search despite the policy | Check original and normalized text; reject compatibility glyphs and enclosing marks; regression cases |
| Provider DTOs coerce numbers | External boolean duration became integer 1 | Invalid catalog metadata crossed the typed boundary | Strict provider field types; ignore unrelated new provider fields; regression test |
| Fill key expires under allowed 30-second search deadline | Redis fill key had a fixed ten-second TTL | Parallel upstream calls while the first search still runs | Fill TTL is at least 15 seconds and exceeds the configured search deadline by ten seconds, covering surrounding bounded Redis calls |
| Callback confirmation precedes admission | Telegram received `ставлю в очередь` before Redis and PostgreSQL admission; Redis failure gave no follow-up | User saw a false queued state | Neutral preliminary callback answer and explicit failure message |
| Repeated worker loss exhausts attempts silently | The fourth claim changed the job to `failed` and returned no claim | User received neither MP3 nor failure notice | Return the newly failed job once and send a failure notice without starting media work; DB and worker regression tests |
| Worker PostgreSQL call can block dispatcher | Sync engine had no pool, connect or statement deadlines | A database stall could hold the only dispatcher slot | One-second pool and three-second connect/statement deadlines; configuration test |
| Unknown source duration is downloaded | yt-dlp metadata could omit duration or provide non-finite or boolean values | Long audio could be truncated into a misleading MP3 | Require a finite numeric duration from zero to 900 seconds; regression cases |
| Catalog duration overflows JSON | `Track` accepted arbitrarily large integers that `orjson` could not serialize | One malformed result could fail the search handler with HTTP 500 | Limit `Track.duration_seconds` to 900; reject malformed provider item and test serialization |
| Incomplete SoundCloud item aborts a result batch | Missing `duration` or `user` raised `AttributeError` while traversing the external object | Valid later SoundCloud results were lost | Catch malformed attributes per item and retain valid entries; regression test |
| Empty Spotify identity tokens match presentation text | Punctuation-only artist or title produced no word tokens, allowing a generic `Official Audio` candidate | Wrong audio could pass title matching | Require alphanumeric content in both artist and title before candidate comparison; regression cases including underscore-only fields |
| Log filenames and rotation | Container hostname made new files on every recreate; Celery prefork processes shared stdlib rotation without an interprocess lock | Disk growth, rotation races and incomplete Loki collection | Stable service files, concurrent rotating handler reopened after fork, Alloy targets for all four services and concurrent regression test |

## Verification boundaries

Independent read-only release gates checked the repaired paths and confirmed no new critical vulnerability in them. Their findings on worker lease exhaustion, sync database deadlines, source duration, catalog serialization, incomplete provider items and Spotify title selection were reproduced and fixed. Telegram update replay and notification delivery remain bounded by external acknowledgement semantics.

Local verification passed 75 unit tests, strict mypy on 19 source files, ruff checks, formatting and Compose syntax. [CI run 36271360949](https://github.com/mailorq/music-bot/actions/runs/36271360949) passed quality, eight PostgreSQL/Redis/RabbitMQ integration tests, Alembic offline SQL, Alloy validation, image build, native ffmpeg MP3 smoke, worker/dispatcher/Beat startup and isolated Locust. The workstation's Docker daemon denies access, so local container runtime claims are based on CI outcomes only.

The 20-second CI Locust run used ten users and reported 1,452 HTTP requests with zero failures at about 73.6 requests per second. This includes 550 searches whose result button was observed in the Telegram stub, 73 first download callbacks, 73 replay callbacks and 60 rejected invalid-secret requests. The aggregate HTTP p95 was 13 ms and p99 30 ms; these timings include 623 local stub requests and exclude real providers and Telegram delivery.

The 15,000 RPS ceiling remains unmeasured. At 15,000 distinct users per second, the one-hour quota alone requires about 54 million live Redis keys, beyond the configured 128 MiB rate instance. The current Compose stack has single PostgreSQL, Redis and RabbitMQ instances and no host failover. Telegram `sendAudio` has no idempotency key, so a crash after remote acceptance and before database commit can still duplicate a file. A read/write timeout can have an uncertain delivery outcome. An acknowledged search update can be replayed if the webhook response is lost, producing another result card and spending rate quota. Failure notices are best effort across a process crash or Telegram outage. Live provider requests and a permitted end-to-end MP3 from each platform were not run. An unconditional zero-finding claim is unsupported by this evidence.
