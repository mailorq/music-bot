from celery import Celery
from kombu import Exchange, Queue

from music_bot.config import DOWNLOAD_TASK_TIME_LIMIT_SECONDS


def create_celery(broker_url: str) -> Celery:
    app = Celery("music_bot", broker=broker_url)
    app.conf.update(
        task_acks_late=True,
        task_reject_on_worker_lost=True,
        worker_prefetch_multiplier=1,
        task_ignore_result=True,
        accept_content=["json"],
        task_serializer="json",
        task_default_delivery_mode="persistent",
        task_publish_retry=False,
        task_time_limit=DOWNLOAD_TASK_TIME_LIMIT_SECONDS,
        broker_connection_retry_on_startup=True,
        broker_connection_timeout=3,
        broker_connection_max_retries=0,
        broker_transport_options={
            "confirm_publish": True,
            "read_timeout": 3,
            "write_timeout": 3,
            "max_retries": 0,
        },
        beat_scheduler="music_bot.jobs.publication:BoundedScheduler",
        task_default_queue="music-downloads",
        task_queues=(
            Queue(
                "music-downloads",
                Exchange("music-downloads"),
                routing_key="music-downloads",
                queue_arguments={"x-max-length": 128, "x-overflow": "reject-publish"},
            ),
            Queue(
                "music-control",
                Exchange("music-control"),
                routing_key="music-control",
                queue_arguments={"x-max-length": 4, "x-overflow": "drop-head"},
            ),
        ),
        worker_hijack_root_logger=False,
        control_queue_exclusive=True,
        event_queue_exclusive=True,
    )
    return app
