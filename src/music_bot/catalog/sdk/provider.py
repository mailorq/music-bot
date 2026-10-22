import asyncio
from contextlib import AsyncExitStack
from typing import Self

from pydantic import SecretStr

from music_bot.catalog.sdk.protocol import (
    REQUEST_LIMIT,
    RESPONSE_LIMIT,
    SDKConfig,
    SDKLookup,
    SDKName,
    SDKReady,
    SDKRequest,
    SDKResponse,
    SDKSearch,
)
from music_bot.models import DirectTrackUrl, Provider, SearchQuery, Track
from music_bot.runtime.processes import python_process

SDK_STARTUP_TIMEOUT_SECONDS = 10


class SDKUnavailable(Exception):
    pass


class SDKBusy(Exception):
    pass


class SDKProvider:
    def __init__(
        self,
        name: SDKName,
        client_id: SecretStr | None = None,
        client_secret: SecretStr | None = None,
        search_timeout: float = 4,
    ) -> None:
        self.name: Provider = name
        self._config = SDKConfig(
            provider=name, client_id=client_id, client_secret=client_secret
        ).wire()
        if len(self._config) + 1 > REQUEST_LIMIT or not 0 < search_timeout <= 30:
            raise ValueError("invalid sdk provider settings")
        self._search_timeout = search_timeout
        self._lock = asyncio.Lock()
        self._stack = AsyncExitStack()
        self._process: asyncio.subprocess.Process | None = None
        self._sequence = 0
        self._calls: set[asyncio.Task[object]] = set()
        self._closing = False

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *args: object) -> None:
        await self.aclose()

    async def asearch(self, query: str, limit: int) -> list[Track]:
        return await self._call(
            SDKSearch(query=SearchQuery(text=query), limit=limit), self._search_timeout
        )

    async def warmup(self) -> None:
        await self._call(None, SDK_STARTUP_TIMEOUT_SECONDS)

    async def alookup(self, direct: DirectTrackUrl) -> Track:
        if direct.provider is not self.name:
            raise ValueError("provider mismatch")
        return (await self._call(SDKLookup(direct=direct), 8))[0]

    async def _call(self, request: SDKRequest | None, timeout: float) -> list[Track]:
        if self._closing:
            raise SDKUnavailable("sdk provider is shutting down")
        # the shared provider gate owns waiting; bypass calls must not queue behind ipc
        if self._lock.locked():
            raise SDKBusy("sdk provider is busy")
        task = asyncio.current_task()
        if task is None:
            raise RuntimeError("sdk request requires an asyncio task")
        self._calls.add(task)
        try:
            async with asyncio.timeout(timeout), self._lock:
                if self._closing:
                    raise SDKUnavailable("sdk provider is shutting down")
                try:
                    if self._process is None:
                        self._process = await self._stack.enter_async_context(
                            python_process("music_bot.catalog.sdk.worker")
                        )
                        await self._write(self._config)
                        SDKReady.model_validate_json(await self._read())
                    if request is None:
                        return []
                    self._sequence += 1
                    request = request.model_copy(update={"request_id": self._sequence})
                    await self._write(request.model_dump_json().encode())
                    response = SDKResponse.model_validate_json(await self._read())
                    if response.request_id != request.request_id:
                        raise ValueError("sdk response request changed")
                    if any(track.provider is not self.name for track in response.tracks):
                        raise ValueError("sdk response provider changed")
                    if isinstance(request, SDKSearch):
                        if len(response.tracks) > request.limit or any(
                            track.direct for track in response.tracks
                        ):
                            raise ValueError("sdk search response is invalid")
                    elif response.error is None and (
                        len(response.tracks) != 1
                        or not response.tracks[0].direct
                        or response.tracks[0].provider_id != request.direct.track_id
                        or response.tracks[0].url != request.direct.clean_url
                    ):
                        raise ValueError("sdk lookup identity changed")
                except (ValueError, OSError) as error:
                    await self._discard()
                    raise SDKUnavailable("sdk transport or response is invalid") from error
                except BaseException:
                    # a partial response cannot be reused by the next request
                    await self._discard()
                    raise
            if response.error == "invalid":
                raise ValueError("provider metadata is invalid")
            if response.error == "unavailable":
                raise SDKUnavailable("provider request failed")
            return response.tracks
        finally:
            self._calls.discard(task)

    async def _write(self, payload: bytes) -> None:
        if len(payload) + 1 > REQUEST_LIMIT:
            raise ValueError("sdk request frame is too large")
        if self._process is None or self._process.stdin is None:
            raise RuntimeError("sdk input pipe is unavailable")
        self._process.stdin.write(payload + b"\n")
        await self._process.stdin.drain()

    async def _read(self) -> bytes:
        if self._process is None or self._process.stdout is None:
            raise RuntimeError("sdk output pipe is unavailable")
        line = await self._process.stdout.readline()
        if not line.endswith(b"\n") or len(line) > RESPONSE_LIMIT:
            raise ValueError("sdk response frame is invalid")
        return line

    async def _discard(self) -> None:
        stack, self._stack = self._stack, AsyncExitStack()
        self._process = None
        await stack.aclose()

    async def aclose(self) -> None:
        self._closing = True
        calls = list(self._calls)
        for task in calls:
            task.cancel()
        if calls:
            await asyncio.gather(*calls, return_exceptions=True)
        async with self._lock:
            await self._discard()
