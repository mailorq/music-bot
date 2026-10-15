import asyncio
import subprocess
import sys
from typing import Any

import pytest

from music_bot.runtime import processes


async def test_cancelled_spawn_retains_capacity_until_the_process_is_reaped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    created, release = asyncio.Event(), asyncio.Event()
    children: list[asyncio.subprocess.Process] = []
    original = asyncio.create_subprocess_exec

    async def delayed(*args: str, **kwargs: Any) -> asyncio.subprocess.Process:
        process = await original(*args, **kwargs)
        children.append(process)
        created.set()
        await release.wait()
        return process

    monkeypatch.setattr(processes.asyncio, "create_subprocess_exec", delayed)
    monkeypatch.setattr(
        processes, "python_child", lambda _: [sys.executable, "-c", "import time; time.sleep(60)"]
    )
    slots = asyncio.Semaphore(1)
    task = asyncio.create_task(processes.run_python("probe", b"", timeout=10, slots=slots))
    try:
        await asyncio.wait_for(created.wait(), 3)
        task.cancel()
        await asyncio.sleep(0)
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done() and slots.locked()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 3)
        assert children[0].returncode is not None
        assert not slots.locked()
    finally:
        release.set()
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)


def test_sync_timeout_reaps_the_process(monkeypatch: pytest.MonkeyPatch) -> None:
    children: list[subprocess.Popen[bytes]] = []
    original = subprocess.Popen

    def create(*args: Any, **kwargs: Any) -> subprocess.Popen[bytes]:
        process = original(*args, **kwargs)
        children.append(process)
        return process

    monkeypatch.setattr(processes.subprocess, "Popen", create)
    monkeypatch.setattr(
        processes, "python_child", lambda _: [sys.executable, "-c", "import time; time.sleep(60)"]
    )
    with pytest.raises(subprocess.TimeoutExpired):
        processes.run_python_sync("probe", b"", timeout=0.1)
    assert len(children) == 1 and children[0].returncode is not None


def test_sync_failure_keeps_the_exit_code(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        processes, "python_child", lambda _: [sys.executable, "-c", "raise SystemExit(7)"]
    )
    with pytest.raises(subprocess.CalledProcessError) as error:
        processes.run_python_sync("probe", b"", timeout=3)
    assert error.value.returncode == 7
