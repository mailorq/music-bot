import argparse
import os
import re
import subprocess
import time


def run() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--project", required=True)
    args = parser.parse_args()
    if re.fullmatch(r"music-bot-[a-z0-9-]+", args.project) is None:
        raise ValueError("invalid isolated test project")
    base = ["docker", "compose", "-p", args.project, "-f", "compose.egress-test.yaml"]
    existing = subprocess.check_output(
        [
            "docker",
            "ps",
            "-aq",
            "--filter",
            "label=com.docker.compose.project=" + args.project,
        ],
        text=True,
        timeout=15,
    )
    if existing.strip():
        raise RuntimeError("test project already has containers")
    environment = {**os.environ}

    def compose(*command: str, timeout: int = 60) -> None:
        subprocess.run([*base, *command], check=True, timeout=timeout, env=environment)

    def probe(action: str) -> None:
        compose("exec", "-T", "client", "python", "/loadtest/scenarios/egress_probe.py", action)

    try:
        for role in ("bot", "bot", "worker"):
            environment["EGRESS_TEST_ROLE"] = role
            compose("up", "-d", "--force-recreate", "fixture", "client")
            compose(
                "exec", "-d", "client", "python", "/loadtest/scenarios/egress_probe.py", "loopback"
            )
            deadline = time.monotonic() + 15
            while True:
                result = subprocess.run(
                    [
                        *base,
                        "exec",
                        "-T",
                        "client",
                        "python",
                        "-c",
                        "import socket; socket.create_connection(('127.0.0.1',8081),1).close()",
                    ],
                    env=environment,
                    capture_output=True,
                    timeout=5,
                )
                if result.returncode == 0:
                    break
                if time.monotonic() >= deadline:
                    raise TimeoutError("loopback fixture startup")
                time.sleep(0.1)
            probe("baseline")
            compose("run", "--rm", "policy")
            probe("check")
            compose("run", "--rm", "policy")
            probe("check")
            compose(
                "exec",
                "-T",
                "fixture",
                "python",
                "-c",
                "import urllib.request; assert urllib.request.urlopen('http://client:8080',timeout=2).read()==b'ok'",
            )
            print(
                f"egress {role}: startup, replacement, return traffic and receiver checks passed",
                flush=True,
            )
    finally:
        compose("down", "--volumes", "--remove-orphans")


if __name__ == "__main__":
    run()
