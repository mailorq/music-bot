import asyncio
import faulthandler
import json
import os
import shutil
import signal
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic
from typing import Any
from unittest.mock import patch

from music_bot.runtime import processes

_DENO = """
import logging, os, shutil
from types import SimpleNamespace
from yt_dlp.extractor.youtube.jsc._builtin.deno import DenoJCP
class Runtime:
    runtime_info = SimpleNamespace(path=shutil.which('deno'))
    logger = logging.getLogger('process-probe')
    _clean_stderr = DenoJCP._clean_stderr
    def _get_env_options(self):
        return os.environ.copy()
output = DenoJCP._run_deno(Runtime(), 'await new Promise(r => setTimeout(r, 60000));', [])
print(output.strip(), flush=True)
"""
_DETACHED = """
import subprocess, time
subprocess.Popen(['deno', 'eval', 'await new Promise(r => setTimeout(r, 60000));'],
    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
time.sleep(1)
"""
_FFMPEG = """
import subprocess, time
subprocess.Popen(['ffmpeg','-hide_banner','-loglevel','error','-re','-f','lavfi',
    '-i','sine=frequency=440','-f','null','-'],
    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
time.sleep(60)
"""


def native_mp3() -> None:
    with TemporaryDirectory() as directory:
        path = str(Path(directory) / "sample.mp3")
        subprocess.run(
            [
                "ffmpeg",
                "-hide_banner",
                "-loglevel",
                "error",
                "-f",
                "lavfi",
                "-i",
                "sine=frequency=440:duration=1",
                "-c:a",
                "libmp3lame",
                path,
            ],
            check=True,
            timeout=10,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
        )
        result = subprocess.run(
            [
                "ffprobe",
                "-v",
                "error",
                "-select_streams",
                "a:0",
                "-show_entries",
                "stream=codec_name",
                "-of",
                "default=noprint_wrappers=1:nokey=1",
                path,
            ],
            check=True,
            timeout=5,
            capture_output=True,
            text=True,
        )
        assert result.stdout.strip() == "mp3"


def children(pid: int) -> list[int]:
    try:
        return [
            int(value) for value in Path(f"/proc/{pid}/task/{pid}/children").read_text().split()
        ]
    except FileNotFoundError:
        return []


def descendants(pid: int) -> set[int]:
    found: set[int] = set()
    pending = children(pid)
    while pending:
        child = pending.pop()
        if child not in found:
            found.add(child)
            pending.extend(children(child))
    return found


async def runtime_started(
    pid: int, executable: str = "/usr/local/libexec/deno"
) -> tuple[int, set[int]]:
    deadline = monotonic() + 5
    while monotonic() < deadline:
        owned = descendants(pid)
        for child in owned:
            try:
                if Path(f"/proc/{child}/exe").readlink() == Path(executable):
                    return child, owned
            except FileNotFoundError:
                pass
        await asyncio.sleep(0.01)
    raise AssertionError(f"{executable} did not start")


def assert_reaped(pids: set[int]) -> None:
    assert not [pid for pid in pids if Path(f"/proc/{pid}").exists()], "owned processes survived"


async def wait_reaped(pids: set[int]) -> None:
    deadline = monotonic() + 5
    while any(Path(f"/proc/{pid}").exists() for pid in pids) and monotonic() < deadline:
        await asyncio.sleep(0.01)
    assert_reaped(pids)


async def cancellation(action: str) -> None:
    created, release = asyncio.Event(), asyncio.Event()
    spawned: list[asyncio.subprocess.Process] = []
    original = asyncio.create_subprocess_exec

    async def create(*args: str, **kwargs: Any) -> asyncio.subprocess.Process:
        process = await original(*args, **kwargs)
        spawned.append(process)
        created.set()
        if action == "spawn_cancel":
            await release.wait()
        return process

    with patch.object(asyncio, "create_subprocess_exec", create):
        slots = asyncio.Semaphore(1)
        task = asyncio.create_task(processes.run_python("deno", b"", timeout=3, slots=slots))
        try:
            await asyncio.wait_for(created.wait(), 5)
            process = spawned[0]
            _, owned = await runtime_started(process.pid)
            if action != "timeout":
                task.cancel()
                await asyncio.sleep(0)
                task.cancel()
                if action == "spawn_cancel":
                    await asyncio.sleep(0)
                    assert not task.done() and slots.locked()
                    release.set()
            try:
                await task
            except asyncio.CancelledError:
                assert action != "timeout"
            except TimeoutError:
                assert action == "timeout"
            else:
                raise AssertionError("request was not interrupted")
            assert not slots.locked()
            assert_reaped(owned | {process.pid})
        finally:
            release.set()
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)


