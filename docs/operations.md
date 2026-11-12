# operations

## credentials and startup

`POSTGRES_PASSWORD` belongs to bootstrap/migration role `music`. `POSTGRES_RUNTIME_PASSWORD` belongs to non-superuser `music_runtime`; use different random URL-safe passwords. Runtime has job-table DML grants, no database/role creation or public schema creation privileges. Bootstrap is reserved for migrations and database administration.

The initialization script runs automatically only for an empty PostgreSQL volume. For an existing volume, stop bot, worker, dispatcher and beat, provide `POSTGRES_RUNTIME_PASSWORD` to the PostgreSQL container, then run:

```text
docker compose exec -T postgres sh /docker-entrypoint-initdb.d/10-runtime-role.sh
docker compose run --rm migrate
```

The script creates a missing runtime login, rejects elevated role flags/memberships, revokes broad table grants and grants DML on download_jobs plus SELECT/INSERT on download_request_aliases when present. The migration runner grants these same privileges and denies migration-table writes. The script does not rotate an existing runtime password. Verify runtime access before restarting services. Keep environment files, dumps and service logs outside Git. Restrict Docker daemon access; it grants control of container credentials and volumes.

## namespace egress

Use rootful Linux Docker with nftables support and a kernel exposing SO_NETNS_COOKIE. Set EGRESS_DNS_PRIMARY/SECONDARY to reachable trusted upstream resolver IPs; defaults are 1.1.1.1 and 8.8.8.8. EGRESS_DENY_CIDRS optionally lists comma-separated canonical network CIDRs for site-specific public internal destinations. Backend and DNS exceptions take precedence over these additional denials.

```text
docker compose -f compose.yaml -f compose.egress.yaml up -d --build bot worker dispatcher beat bot-egress worker-egress
docker compose -f compose.yaml -f compose.egress.yaml wait bot-egress worker-egress
docker compose -f compose.yaml -f compose.egress.yaml logs --tail=20 bot-egress worker-egress
```

Both helpers must exit zero and report installed policy; inspect their exit codes when supervising deployment. Container running does not certify that the application has passed its startup gate. The gate exits after 120 seconds without valid readiness. Resolve policy or DNS errors before restarting admission. Do not omit the overlay, override its entrypoint, add application capabilities or replace its read-only readiness mounts.

After an app namespace or backend address changes, recreate the protected apps and rerun the helpers:

```text
docker compose -f compose.yaml -f compose.egress.yaml up -d --force-recreate bot worker bot-egress worker-egress
docker compose -f compose.yaml -f compose.egress.yaml wait bot-egress worker-egress
```

An automatic app restart can create a new namespace; stale readiness keeps it closed until the helper is rerun. There is no resident policy reconciler. Recreate helper containers together with their target apps so service network_mode refers to the current container. Network namespaces retain installed rules after helper exit; namespace destruction removes them without host firewall cleanup. Workers and their children share exact PostgreSQL/RabbitMQ exceptions; separate child-only network isolation is outside this topology.

Run the isolated receiver regression without provider credentials or Internet traffic:

```text
docker build -t music-bot:egress-test .
docker build --target egress-policy -t music-bot-egress:test .
python loadtest/scenarios/egress_stack.py --project music-bot-egress-test
```

The fixture uses internal-only Docker bridges, including globally classified test addresses that never route to the Internet. It checks bot/worker ACLs, private/link-local/loopback receivers, IPv6, DNS changes, redirects, guarded children, Bandcamp secondary requests, readiness after namespace replacement and inbound replies. It removes its own containers, networks and readiness volume. This does not replace live provider/client acceptance or certify rootless and other runtimes.

## supervision

Webhook `/health` checks both Redis clients and PostgreSQL. It does not certify provider availability or Telegram delivery. Polling has no webhook listener. Observe process exit/restart and useful work separately: a running consumer without completed tasks is not ready.

Before switching a bot from webhook to polling, stop its existing ingress instances. Call Telegram `deleteWebhook` with `drop_pending_updates=false` through the operator's Bot API client, then confirm that `getWebhookInfo` returns an empty URL. Start one polling instance with `WEBHOOK_BASE_URL` unset. To switch back, stop polling and start webhook ingress with its URL and secret configured.

Apply connection, request body and read time limits at the public reverse proxy. Pass the Telegram secret header and uncompressed JSON to the loopback webhook binding. The bot bounds authenticated body reads to 64 KiB and five seconds and holds its admission slot through dispatch.

Check each Celery service with `inspect ping`, its log, broker consumer count and job transitions. Sample `download_jobs` by status, oldest pending `created_at`, expired processing lease, and delivery-start marker. Query RabbitMQ ready/unacknowledged messages and Redis memory/blocked clients. Observe container RSS, CPU throttling, OOM events and worker tmpfs. Define alert thresholds from the deployment workload; the Compose stack provides no automatic recovery for a hung process.

Prometheus scrapes bot metrics. Worker state and datastore/container measurements require SQL, broker/Redis diagnostics or deployment exporters. Grafana/Loki/Alloy are optional during local verification; start only the services needed for each check.

## outbox and broker recovery

RabbitMQ uses the stable hostname `rabbitmq`; `RABBITMQ_HOSTNAME` can pin an existing node identity. Its volume data is tied to that node name. Preserve the exact existing hostname for an occupied volume. Do not rename its data directories. Before choosing a different node identity, stop ingress and leave dispatcher/consumers running until pending/processing jobs and download ready/unacknowledged counts reach zero. Then stop Beat, dispatcher and consumers, stop RabbitMQ itself and back up the broker volume. Keep the backup until recovery is verified.

