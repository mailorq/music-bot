import itertools
import os
import time

from locust import HttpUser, between, tag, task

_sequence = itertools.count(1)
_secret = "loadtest_secret_0123456789abcdef"


def _message_update(user_id: int, text: str) -> dict[str, object]:
    update_id = next(_sequence)
    return {
        "update_id": update_id,
        "message": {
            "message_id": update_id,
            "date": int(time.time()),
            "chat": {"id": user_id, "type": "private"},
            "from": {"id": user_id, "is_bot": False, "first_name": "load"},
            "text": text,
        },
    }


def _callback_update(user_id: int, data: str) -> dict[str, object]:
    update_id = next(_sequence)
    return {
        "update_id": update_id,
        "callback_query": {
            "id": str(update_id),
            "from": {"id": user_id, "is_bot": False, "first_name": "load"},
            "chat_instance": "loadtest",
            "message": {
                "message_id": update_id,
                "date": int(time.time()),
                "chat": {"id": user_id, "type": "private"},
            },
            "data": data,
        },
    }


class BotUser(HttpUser):
    wait_time = between(0.1, 0.5)

    def _webhook(self, payload: dict[str, object], name: str, secret: str = _secret) -> None:
        with self.client.post(
            "/webhook",
            json=payload,
            headers={"X-Telegram-Bot-Api-Secret-Token": secret},
            name=name,
            catch_response=True,
            timeout=10,
        ) as response:
            if response.status_code != (200 if secret == _secret else 401):
                response.failure(f"unexpected status {response.status_code}")

    @task(8)
    @tag("read")
    def cached_search(self) -> None:
        user_id = 10_000_000 + next(_sequence)
        query = (
            f"Oasis Wonderwall {user_id}"
            if os.getenv("LOAD_PROFILE") == "cold"
            else "Oasis Wonderwall"
        )
        self._webhook(_message_update(user_id, query), "search/cold-or-hot")

    @task(1)
    @tag("security")
    def reject_wrong_secret(self) -> None:
        user_id = 20_000_000 + next(_sequence)
        self._webhook(
            _message_update(user_id, "Oasis Wonderwall"),
            "webhook/wrong-secret",
            secret="invalid_secret_0123456789abcdef",
        )

    @task(1)
    @tag("write")
    def replay_download(self) -> None:
        user_id = 30_000_000 + next(_sequence)
        self._webhook(_message_update(user_id, "Oasis Wonderwall"), "search/before-download")
        data = None
        for _ in range(10):
            response = self.client.get(
                f"http://telegram-stub:8081/latest/{user_id}", name="stub/latest", timeout=2
            )
            if response.status_code == 200:
                data = response.json()["data"]
                break
            time.sleep(0.1)
        if data is None:
            raise RuntimeError("callback was not captured")
        payload = _callback_update(user_id, data)
        self._webhook(payload, "download/first")
        self._webhook(payload, "download/replay")
