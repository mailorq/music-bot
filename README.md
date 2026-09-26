# music bot

telegram bot for music search across youtube music, soundcloud and spotify, with mp3 delivery

## local launch

1. copy `.env.example` to `.env` and set `BOT_TOKEN` and `GRAFANA_ADMIN_PASSWORD`
2. set `SPOTIFY_CLIENT_ID` and `SPOTIFY_CLIENT_SECRET` to enable spotify search
3. set `SOUNDCLOUD_CLIENT_ID` to enable soundcloud search
4. run `docker compose up --build`

the default launch uses telegram polling. for webhook mode, set `WEBHOOK_BASE_URL` and `WEBHOOK_SECRET`, then route `/webhook` through a tls proxy to port 8080. run a single polling replica; scale webhook replicas only behind a shared ingress

`yt-dlp` downloads source audio. system `ffmpeg` with `libmp3lame` converts it to mp3 and writes title, artist and available cover art. spotify supplies metadata only; for its results the downloader searches for a matching youtube source and labels this behavior in the track card

the local docker setup uses development credentials for postgresql and rabbitmq. update those credentials before any shared deployment

grafana is available at `http://localhost:3000` with the provisioned music bot dashboard. prometheus scrapes the bot at port 9100 inside compose; alloy sends application container logs to loki. the local alloy configuration reads the docker socket, so keep this compose stack on a trusted development host

## quality checks

```text
uv sync --locked --extra dev
uv run ruff check src tests migrations
uv run ruff format --check src tests migrations
uv run mypy
uv run pytest -q -m "not integration"
```

the implementation plan and operational limits are in [docs/architecture.md](docs/architecture.md)
