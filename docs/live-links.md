# live url verification

Checked on 2026-10-03 local time. Independent read-only reviews preceded implementation. Post-change review found no confirmed critical/high defect in the changed components. Parser acceptance, live metadata, media preparation and the Telegram stub are separate checks.

## confirmed defects

| Severity | Evidence | Impact | Resolution |
|---|---|---|---|
| Critical | Container `python-guard` reported `/usr/local` as `sys.prefix`; importing project modules raised `ModuleNotFoundError` | Guarded metadata, search fallback and media children lost installed packages and failed immediately | Set actual interpreter path in `argv[0]` before `execv`; CI verifies all affected imports and `/app/.venv` through the guard |
| Medium | Live Spotify `/intl-fr/track/0HNYNlw8qpQl0tIV6eDiJm` failed parsing | Localized single-track links were silently dropped | Accept optional `intl-` plus two lowercase letters; normalize to `/track/<id>` |
| Medium | Live Apple slugless paths and encoded Japanese slugs failed parsing | Valid single-track links were silently dropped | Accept an optional validated display slug; normalize to country/song ID |
| Medium | Apple JP lookup omitted `country` and returned US metadata | Storefront, localized title and regional availability were lost | Pass URL country to fixed lookup under a three-second deadline and 64 KiB response bound |
| Medium | New raw Unicode Apple input passed direct parsing but failed the short-link classifier | Valid input did not reach metadata | Apply ASCII rules after short-host selection; verify the complete handler route |

The earlier native smoke imported only stdlib `time` through `python-guard`; project imports ran through ordinary `python`. Both checks passed while guarded application children were broken. CI now tests the exact interpreter path used by `python_child()`.

## supported corpus

The corpus contains 17 positive input variants, 12 rejected inputs and four real short-link cases. Equivalent URLs share one metadata lookup. It covers declared URL families and representative variants; individual catalog availability remains external.

| Source | Accepted forms | Real result |
|---|---|---|
| YouTube Music | `music.youtube.com/watch?v=<id>` | Metadata: 213 seconds; shared YouTube media path passed |
| YouTube | Bare, `www` and `m` watch hosts; `youtu.be/<id>` | Canonical ID and real metadata passed; playlist/tracking parameters stripped |
| Spotify | `/track/<id>` and `/intl-fr/track/<id>` | Parser passed; credentialed metadata skipped |
| Spotify short link | `spotify.link/TIG6rLB7yDb` | One track resolved through fixed oEmbed in 855 ms; real playlist short link rejected |
| Apple Music | US song/album selector; JP slugless, raw Japanese and encoded paths | US/JP identity and country preserved; real durations 213/268 seconds |
| SoundCloud | Public canonical and `www` artist/track paths | Exact production adapter returned a 335-second track using a temporary public frontend identifier; media passed |
| SoundCloud short link | `on.soundcloud.com/4omXMEMeAitNr3mK6` | One HEAD resolved a public track in 151 ms; real `/sets/` redirect rejected without fetching its target |
| Bandcamp | `kevinmacleod.bandcamp.com/track/wholesome` | Metadata: 363 seconds; media passed |

The post-fix container runner produced **39 passed, 0 failed, 3 skipped**. Skips are two Spotify track lookups and one configured SoundCloud lookup because credentials are absent. The separate SoundCloud public-client probe verifies the selected adapter, not deployment credentials. The preceding cold run hit Spotify's two-second deadline once while images were downloading; it failed closed and the controlled rerun succeeded. Deadlines were retained.

| Prepared media | ffprobe duration | MP3 bytes | Probe time | Cover/tags/cleanup |
|---|---|---|---|---|
| YouTube Music direct | 213.072 s | 5,151,630 | 12.524 s | Attached JPEG, title, artist and cleanup passed |
| Apple metadata -> YouTube | 211.992 s | 5,092,065 | 11.097 s | Attached JPEG, title, artist and cleanup passed |
| SoundCloud direct | 335.047 s | 8,043,778 | 10.292 s | Attached JPEG, title, artist and cleanup passed |
| Bandcamp direct | Production duration verification passed | 8,843,404 | 7.992 s for audio recheck | Attached cover, title, artist and cleanup passed |

