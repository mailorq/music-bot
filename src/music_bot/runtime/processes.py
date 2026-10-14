import asyncio
import shutil
import subprocess
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, nullcontext, suppress

METADATA_PROCESS_PARALLELISM = 1


def python_child(module: str) -> list[str]:
    return [shutil.which("python-guard") or sys.executable, "-m", module]


@asynccontextmanager
async def python_process(module: str) -> AsyncIterator[asyncio.subprocess.Process]:
    process = await asyncio.create_subprocess_exec(
        *python_child(module),
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        yield process
    finally:
        if process.stdin is not None:
            process.stdin.close()
        if process.returncode is None:
            with suppress(ProcessLookupError):
                process.kill()
        # keep the slot reserved until pipes drain and the child exits
        cleanup = asyncio.create_task(process.communicate())
        interrupted = False
        while not cleanup.done():
            try:
                await asyncio.shield(cleanup)
            except asyncio.CancelledError:
                interrupted = True
        cleanup.result()
        if interrupted:
            raise asyncio.CancelledError


async def run_python(
    module: str,
    payload: bytes,
    timeout: float,
    output_limit: int = 64 * 1024,
    slots: asyncio.Semaphore | None = None,
) -> bytes:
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
