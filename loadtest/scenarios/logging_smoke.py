import json
import os
import time
from pathlib import Path


def run() -> None:
    service = os.environ["LOG_SERVICE"]
    if service not in {"bot", "worker", "dispatcher", "beat"}:
        raise ValueError("unsupported log service")
    path = Path("/var/log/music-bot") / f"{service}.log"
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        try:
            data = path.read_text(encoding="utf-8")
            records = [json.loads(line) for line in data.splitlines()]
        except OSError, ValueError:
            time.sleep(0.1)
            continue
        if not records or (
            service in {"worker", "dispatcher"}
            and not any(record["logger"] == "celery.app.trace" for record in records)
        ):
            time.sleep(0.1)
            continue
        token = os.getenv("BOT_TOKEN", "")
        if token and token in data:
            raise RuntimeError("log contains bot token")
        if not all(isinstance(record["message"], str) for record in records):
            raise RuntimeError("invalid log payload")
        print(json.dumps({"service": service, "records": len(records), "status": "passed"}))
        return
    raise TimeoutError("service log did not become ready")


if __name__ == "__main__":
    run()