These are sequential sample timings with one media process, two CPUs, 1 GiB, a non-root read-only container, dropped capabilities and a 512 MiB tmpfs. They include upstream work and exclude Telegram delivery. Encoding uses ffmpeg/libmp3lame. The parent-death test also terminated guarded Python and ffmpeg after killing their parent.

Raw records: [source corpus](verification/live-sources-2026-10-03.json), [additional media probes](verification/media-sources-2026-10-03.json), [load result](verification/load-2026-10-03.json).

## webhook and load verification

Webhook smoke passed 15 accepted forms across six provider values, invalid secret rejection, silent malicious/non-track rejection and replay. Real handlers, PostgreSQL and Redis used synthetic providers and a Telegram API stub. Delivery workers were disabled. PostgreSQL held 20 pending rows and zero duplicate active user/provider/track rows; manual outbox dispatch produced 20 ready RabbitMQ messages.

| Metric | Local 60-second result |
|---|---|
| Users / spawn rate | 10 / 5 per second |
| Aggregate requests / rate | 4,457 / 74.60 per second |
| Webhook POSTs / stub GETs | 2,430 / 2,027 |
| Aggregate p95 / p99 | 14 ms / 22 ms |
| Valid direct requests / p95 / p99 | 454 / 23 ms / 34 ms |
| Newly admitted / backpressure direct responses | 4 / 450 |
| HTTP/assertion failures | 0 |
| Bot memory before / after | 215.6 / 217.4 MiB |
| PostgreSQL memory before / after | 49.15 / 54.32 MiB |
| Rate/cache Redis memory after | 4.555 / 6.586 MiB |
| PostgreSQL connections after | 3 idle; the active connection was the measurement query |
| Rate/cache Redis connections after | 6 / 5, including probes; zero blocked clients |

The admission cap was saturated. Zero failures includes explicit backpressure and does not mean all links created jobs. Memory snapshots show bounded usage in this short run; they do not establish absence of long-run leaks. The local load image used `82243e6`; the later native-only change does not execute in this synthetic provider path. [CI for c732a67](https://github.com/mailorq/music-bot/actions/runs/37068518973) passed quality, 13 service integration tests and container load verification. The local non-integration suite passed 228 tests; strict mypy checked 30 source files.

## transport and release limits

No gRPC, Kafka or Rust parser was introduced. The confirmed blocker was interpreter startup, fixed in the existing native guard. Provider deadlines, credentials, recording matching and media work dominate the verified path. Synthetic load supplies no measured benefit for an additional service or broker migration. RabbitMQ/outbox and current admission caps remain in place.

Scoped zero-finding: no remaining confirmed critical/high defect was found in the changed URL boundaries, guarded interpreter startup and tested sample pipelines. Full production readiness remains unconfirmed: Spotify credentialed metadata, real Telegram delivery, arbitrary catalog tracks, sustained memory behavior and infrastructure failover were not verified. Existing egress and at-least-once delivery limits apply.

## official sources

- [Spotify localized track](https://open.spotify.com/intl-fr/track/0HNYNlw8qpQl0tIV6eDiJm) and [oEmbed contract](https://developer.spotify.com/documentation/embeds/tutorials/using-the-oembed-api)
- [Spotify track fixture](https://community.spotify.com/t5/Android/Shared-links-doesn-t-work/m-p/5645069/highlight/true) and [playlist fixture](https://community.spotify.com/t5/Other-Podcasts-Partners-etc/How-can-I-create-a-shorter-spotify-link-instead-of-open-spotify/m-p/5956616); user posts on Spotify's official Community, corroborated by live responses
- [Apple localized song](https://music.apple.com/jp/song/1549485434) and [keyless lookup](https://developer.apple.com/library/archive/documentation/AudioVideo/Conceptual/iTuneSearchAPI/LookupExamples.html)
- [SoundCloud description with short link](https://soundcloud.com/k92label/the-sound-of-noah-tauber) and [official API guide](https://developers.soundcloud.com/docs/api/guide); selected `soundcloud-v2` uses the separate unofficial frontend API
- [Bandcamp sample and license](https://kevinmacleod.bandcamp.com/track/wholesome)
- [YouTube sample](https://www.youtube.com/watch?v=dQw4w9WgXcQ)
