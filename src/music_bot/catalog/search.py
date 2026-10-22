import asyncio
import logging
from collections.abc import Awaitable, Callable, Sequence
from contextlib import AsyncExitStack
from time import monotonic

from rapidfuzz import fuzz

from music_bot.catalog.gate import ProviderGate, ProviderUnavailable
from music_bot.catalog.providers import SearchBackend
from music_bot.catalog.sdk.provider import SDKBusy
from music_bot.models import Provider, Track
from music_bot.runtime.metrics import PROVIDER_LATENCY, PROVIDER_REQUESTS
from music_bot.runtime.processes import ProcessBusy

logger = logging.getLogger(__name__)


class SearchBusyError(Exception):
    pass


class SearchService:
    def __init__(
        self,
        providers: Sequence[SearchBackend],
        timeout_seconds: float = 4.0,
        provider_parallelism: int = 4,
        youtube_fallback: SearchBackend | None = None,
        admit: Callable[[Provider], Awaitable[bool]] | None = None,
        gate: ProviderGate | None = None,
    ) -> None:
        self._providers = providers
        self._timeout_seconds = timeout_seconds
        self._youtube_fallback = youtube_fallback
        self._admit = admit
        self._running: set[asyncio.Task[list[Track]]] = set()
        self._gate = gate or ProviderGate(parallelism=provider_parallelism)
        self._closing = False

    async def search(self, query: str, limit: int) -> list[Track]:
        if self._closing:
            raise SearchBusyError("search is shutting down")
        deadline = monotonic() + self._timeout_seconds

        async def run(provider: SearchBackend) -> list[tuple[list[Track], bool]]:
            result = await self._run_provider(provider, query, limit, deadline)
            tracks, ok = result
            batches = [result]
            if (
                provider.name is Provider.YOUTUBE_MUSIC
                and ok
                and not tracks
                and self._youtube_fallback is not None
                and monotonic() < deadline
            ):
                fallback = await self._run_provider(self._youtube_fallback, query, limit, deadline)
                batches.append(fallback)
            return batches

        grouped = await asyncio.gather(*(run(provider) for provider in self._providers))
        batches = [batch for group in grouped for batch in group]
        if batches and not any(ok for _, ok in batches):
            raise SearchBusyError("all providers unavailable")
        unique: dict[tuple[str, str], Track] = {}
        for batch, _ in batches:
            for track in batch:
                unique[(track.provider, track.provider_id)] = track
        if not unique and any(not ok for _, ok in batches):
            raise SearchBusyError("a provider was unavailable during an empty search")
        return sorted(
            unique.values(),
            key=lambda track: fuzz.WRatio(query, f"{track.title} {track.artist}"),
            reverse=True,
        )[:limit]

    async def _run_provider(
        self, provider: SearchBackend, query: str, limit: int, deadline: float
    ) -> tuple[list[Track], bool]:
        started = monotonic()
        try:
            host = await self._gate.acquire(
                provider.name, timeout=max(0.001, deadline - monotonic())
            )
        except ProviderUnavailable:
            PROVIDER_REQUESTS.labels(provider.name.value, "busy").inc()
            return [], False

        if self._admit is not None:
            remaining = deadline - monotonic()
            if remaining <= 0 or self._closing:
                self._gate.release(host)
                PROVIDER_REQUESTS.labels(provider.name.value, "busy").inc()
                return [], False
            try:
                admitted = await asyncio.wait_for(self._admit(provider.name), timeout=remaining)
            except asyncio.CancelledError:
                self._gate.release(host)
                raise
            except TimeoutError:
                self._gate.release(host)
                PROVIDER_REQUESTS.labels(provider.name.value, "busy").inc()
                return [], False
            except Exception:
                self._gate.release(host)
                PROVIDER_REQUESTS.labels(provider.name.value, "admission_error").inc()
                return [], False
            if not admitted:
                self._gate.release(host)
                PROVIDER_REQUESTS.labels(provider.name.value, "limited").inc()
                return [], False

        if monotonic() >= deadline or self._closing:
            self._gate.release(host)
            PROVIDER_REQUESTS.labels(provider.name.value, "busy").inc()
            return [], False

        task = asyncio.create_task(provider.asearch(query, limit))
        self._running.add(task)

        def release_slot(done: asyncio.Task[list[Track]]) -> None:
            self._running.discard(done)
            self._gate.release(host)
            if not done.cancelled():
                done.exception()

        task.add_done_callback(release_slot)
        try:
            tracks = await asyncio.wait_for(
                task,
                timeout=max(0.001, deadline - monotonic()),
            )
            self._gate.succeeded(provider.name)
            PROVIDER_REQUESTS.labels(provider.name.value, "ok").inc()
            return tracks, True
        except SDKBusy, ProcessBusy:
            PROVIDER_REQUESTS.labels(provider.name.value, "busy").inc()
        except TimeoutError:
            self._gate.failed(provider.name)
            PROVIDER_REQUESTS.labels(provider.name.value, "timeout").inc()
            logger.warning("provider timed out", extra={"provider": provider.name})
        except Exception as error:
            self._gate.failed(provider.name)
            PROVIDER_REQUESTS.labels(provider.name.value, "error").inc()
            logger.error(
                "provider search failed",
                extra={"provider": provider.name.value, "error_type": type(error).__name__},
            )
        finally:
            PROVIDER_LATENCY.labels(provider.name.value).observe(monotonic() - started)
        return [], False

    async def aclose(self) -> None:
        self._closing = True
        running = list(self._running)
        for task in running:
            task.cancel()
        if running:
            await asyncio.gather(*running, return_exceptions=True)
        async with AsyncExitStack() as stack:
            for provider in [
                *self._providers,
                *([self._youtube_fallback] if self._youtube_fallback else []),
            ]:
                close = getattr(provider, "aclose", None)
                if callable(close):
                    stack.push_async_callback(close)
