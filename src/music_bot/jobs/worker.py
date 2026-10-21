import logging
import os
import re
import shutil
import uuid
from pathlib import Path
from tempfile import TemporaryDirectory, gettempdir
from time import monotonic

import httpx
import orjson
from celery.signals import (
    setup_logging,
    worker_process_init,
    worker_process_shutdown,
    worker_shutdown,
)
from celery.utils.log import get_multiprocessing_logger
from kombu.exceptions import OperationalError
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy.exc import SQLAlchemyError

from music_bot.config import WorkerSettings
from music_bot.jobs.publication import publisher_connection
from music_bot.jobs.queue import create_celery
from music_bot.models import Track
from music_bot.runtime.logging import configure_logging, shutdown_logging
from music_bot.runtime.processes import run_python_sync
from music_bot.storage.postgres import (
    claim_download,
    create_sync_sessions,
    due_downloads,
    fail_download,
    finish_download,
    mark_delivery_started,
    purge_terminal_downloads,
    retry_dispatch,
)
from music_bot.storage.sync_database import database_session

logger = logging.getLogger(__name__)
_TEMP_NAME = re.compile(r"^music-bot-([0-9]+)-")
_MEDIA_TIMEOUT_SECONDS = 450
settings = WorkerSettings()
configure_logging(settings.bot_token.get_secret_value() if settings.bot_token else "")


def _configure_child_logging(**_: object) -> None:
    _configure_worker_logging()
    _cleanup_orphaned_downloads()


def _configure_worker_logging(**_: object) -> None:
    process_logger = get_multiprocessing_logger()
    configure_logging(settings.bot_token.get_secret_value() if settings.bot_token else "")
    process_logger.setLevel(logging.ERROR)


def _shutdown_worker_logging(**_: object) -> None:
    shutdown_logging()


def _cleanup_orphaned_downloads() -> None:
    for directory in Path(gettempdir()).glob("music-bot-*-*"):
        match = _TEMP_NAME.match(directory.name)
        if match is None or not directory.is_dir() or directory.is_symlink():
            continue
        pid = int(match.group(1))
        if pid == os.getpid():
            continue
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            try:
                shutil.rmtree(directory)
            except OSError:
                logger.warning("orphaned download cleanup failed")
        except PermissionError:
            continue


worker_process_init.connect(_configure_child_logging, weak=False)
setup_logging.connect(_configure_worker_logging, weak=False)
worker_process_shutdown.connect(_shutdown_worker_logging, weak=False)
worker_shutdown.connect(_shutdown_worker_logging, weak=False)
celery_app = create_celery(settings.rabbitmq_url)
celery_app.conf.beat_schedule = {
    "dispatch-downloads": {
        "task": "music_bot.dispatch_downloads",
        "schedule": 1.0,
        "options": {"queue": "music-control"},
    },
    "purge-downloads": {
        "task": "music_bot.purge_downloads",
        "schedule": 10.0,
        "options": {"queue": "music-control"},
    },
}
sessions = create_sync_sessions(settings.database_sync_url)


def _required_token() -> str:
    if settings.bot_token is None:
        raise RuntimeError("bot token is required for delivery")
    return settings.bot_token.get_secret_value()


class _TelegramAudio(BaseModel):
    model_config = ConfigDict(strict=True)
    file_id: str = Field(min_length=1, max_length=256)


class _TelegramMessage(BaseModel):
    audio: _TelegramAudio


class _TelegramResponse(BaseModel):
    model_config = ConfigDict(strict=True)
    ok: bool
    result: _TelegramMessage


class RetryableDeliveryError(Exception):
    def __init__(self, delay_seconds: int) -> None:
        self.delay_seconds = delay_seconds
        super().__init__("telegram delivery is temporarily unavailable")


class DeliveryUnknownError(Exception):
    pass


def _telegram_url(method: str) -> str:
    return f"{settings.telegram_api_base_url}/bot{_required_token()}/{method}"


def _send_audio(chat_id: int, track: Track, path: Path) -> str:
    with (
        httpx.Client(timeout=settings.telegram_timeout_seconds, trust_env=False) as client,
        path.open("rb") as audio,
        client.stream(
            "POST",
            _telegram_url("sendAudio"),
            data={"chat_id": str(chat_id), "title": track.title, "performer": track.artist},
            files={"audio": ("track.mp3", audio, "audio/mpeg")},
        ) as response,
    ):
        transient = response.status_code == 429 or response.status_code >= 500
        if not transient:
            response.raise_for_status()
        body = bytearray()
        for chunk in response.iter_bytes(chunk_size=4096):
            body.extend(chunk)
            if len(body) > 64 * 1024:
                if transient:
                    raise RetryableDeliveryError(15)
                raise DeliveryUnknownError("telegram response is too large")
    if transient:
        delay = 15
        if response.status_code == 429:
            try:
                retry_after = orjson.loads(body).get("parameters", {}).get("retry_after")
                if isinstance(retry_after, int) and not isinstance(retry_after, bool):
                    delay = min(max(retry_after, 1), 300)
            except ValueError, AttributeError:
                pass
        raise RetryableDeliveryError(delay)
    try:
        parsed = _TelegramResponse.model_validate_json(body)
    except (ValidationError, ValueError) as error:
        raise DeliveryUnknownError("invalid telegram response") from error
    if not parsed.ok:
        raise DeliveryUnknownError("telegram response did not confirm audio")
    return parsed.result.audio.file_id


