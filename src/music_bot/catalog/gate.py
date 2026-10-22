import asyncio
from collections.abc import Mapping
from time import monotonic

from music_bot.models import Provider
from music_bot.runtime.metrics import PROVIDER_ACTIVE, PROVIDER_CIRCUIT

_HOSTS: Mapping[Provider, str] = {
    Provider.YOUTUBE_MUSIC: "youtube",
    Provider.YOUTUBE: "youtube",
    Provider.SPOTIFY: "spotify",
    Provider.SOUNDCLOUD: "soundcloud",
    Provider.ITUNES: "itunes",
    Provider.BANDCAMP: "bandcamp",
}


class ProviderUnavailable(Exception):
    pass


class ProviderGate:
    def __init__(
        self,
        parallelism: int = 4,
        failure_threshold: int = 3,
        cooldown_seconds: float = 30,
        host_parallelism: Mapping[str, int] | None = None,
    ) -> None:
        if parallelism < 1 or failure_threshold < 1 or cooldown_seconds <= 0:
            raise ValueError("invalid provider gate settings")
        limits = dict.fromkeys(_HOSTS.values(), parallelism)
        if host_parallelism is not None:
            if set(host_parallelism) - limits.keys() or any(
                limit < 1 for limit in host_parallelism.values()
            ):
                raise ValueError("invalid provider host limits")
            limits.update(host_parallelism)
        self._slots = {host: asyncio.Semaphore(limit) for host, limit in limits.items()}
        self._failures = dict.fromkeys(self._slots, 0)
        self._open_until = dict.fromkeys(self._slots, 0.0)
        self._failure_threshold = failure_threshold
        self._cooldown_seconds = cooldown_seconds

    async def acquire(self, provider: Provider, timeout: float) -> str:
        host = _HOSTS[provider]
        if monotonic() < self._open_until[host]:
            raise ProviderUnavailable("provider circuit is open")
        if self._open_until[host]:
            PROVIDER_CIRCUIT.labels(host).set(0)
        try:
            await asyncio.wait_for(self._slots[host].acquire(), timeout=timeout)
        except TimeoutError as error:
            raise ProviderUnavailable("provider has no free slot") from error
        if monotonic() < self._open_until[host]:
            self._slots[host].release()
            raise ProviderUnavailable("provider circuit is open")
        PROVIDER_ACTIVE.labels(host).inc()
        return host

    def release(self, host: str) -> None:
        PROVIDER_ACTIVE.labels(host).dec()
        self._slots[host].release()

    def succeeded(self, provider: Provider) -> None:
        host = _HOSTS[provider]
        if monotonic() < self._open_until[host]:
            return
        self._failures[host] = 0
        self._open_until[host] = 0.0
        PROVIDER_CIRCUIT.labels(host).set(0)

    def failed(self, provider: Provider) -> None:
        host = _HOSTS[provider]
        if monotonic() < self._open_until[host]:
            return
        self._failures[host] += 1
        if self._failures[host] >= self._failure_threshold:
            self._open_until[host] = monotonic() + self._cooldown_seconds
            PROVIDER_CIRCUIT.labels(host).set(1)
