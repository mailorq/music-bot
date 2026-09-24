from celery import Celery

from music_bot.config import DOWNLOAD_TASK_TIME_LIMIT_SECONDS


def create_celery(broker_url: str) -> Celery:
    app = Celery("music_bot", broker=broker_url)
    app.conf.update(
        task_acks_late=True,
        task_reject_on_worker_lost=True,
        worker_prefetch_multiplier=1,
        task_ignore_result=True,
        task_time_limit=DOWNLOAD_TASK_TIME_LIMIT_SECONDS,
        broker_connection_retry_on_startup=True,
        broker_connection_timeout=3,
        broker_connection_max_retries=1,
        worker_hijack_root_logger=False,
    )
    return app
