import os
import time
from pathlib import Path


def wait_barrier(name: str, fallback_seconds: float) -> None:
    directory = os.getenv("LOAD_FAULT_CONTROL_DIRECTORY")
    if directory is None:
        time.sleep(fallback_seconds)
        return
    path = Path(directory) / name
    deadline = time.monotonic() + 180
    while path.exists():
        if time.monotonic() >= deadline:
            raise TimeoutError("fixture barrier was not released")
        time.sleep(0.05)
