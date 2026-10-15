import argparse
import os

from kombu import Connection, Producer, Queue

from music_bot.jobs.publication import publication_deadline


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=("publish", "verify"))
    action = parser.parse_args().action
    with (
        publication_deadline(),
        Connection(
            os.environ["RABBITMQ_URL"],
            connect_timeout=3,
            transport_options={"confirm_publish": True},
        ) as connection,
        connection.channel() as channel,
    ):
        queue = Queue("music-persistence-probe", durable=True, auto_delete=False)(channel)
        payload = b"music-bot-persistence-probe"
        if action == "publish":
            queue.declare()
            Producer(channel).publish(
                payload,
                exchange="",
                routing_key=queue.name,
                content_type="application/octet-stream",
                content_encoding="binary",
                delivery_mode=2,
                retry=False,
            )
        else:
            message = queue.get(no_ack=False)
            assert message is not None, "persistent probe disappeared after broker recreation"
            assert message.body == payload, "unexpected persistent probe payload"
            message.ack()
            queue.delete(if_unused=True, if_empty=True)
        print(f"broker persistence {action} passed", flush=True)


if __name__ == "__main__":
    main()
