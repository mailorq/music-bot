import os
import random
from pathlib import Path

from locust import HttpUser, LoadTestShape, between, task

from loadtest import locustfile as traffic


def paused(kind: str) -> bool:
    path = os.getenv(f"LOAD_PAUSE_{kind}_FILE")
    return bool(path and Path(path).exists())


class ReadUser(HttpUser):
    weight = 9
    wait_time = between(0.2, 0.6)
    _webhook = traffic.BotUser._webhook
    _callback_data = traffic.BotUser._callback_data

    @task
    def read(self) -> None:
        if paused("ALL"):
            return
        choice = random.randrange(10)
        if choice < 8:
            traffic.BotUser.cached_search(self)
        elif choice == 8:
            traffic.BotUser.reject_wrong_secret(self)
        else:
            traffic.BotUser.reject_untrusted_direct_url(self)


class DownloadUser(HttpUser):
    weight = 1
    wait_time = between(3, 5)
    _webhook = traffic.BotUser._webhook
    _callback_data = traffic.BotUser._callback_data

    @task
    def download(self) -> None:
        if paused("WRITES") or paused("ALL"):
            return
        traffic.BotUser.direct_track(self)


class SteadyAndSoak(LoadTestShape):
    def tick(self) -> tuple[int, float] | None:
        elapsed = self.get_run_time()  # type: ignore[no-untyped-call]
        steady = int(os.getenv("LOAD_STEADY_SECONDS", "300"))
        soak = int(os.getenv("LOAD_SOAK_SECONDS", "1200"))
        if elapsed < steady:
            return 10, 2
        if elapsed < steady + soak:
            return 30, 5
        return None