def _notify_failure(chat_id: int) -> None:
    try:
        with (
            httpx.Client(timeout=10, trust_env=False) as client,
            client.stream(
                "POST",
                _telegram_url("sendMessage"),
                data={
                    "chat_id": str(chat_id),
                    "text": "Could not complete your download. Please try again later.",
                },
            ) as response,
        ):
            response.raise_for_status()
    except httpx.HTTPError:
        logger.warning("download failure notification failed")


def _prepare_mp3(track: Track, directory: Path) -> Path:
    run_python_sync(
        "music_bot.media.job",
        orjson.dumps(track.model_dump(mode="json")),
        timeout=_MEDIA_TIMEOUT_SECONDS,
        arguments=(str(directory),),
    )
    output = directory / "track.mp3"
    if not output.is_file() or not 0 < output.stat().st_size <= 50 * 1024 * 1024:
        raise RuntimeError("media output is missing")
    return output


def run_download(job_id: str) -> None:
    started = monotonic()
    _cleanup_orphaned_downloads()
    parsed_id = uuid.UUID(job_id)
    with database_session(sessions) as session:
        job = claim_download(session, parsed_id)
    if job is None:
        return
    if job.status == "failed":
        if job.error_code != "delivery_unknown":
            _notify_failure(job.chat_id)
        return
    logger.info(
        "download claimed",
        extra={
            "job_id": job_id,
            "queue_wait_seconds": max(0, (job.updated_at - job.created_at).total_seconds()),
        },
    )
    try:
        track = Track.model_validate_json(orjson.dumps(job.track_data))
        with TemporaryDirectory(prefix=f"music-bot-{os.getpid()}-") as directory:
            path = _prepare_mp3(track, Path(directory))
            with database_session(sessions) as session:
                mark_delivery_started(session, parsed_id, job.attempts)
            file_id = _send_audio(job.chat_id, track, path)
    except RetryableDeliveryError as error:
        with database_session(sessions) as session:
            retrying = fail_download(
                session,
                parsed_id,
                job.attempts,
                "telegram_transient",
                retry_delay_seconds=error.delay_seconds,
            )
        if not retrying:
            _notify_failure(job.chat_id)
        return
    except httpx.ConnectError, httpx.ConnectTimeout:
        with database_session(sessions) as session:
            retrying = fail_download(
                session, parsed_id, job.attempts, "telegram_connection", retry_delay_seconds=15
            )
        if not retrying:
            _notify_failure(job.chat_id)
        return
    except (
        httpx.ReadTimeout,
        httpx.WriteTimeout,
        httpx.ReadError,
        httpx.WriteError,
        httpx.CloseError,
        httpx.RemoteProtocolError,
        httpx.DecodingError,
        DeliveryUnknownError,
    ):
        logger.warning("telegram delivery result unknown", extra={"job_id": job_id})
        with database_session(sessions) as session:
            fail_download(session, parsed_id, job.attempts, "delivery_unknown")
        return
    except Exception as error:
        logger.error(
            "download job failed",
            extra={"job_id": job_id, "error_type": type(error).__name__},
        )
        with database_session(sessions) as session:
            fail_download(session, parsed_id, job.attempts, type(error).__name__[:64])
        _notify_failure(job.chat_id)
        return
    for _ in range(2):
        try:
            with database_session(sessions) as session:
                finish_download(session, parsed_id, job.attempts, file_id)
            logger.info(
                "download sent", extra={"job_id": job_id, "duration_seconds": monotonic() - started}
            )
            return
        except SQLAlchemyError:
            logger.warning("delivery status persistence failed", extra={"job_id": job_id})
    logger.error("confirmed delivery requires reconciliation", extra={"job_id": job_id})


def dispatch_downloads() -> None:
    with database_session(sessions) as session:
        ids = due_downloads(session)
    for job_id in ids:
        try:
            with publisher_connection(celery_app) as connection:
                celery_app.send_task(
                    "music_bot.download",
                    args=[str(job_id)],
                    connection=connection,
                    expires=125,
                    retry=False,
                    timeout=3,
                    confirm_timeout=3,
                )
        except (OperationalError, OSError) as error:
            logger.error(
                "download dispatch failed",
                extra={"job_id": str(job_id), "error_type": type(error).__name__},
            )
            try:
                with database_session(sessions) as session:
                    retry_dispatch(session, job_id)
            except Exception as retry_error:
                logger.error(
                    "download dispatch recovery failed",
                    extra={
                        "job_id": str(job_id),
                        "error_type": type(retry_error).__name__,
                    },
                )


def purge_downloads() -> None:
    with database_session(sessions) as session:
        removed = purge_terminal_downloads(session)
    if removed:
        logger.info("expired download jobs removed", extra={"count": removed})


celery_app.task(name="music_bot.download")(run_download)
celery_app.task(name="music_bot.dispatch_downloads")(dispatch_downloads)
celery_app.task(name="music_bot.purge_downloads")(purge_downloads)
