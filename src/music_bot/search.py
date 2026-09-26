import asyncio
import logging
from collections.abc import Sequence
from time import monotonic

from rapidfuzz import fuzz

from music_bot.metrics import PROVIDER_LATENCY, PROVIDER_REQUESTS
from music_bot.models import Track
from music_bot.providers import SearchProvider

logger = logging.getLogger(__name__)


class SearchBusyError(Exception):
    pass


class SearchService:
    def __init__(
        self,
        providers: Sequence[SearchProvider],
        timeout_seconds: float = 4.0,
        provider_parallelism: int = 4,
    ) -> None:
        self._providers = providers
        self._timeout_seconds = timeout_seconds
        self._slots = {
            provider.name: asyncio.Semaphore(provider_parallelism) for provider in providers
        }

    async def search(self, query: str, limit: int) -> list[Track]:
        batches = await asyncio.gather(
            *(self._run_provider(provider, query, limit) for provider in self._providers)
        )
        if batches and not any(ok for _, ok in batches):
            raise SearchBusyError("all providers unavailable")
        unique: dict[tuple[str, str], Track] = {}
        for batch, _ in batches:
            for track in batch:
                unique[(track.provider, track.provider_id)] = track
        return sorted(
            unique.values(),
            key=lambda track: fuzz.WRatio(query, f"{track.title} {track.artist}"),
            reverse=True,
        )[:limit]

    async def _run_provider(
        self, provider: SearchProvider, query: str, limit: int
    ) -> tuple[list[Track], bool]:
        started = monotonic()
        deadline = started + self._timeout_seconds
        semaphore = self._slots[provider.name]
        try:
            await asyncio.wait_for(semaphore.acquire(), timeout=max(0.001, deadline - monotonic()))
        except TimeoutError:
            PROVIDER_REQUESTS.labels(provider.name.value, "busy").inc()
            return [], False

        task = asyncio.create_task(asyncio.to_thread(provider.search, query, limit))

        def release_slot(done: asyncio.Task[list[Track]]) -> None:
            semaphore.release()
            if not done.cancelled():
                done.exception()

        task.add_done_callback(release_slot)
        try:
            tracks = await asyncio.wait_for(
                asyncio.shield(task), timeout=max(0.001, deadline - monotonic())
            )
            PROVIDER_REQUESTS.labels(provider.name.value, "ok").inc()
            return tracks, True
        except TimeoutError:
            PROVIDER_REQUESTS.labels(provider.name.value, "timeout").inc()
            logger.warning("provider timed out", extra={"provider": provider.name})
        except Exception as error:
            PROVIDER_REQUESTS.labels(provider.name.value, "error").inc()
            logger.error(
                "provider search failed",
                extra={"provider": provider.name.value, "error_type": type(error).__name__},
            )
        finally:
            PROVIDER_LATENCY.labels(provider.name.value).observe(monotonic() - started)
        return [], False