async def early_exit(kill_python: bool) -> None:
    async with processes.python_process("deno" if kill_python else "detached") as process:
        _, owned = await runtime_started(process.pid)
        if kill_python:
            os.kill(children(process.pid)[0], signal.SIGKILL)
        await asyncio.wait_for(process.wait(), 5)
        assert process.returncode == (137 if kill_python else 0)
        assert_reaped(owned | {process.pid})


async def owner_death(guard: str, child_code: str, executable: str) -> None:
    code = (
        "import os,subprocess,time; "
        f"p=subprocess.Popen([{guard!r},'-c',{child_code!r}],"
        "stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,"
        "env={**os.environ,'MUSIC_BOT_PARENT_PID':str(os.getpid())}); "
        "print(p.pid,flush=True); time.sleep(60)"
    )
    with subprocess.Popen(
        [sys.executable, "-c", code], stdout=subprocess.PIPE, text=True, start_new_session=True
    ) as owner:
        try:
            assert owner.stdout is not None
            guard_pid = int(owner.stdout.readline())
            _, owned = await runtime_started(guard_pid, executable)
            owner.kill()
            owner.wait(timeout=5)
            await wait_reaped(owned | {guard_pid, owner.pid})
        finally:
            if owner.poll() is None:
                owner.kill()
            owner.wait(timeout=5)


async def sync_timeout() -> None:
    original = subprocess.Popen
    created = asyncio.Event()
    loop = asyncio.get_running_loop()
    spawned: list[subprocess.Popen[bytes]] = []

    def create(*args: Any, **kwargs: Any) -> subprocess.Popen[bytes]:
        process = original(*args, **kwargs)
        spawned.append(process)
        loop.call_soon_threadsafe(created.set)
        return process

    with patch.object(subprocess, "Popen", create):
        task = asyncio.create_task(asyncio.to_thread(processes.run_python_sync, "deno", b"", 3))
        try:
            await asyncio.wait_for(created.wait(), 5)
            _, owned = await runtime_started(spawned[0].pid)
            try:
                await task
            except subprocess.TimeoutExpired:
                pass
            else:
                raise AssertionError("sync media request did not time out")
            assert_reaped(owned | {spawned[0].pid})
        finally:
            await asyncio.gather(task, return_exceptions=True)


async def run() -> None:
    faulthandler.dump_traceback_later(60, exit=True)
    guard = shutil.which("python-guard")
    assert guard is not None
    original = processes.python_child
    codes = {"deno": _DENO, "detached": _DETACHED}

    def command(module: str) -> list[str]:
        return [guard, "-c", codes[module]] if module in codes else original(module)

    processes.python_child = command
    try:
        codes["success"] = _DENO.replace(
            "await new Promise(r => setTimeout(r, 60000));", "console.log(42);"
        )
        assert await processes.run_python("success", b"", timeout=5) == b"42\n"
        rejected = subprocess.run(
            [guard, "-c", "raise SystemExit(0)"],
            env={**os.environ, "MUSIC_BOT_PARENT_PID": "2147483647"},
            check=False,
            timeout=5,
        )
        assert rejected.returncode == 70
        await sync_timeout()
        before = len(list(Path("/proc/self/fd").iterdir()))
        pids_before = int(Path("/sys/fs/cgroup/pids.current").read_text())
        for action in ("timeout", "cancel", "spawn_cancel", "cancel", "cancel"):
            await cancellation(action)
        await early_exit(False)
        await early_exit(True)
        await owner_death(guard, _DENO, "/usr/local/libexec/deno")
        await owner_death(guard, _FFMPEG, "/usr/bin/ffmpeg")
        native_mp3()
        after = len(list(Path("/proc/self/fd").iterdir()))
        assert before == after
        assert int(Path("/sys/fs/cgroup/pids.current").read_text()) <= pids_before
        print(
            json.dumps(
                {
                    "deno_backend": "yt-dlp",
                    "timeout_cancel_spawn_cancel": "passed",
                    "sync_timeout": "passed",
                    "natural_exit_python_death_owner_death": "passed",
                    "expected_parent_check": "passed",
                    "ffmpeg_owner_death_and_native_mp3": "passed",
                    "fd_before": before,
                    "fd_after": after,
                    "remaining_children": children(os.getpid()),
                }
            ),
            flush=True,
        )
    finally:
        processes.python_child = original
        faulthandler.cancel_dump_traceback_later()


if __name__ == "__main__":
    asyncio.run(run())
