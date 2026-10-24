import json
import os
import socket
import stat
import struct
import sys
import time
from pathlib import Path
from uuid import UUID

POLICY_VERSION = 1
ROLES = frozenset({"bot", "worker"})
_SO_NETNS_COOKIE = 71


def namespace_identity() -> tuple[str, int]:
    boot = str(UUID(Path("/proc/sys/kernel/random/boot_id").read_text().strip()))
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as connection:
        cookie = struct.unpack("=Q", connection.getsockopt(socket.SOL_SOCKET, _SO_NETNS_COOKIE, 8))[
            0
        ]
    if not isinstance(cookie, int) or cookie <= 0:
        raise ValueError("invalid network namespace cookie")
    return boot, cookie


def policy_ready(path: Path, role: str, identity: tuple[str, int]) -> bool:
    try:
        descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | os.O_NONBLOCK)
        with os.fdopen(descriptor, "rb") as source:
            info = os.fstat(source.fileno())
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_uid != 0
                or info.st_mode & 0o022
                or info.st_size > 2048
            ):
                return False
            record = json.loads(source.read(2049))
        return (
            isinstance(record, dict)
            and set(record) == {"version", "role", "boot", "cookie"}
            and type(record["version"]) is int
            and record["version"] == POLICY_VERSION
            and record["role"] == role
            and record["boot"] == identity[0]
            and type(record["cookie"]) is int
            and record["cookie"] == identity[1]
        )
    except OSError, ValueError, TypeError:
        return False


def wait_for_policy(path: Path, role: str, timeout: float = 120) -> None:
    if role not in ROLES:
        raise ValueError("invalid egress role")
    identity = namespace_identity()
    deadline = time.monotonic() + timeout
    while not policy_ready(path, role, identity):
        if time.monotonic() >= deadline:
            raise TimeoutError("namespace egress policy is not ready")
        time.sleep(0.1)


def run() -> None:
    command = sys.argv[1:]
    if not command:
        raise SystemExit("missing application command")
    ready = os.environ.get("EGRESS_READY_FILE")
    if ready:
        print("waiting for namespace egress policy", file=sys.stderr, flush=True)
        wait_for_policy(Path(ready), os.environ.get("EGRESS_ROLE", ""))
    os.execvp(command[0], command)


if __name__ == "__main__":
    run()
