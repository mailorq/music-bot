import logging
import os
import re
import shutil
import subprocess
import uuid
from pathlib import Path
from tempfile import TemporaryDirectory, gettempdir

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
from pydantic import BaseModel, ValidationError

from music_bot.config import WorkerSettings
from music_bot.db import (
    claim_download,
    create_sync_sessions,
    due_downloads,
    fail_download,
    finish_download,
    purge_terminal_downloads,
    retry_dispatch,
)
from music_bot.logging_config import configure_logging, shutdown_logging
from music_bot.models import Track
from music_bot.processes import python_child
from music_bot.queue import create_celery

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
    file_id: str


class _TelegramMessage(BaseModel):
    audio: _TelegramAudio


class _TelegramResponse(BaseModel):
    ok: bool
    result: _TelegramMessage


class RetryableDeliveryError(Exception):
    def __init__(self, delay_seconds: int) -> None:
        self.delay_seconds = delay_seconds
        super().__init__("telegram delivery is temporarily unavailable")


def _send_audio(chat_id: int, track: Track, path: Path) -> str:
    url = f"https://api.telegram.org/bot{_required_token()}/sendAudio"
    with httpx.Client(timeout=120) as client, path.open("rb") as audio:
        response = client.post(
            url,
            data={"chat_id": str(chat_id), "title": track.title, "performer": track.artist},
            files={"audio": ("track.mp3", audio, "audio/mpeg")},
        )
    if response.status_code == 429 or response.status_code >= 500:
        delay = 15
        if response.status_code == 429:
            try:
                retry_after = response.json().get("parameters", {}).get("retry_after")
                if isinstance(retry_after, int) and not isinstance(retry_after, bool):
                    delay = min(max(retry_after, 1), 300)
            except ValueError, AttributeError:
                pass
        raise RetryableDeliveryError(delay)
    response.raise_for_status()
    try:
        parsed = _TelegramResponse.model_validate(response.json())
    except (ValidationError, ValueError) as error:
        raise RuntimeError("invalid telegram response") from error
    if not parsed.ok:
        raise RuntimeError("telegram rejected audio")
    return parsed.result.audio.file_id


def _notify_failure(chat_id: int) -> None:
    url = f"https://api.telegram.org/bot{_required_token()}/sendMessage"
    try:
        with httpx.Client(timeout=10) as client:
            client.post(url, data={"chat_id": str(chat_id), "text": "не удалось подготовить mp3"})
    except httpx.HTTPError:
        logger.warning("download failure notification failed")


def _prepare_mp3(track: Track, directory: Path) -> Path:
    subprocess.run(
        [*python_child("music_bot.media_job"), str(directory)],
        input=orjson.dumps(track.model_dump(mode="json")),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=True,
        timeout=_MEDIA_TIMEOUT_SECONDS,
    )
    output = directory / "track.mp3"
    if not output.is_file() or not 0 < output.stat().st_size <= 50 * 1024 * 1024:
        raise RuntimeError("media output is missing")
    return output


def run_download(job_id: str) -> None:
    _cleanup_orphaned_downloads()
    parsed_id = uuid.UUID(job_id)
    with sessions() as session:
        job = claim_download(session, parsed_id)
    if job is None:
        return
    if job.status == "failed":
        _notify_failure(job.chat_id)
        return
    try:
        track = Track.model_validate_json(orjson.dumps(job.track_data))
        with TemporaryDirectory(prefix=f"music-bot-{os.getpid()}-") as directory:
            path = _prepare_mp3(track, Path(directory))
            file_id = _send_audio(job.chat_id, track, path)
    except RetryableDeliveryError as error:
        with sessions() as session:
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
        with sessions() as session:
            retrying = fail_download(
                session, parsed_id, job.attempts, "telegram_connection", retry_delay_seconds=15
            )
        if not retrying:
            _notify_failure(job.chat_id)
        return
    except httpx.ReadTimeout, httpx.WriteTimeout, httpx.RemoteProtocolError:
        logger.warning("telegram delivery result unknown", extra={"job_id": job_id})
        with sessions() as session:
            fail_download(session, parsed_id, job.attempts, "delivery_unknown")
        return
    except Exception as error:
        logger.error(
            "download job failed",
            extra={"job_id": job_id, "error_type": type(error).__name__},
        )
        with sessions() as session:
            fail_download(session, parsed_id, job.attempts, type(error).__name__[:64])
        _notify_failure(job.chat_id)
        return
    with sessions() as session:
        finish_download(session, parsed_id, job.attempts, file_id)


def dispatch_downloads() -> None:
    with sessions() as session:
        ids = due_downloads(session)
    for job_id in ids:
        try:
            celery_app.send_task("music_bot.download", args=[str(job_id)], expires=125)
        except (OperationalError, OSError) as error:
            logger.error(
                "download dispatch failed",
                extra={"job_id": str(job_id), "error_type": type(error).__name__},
            )
            try:
                with sessions() as session:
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
    with sessions() as session:
        removed = purge_terminal_downloads(session)
    if removed:
        logger.info("expired download jobs removed", extra={"count": removed})


celery_app.task(name="music_bot.download")(run_download)
celery_app.task(name="music_bot.dispatch_downloads")(dispatch_downloads)
celery_app.task(name="music_bot.purge_downloads")(purge_downloads)