PostgreSQL rows remain authoritative when RabbitMQ is unavailable. Dispatcher selects due rows and commits a republish deadline before confirmed publication. An uncertain publication can produce duplicate messages. Worker claims suppress live attempts; a terminal job ignores replay. Broker acknowledgement is not a Telegram delivery receipt.

Publisher socket/confirmation timeouts are three seconds; the complete operation has a five-second POSIX deadline. Beat bounds a tick and rebuilds its heap after timeout. Publisher retries come from the outbox, without inline reconnect loops. These entry points run in the Linux main thread. Worker logs include queue wait from original admission and complete job processing duration; retry queue wait includes previous attempts.

After an outage, restore datastore connectivity, verify migration version, start broker and consumers, and let Beat/dispatcher recover due rows. A publication failure retries after five seconds; a lost dispatcher can wait up to the 120-second dispatch deadline. An abrupt unmarked media-worker loss can wait up to the 720-second lease. Do not shorten a production lease while its worker may still be executing.

For a known dead worker, inspect and lock the exact row before changing its deadline. Leave `delivery_started_at` intact. Marked expired jobs become `failed` with `delivery_unknown`; unmarked jobs can retry. Broker message expiry or disappearance cannot delete the database outbox. Database/volume loss is outside that guarantee.

## uncertain delivery

`delivery_unknown` means Telegram acceptance could not be established or completion state could not be persisted. The same state can also follow a crash after the delivery marker but before POST. No automatic retry or definitive failure notification is sent.

Inspect job ID, user/chat, attempt, timestamps, marker and any stored file ID without exposing tokens or track payloads in public logs. Check the recipient's actual outcome through an operator-supported channel. A confirmed missing file can be requested in a new Telegram message; it receives a new request key and normal quotas. Do not clear the marker or reset terminal status speculatively. Confirmed sends whose completion persistence failed may require a fenced administrative status correction.

Resolve within the seven-day terminal retention window. Telegram HTTP 5xx responses enter the same reconciliation path because delivery may have occurred before the error response.

## backup and restore

Back up PostgreSQL outside its host/volume, encrypt storage, test restore and declare RPO/RTO. Redis cache/rate state is nonpersistent and cannot serve as a durable job backup. Broker data supports handoff; PostgreSQL reconstructs pending dispatch.

Create the dump inside PostgreSQL to avoid binary shell redirection differences:

```text
docker compose exec -T postgres pg_dump -U music -d music -Fc -f /tmp/music.dump
```

Copy the file out with `docker cp`, verify a checksum and remove the container temporary file after confirming the external copy. Restore drills use a separate empty database, never an active application database:

```text
docker compose exec -T postgres createdb -U music -O music music_restore
docker compose exec -T postgres pg_restore -U music -d music_restore --exit-on-error /tmp/music.dump
docker compose exec -T postgres psql -U music -d music_restore -c "select status,count(*) from download_jobs group by status"
```

Verify schema version, row counts, runtime grants and representative job fields. Enable consumers only after reconciliation. A snapshot cannot know about Telegram sends completed after the snapshot. Restored active rows with uncertain external history must be quarantined as failed/delivery_unknown before automatic dispatch, even when their snapshot lacks a delivery marker. Jobs committed after the backup are subject to the declared RPO.

Delete only the named disposable restore database created for the drill. Restoring production requires stopping ingress and all job producers/consumers and selecting the correct backup and destination explicitly.

## migrations and rollback

Take a verified backup and stop job processing before schema maintenance. Apply `alembic upgrade head` using the bootstrap/migration credential. Runtime roles cannot change schema. Prefer a forward correction when active data depends on a new field.

Request-alias support requires the alias table before starting updated ingress. Stop old ingress during deployment; mixed ingress versions do not share alias lookup behavior. Keep aliases while their jobs remain within retention. Dropping the alias table loses duplicate-message identities, so downgrade requires a deliberate decision to discard that replay protection.

The media-profile migration requires updated download workers before automatic-mode ingress. Stop admission, drain or replace old workers, apply the migration and start compatible consumers before enabling ingress. Existing empty media options remain legacy MP3 192.

Before downgrading media-profile storage, drain or explicitly terminalize all active automatic/compact jobs under row locks. Preserve uncertain delivery markers. Dropping profile/prepared fields while those jobs remain pending would reinterpret them as legacy requests. Stopping workers alone does not make this downgrade safe.

Reversing the delivery-marker migration drops recovery information. Before downgrade, drain unmarked active work and terminalize uncertain marked processing under row locks. Use the compatible application image after downgrade. Test upgrade/downgrade on an isolated restored database with no active jobs. Downgrading to Alembic base drops the job table and is not a production rollback procedure.

## isolated verification

Use a unique disposable Compose project and test-only credentials. Unit/integration gates, local Telegram outcomes, worker death and broker restart are separate checks. `loadtest/scenarios/recovery_smoke.py expire` advances only the specified test row's lease; never run it against production.

The fixture worker generates bounded audio with ffmpeg and retains actual Celery, outbox, DB and HTTP delivery. `LOAD_PREPARE_DELAY_SECONDS` and `LOAD_SEND_DELAY_SECONDS` introduce bounded delays only in this test wrapper. The stub exposes outcome controls only on the internal test network. No test wrapper is part of the packaged application entry point.

Load reports stay local. Record reference host, image/runtime, duration, traffic mix, webhook RPS/p95/p99, domain rejection/backpressure, accepted/completed jobs, queue wait, backlog, connection counts, RSS/CPU and tmpfs. External providers and real Telegram require separate permitted checks. Strict egress, digest pinning, vulnerability scans, host failover and backup scheduling belong to deployment acceptance.
