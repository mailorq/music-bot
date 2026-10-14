import importlib

import pytest

from music_bot.jobs.queue import create_celery


def test_dispatch_and_media_use_separate_bounded_queues(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BOT_TOKEN", "123456:testtoken")
    worker = importlib.import_module("music_bot.jobs.worker")
    app = create_celery("memory://")
    queues = {queue.name: queue for queue in app.conf.task_queues}
    assert all(queue.durable and not queue.exclusive for queue in queues.values())
    assert queues["music-downloads"].queue_arguments == {
        "x-max-length": 128,
        "x-overflow": "reject-publish",
    }
    assert queues["music-control"].queue_arguments == {
        "x-max-length": 4,
        "x-overflow": "drop-head",
    }
    assert (
        worker.celery_app.conf.beat_schedule["dispatch-downloads"]["options"]["queue"]
        == "music-control"
    )
    assert worker.celery_app.conf.beat_schedule["purge-downloads"]["options"]["queue"] == (
        "music-control"
    )


def test_management_queues_are_connection_owned() -> None:
    app = create_celery("memory://")
    mailbox = app.control.mailbox
    queues = [
        mailbox.get_queue("worker-node"),
        mailbox.get_reply_queue(),
        app.events.Receiver(None, app=app).queue,
    ]
    assert all(queue.exclusive and not queue.durable and queue.auto_delete for queue in queues)
