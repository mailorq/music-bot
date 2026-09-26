import logging
import os
import re
from datetime import UTC, datetime
from logging.handlers import RotatingFileHandler
from pathlib import Path

import orjson


class JsonFormatter(logging.Formatter):
    def __init__(self, secret: str) -> None:
        super().__init__()
        self._secret = secret

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, str] = {
            "time": datetime.fromtimestamp(record.created, UTC).isoformat(),
            "level": record.levelname.lower(),
            "logger": record.name,
            "message": record.getMessage(),
        }
        for field in ("provider", "error_type", "job_id"):
            value = getattr(record, field, None)
            if value is not None:
                payload[field] = str(value)
        if self._secret:
            payload = {
                key: value.replace(self._secret, "[redacted]") for key, value in payload.items()
            }
        return orjson.dumps(payload).decode()


def configure_logging(secret: str, log_directory: Path | None = None) -> None:
    handler = logging.StreamHandler()
    handler.setFormatter(JsonFormatter(secret))
    handlers: list[logging.Handler] = [handler]
    service = os.getenv("LOG_SERVICE", "")
    if service:
        if re.fullmatch(r"[a-z0-9_-]+", service) is None:
            raise ValueError("invalid log service")
        hostname = os.getenv("HOSTNAME", "local")
        if re.fullmatch(r"[a-zA-Z0-9_-]+", hostname) is None:
            raise ValueError("invalid log hostname")
        path = (log_directory or Path("/var/log/music-bot")) / f"{service}-{hostname}.log"
        file_handler = RotatingFileHandler(path, maxBytes=10 * 1024 * 1024, backupCount=3)
        file_handler.setFormatter(JsonFormatter(secret))
        handlers.append(file_handler)
    logging.basicConfig(level=logging.INFO, handlers=handlers, force=True)
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("aiogram.event").setLevel(logging.WARNING)
