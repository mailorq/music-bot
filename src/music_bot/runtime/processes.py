import asyncio
import os
import shutil
import subprocess
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, nullcontext, suppress

METADATA_PROCESS_PARALLELISM = 1
_CHILD_ENV_KEYS = frozenset(
    {
        "PATH",
        "HOME",
        "USERPROFILE",
        "SYSTEMROOT",
        "WINDIR",
        "TMP",
        "TEMP",
        "TMPDIR",
        "LANG",
        "LC_ALL",
        "LC_CTYPE",
        "TZ",
        "PYTHONPATH",
        "PYTHONDONTWRITEBYTECODE",
        "DENO_DIR",
        "SSL_CERT_FILE",
        "SSL_CERT_DIR",
        "REQUESTS_CA_BUNDLE",
        "CURL_CA_BUNDLE",
    }
)


class ProcessBusy(Exception):
    pass


def python_child(module: str) -> list[str]:
    return [shutil.which("python-guard") or sys.executable, "-m", module]


def _child_environment() -> dict[str, str]:
    environment = {
        key: value for key in _CHILD_ENV_KEYS if (value := os.environ.get(key)) is not None
    }
    return {**environment, "MUSIC_BOT_PARENT_PID": str(os.getpid())}


async def _settle[T](task: asyncio.Task[T]) -> bool:
    interrupted = False
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            interrupted = True
    return interrupted


@asynccontextmanager
async def python_process(module: str) -> AsyncIterator[asyncio.subprocess.Process]:
    command = python_child(module)
    guarded = os.path.basename(command[0]) == "python-guard"
    spawn = asyncio.create_task(
        asyncio.create_subprocess_exec(
            *command,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            env=_child_environment(),
            start_new_session=os.name == "posix",
        )
    )
    interrupted = await _settle(spawn)
    process = spawn.result()
    try:
        if interrupted:
            raise asyncio.CancelledError
        yield process
    finally:
        if process.stdin is not None:
            process.stdin.close()
        if process.returncode is None:
            with suppress(ProcessLookupError):
                if guarded:
                    process.terminate()
                else:
                    process.kill()
        # the native supervisor exits after all owned descendants have been reaped
        cleanup = asyncio.create_task(process.communicate())
        interrupted = await _settle(cleanup)
        cleanup.result()
        if interrupted:
            raise asyncio.CancelledError


def run_python_sync(
    module: str, payload: bytes, timeout: float, arguments: tuple[str, ...] = ()
) -> None:
    command = [*python_child(module), *arguments]
    guarded = os.path.basename(command[0]) == "python-guard"
    with subprocess.Popen(
        command,
        stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        env=_child_environment(),
        start_new_session=os.name == "posix",
    ) as process:
        try:
            process.communicate(payload, timeout=timeout)
            if process.returncode:
                raise subprocess.CalledProcessError(process.returncode, command)
        finally:
            if process.poll() is None:
                if guarded:
                    process.terminate()
                else:
                    process.kill()
            process.communicate()


async def run_python(
    module: str,
    payload: bytes,
    timeout: float,
    output_limit: int = 64 * 1024,
    slots: asyncio.Semaphore | None = None,
) -> bytes:
    # shared extractor capacity has no local queue behind the provider gate
    if slots is not None and slots.locked():
        raise ProcessBusy("metadata process capacity is busy")
    async with asyncio.timeout(timeout), slots if slots is not None else nullcontext():
        async with python_process(module) as process:
            if process.stdin is None or process.stdout is None:
                raise RuntimeError("child pipes are unavailable")
            process.stdin.write(payload)
            await process.stdin.drain()
            process.stdin.close()
            output = bytearray()
            while chunk := await process.stdout.read(4096):
                output.extend(chunk)
                if len(output) > output_limit:
                    raise ValueError("child output is too large")
            await process.wait()
            if process.returncode:
                raise subprocess.CalledProcessError(process.returncode, module)
            return bytes(output)
