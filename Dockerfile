FROM ghcr.io/astral-sh/uv:0.12.18 AS uv
FROM denoland/deno:bin-2.9.7 AS deno

FROM python:3.14-slim AS media-guard
RUN apt-get update \
    && apt-get install -y --no-install-recommends gcc libc6-dev \
    && rm -rf /var/lib/apt/lists/*
COPY native/ffmpeg_guard.c /tmp/ffmpeg_guard.c
RUN gcc -std=c11 -O2 -Wall -Wextra -Werror -o /ffmpeg_guard /tmp/ffmpeg_guard.c

FROM python:3.14-slim AS builder
COPY --from=uv /uv /uvx /bin/
WORKDIR /app
ENV UV_LINK_MODE=copy
COPY pyproject.toml uv.lock README.md ./
COPY src ./src
RUN uv sync --locked --no-dev --no-editable

FROM python:3.14-slim AS runtime
COPY --from=deno /deno /usr/local/libexec/deno
RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg \
    && ffmpeg -hide_banner -encoders 2>/dev/null | grep -q libmp3lame \
    && /usr/local/libexec/deno --version \
    && rm -rf /var/lib/apt/lists/* \
    && useradd --create-home --uid 10001 app \
    && mkdir -p /var/log/music-bot /loadtest \
    && chown app:app /var/log/music-bot
RUN /usr/local/bin/python -m pip uninstall --yes pip \
    && rm -rf /usr/local/lib/python3.14/ensurepip \
    && rm -f /usr/local/bin/pip /usr/local/bin/pip3 /usr/local/bin/pip3.14
COPY --from=media-guard /ffmpeg_guard /usr/local/bin/ffmpeg
COPY --from=media-guard /ffmpeg_guard /usr/local/bin/ffprobe
COPY --from=media-guard /ffmpeg_guard /usr/local/bin/python-guard
COPY --from=media-guard /ffmpeg_guard /usr/local/bin/deno
WORKDIR /app
COPY --from=builder /app/.venv /app/.venv
COPY alembic.ini ./
COPY migrations ./migrations
ENV PATH="/app/.venv/bin:${PATH}"
ENV PYTHONDONTWRITEBYTECODE=1
USER app
ENTRYPOINT ["python", "-m", "music_bot.runtime.egress"]
CMD ["music-bot"]

FROM python:3.14-slim AS egress-policy
RUN apt-get update \
    && apt-get install -y --no-install-recommends nftables \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /opt
COPY src/music_bot/__init__.py ./music_bot/__init__.py
COPY src/music_bot/runtime/__init__.py src/music_bot/runtime/egress.py src/music_bot/runtime/egress_policy.py ./music_bot/runtime/
ENV PYTHONDONTWRITEBYTECODE=1
ENTRYPOINT ["python", "-m", "music_bot.runtime.egress_policy"]

FROM runtime AS production
