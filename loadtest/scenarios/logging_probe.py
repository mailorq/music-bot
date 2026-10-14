import asyncio
import io
import json
import logging
import time
from collections.abc import Callable
from contextlib import redirect_stderr

from music_bot.runtime.logging import JsonFormatter, configure_logging, shutdown_logging


class SlowStream(io.StringIO):
    def write(self, text: str) -> int:
        time.sleep(0.02)
        return super().write(text)


async def measure(emit: Callable[[], object]) -> float:
    loop = asyncio.get_running_loop()
    lags: list[float] = []

    async def ticks() -> None:
        expected = loop.time() + 0.005
        for _ in range(10):
            await asyncio.sleep(max(0, expected - loop.time()))
            lags.append(loop.time() - expected)
            expected += 0.005

    ticker = asyncio.create_task(ticks())
    await asyncio.sleep(0)
    for _ in range(10):
        emit()
    await ticker
    return round(max(lags) * 1000, 3)


def run() -> None:
    with SlowStream() as direct_stream, SlowStream() as queued_stream:
        direct = logging.StreamHandler(direct_stream)
        direct.setFormatter(JsonFormatter(""))
        record = logging.LogRecord("probe", logging.INFO, "", 0, "probe event", (), None)
        try:
            direct_lag = asyncio.run(measure(lambda: direct.handle(record)))
        finally:
            direct.close()
        with redirect_stderr(queued_stream):
            configure_logging("")
            try:
                queued_lag = asyncio.run(measure(lambda: logging.info("probe event")))
            finally:
                drained = shutdown_logging()
        direct_count = len(direct_stream.getvalue().splitlines())
        queued_count = len(queued_stream.getvalue().splitlines())
    if not drained or direct_count != 10 or queued_count != 10:
        raise RuntimeError("logging probe lost records")
    print(
        json.dumps(
            {
                "sink_delay_ms": 20,
                "records": 10,
                "direct_max_loop_lag_ms": direct_lag,
                "queued_max_loop_lag_ms": queued_lag,
                "direct_records": direct_count,
                "queued_records": queued_count,
                "drained": drained,
                "scope": "synthetic slow sink; no throughput or production latency claim",
            }
        )
    )


if __name__ == "__main__":
    run()
