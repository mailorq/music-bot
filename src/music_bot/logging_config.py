import logging
from datetime import UTC, datetime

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


def configure_logging(secret: str) -> None:
    handler = logging.StreamHandler()
    handler.setFormatter(JsonFormatter(secret))
    logging.basicConfig(level=logging.INFO, handlers=[handler], force=True)
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("aiogram.event").setLevel(logging.WARNING)
