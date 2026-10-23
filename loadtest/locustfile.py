import os
import time

from locust import HttpUser, between, tag, task

from loadtest.ids import next_id

_secret = "loadtest_secret_0123456789abcdef"


def _message_update(user_id: int, text: str) -> dict[str, object]:
    update_id = next_id()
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
    update_id = next_id()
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

    def _webhook(self, payload: dict[str, object], name: str, secret: str = _secret) -> bool:
        with self.client.post(
            "/webhook",
            json=payload,
            headers={"X-Telegram-Bot-Api-Secret-Token": secret},
            name=name,
            catch_response=True,
            timeout=10,
        ) as response:
            if response.status_code == (200 if secret == _secret else 401):
                response.success()
                return True
            else:
                response.failure(f"unexpected status {response.status_code}")
                return False

    def _callback_data(self, user_id: int, action: str, source: str | None = None) -> str | None:
        for attempt in range(10):
            with self.client.get(
                f"http://telegram-stub:8081/latest/{user_id}/{action}",
                name="stub/latest",
                catch_response=True,
                timeout=2,
            ) as response:
                if response.status_code == 200:
                    if source is not None and f"[{source}]" not in str(response.json()["text"]):
                        response.failure(f"missing {source} result")
                        raise RuntimeError(f"missing {source} result")
                    response.success()
                    return str(response.json()["data"])
                if response.status_code == 404:
                    response.success()
                else:
                    response.failure(f"unexpected status {response.status_code}")
            with self.client.get(
                f"http://telegram-stub:8081/reply/{user_id}",
                name="stub/search-reply",
                catch_response=True,
                timeout=2,
            ) as response:
                if (
                    response.status_code == 200
                    and response.json()["text"] == "Search is busy. Please try again shortly."
                ):
                    response.request_meta["name"] = "stub/search-provider-busy"
                    response.success()
                    return None
                if response.status_code == 200 and response.json()["text"] == (
                    "No tracks found. Try a different title."
                ):
                    response.request_meta["name"] = "stub/search-empty"
                    response.failure("deterministic catalog returned no result")
                    raise RuntimeError("deterministic catalog returned no result")
                if response.status_code not in (200, 404):
                    response.failure(f"unexpected status {response.status_code}")
                elif attempt == 9:
                    response.failure(f"{action} callback was not captured")
                else:
                    response.success()
            time.sleep(0.1)
        raise RuntimeError(f"{action} callback was not captured")

    @task(8)
    @tag("read")
    def cached_search(self) -> None:
        user_id = next_id()
        query = (
            f"Oasis Wonderwall {user_id}"
            if os.getenv("LOAD_PROFILE") == "cold"
            else "Oasis Wonderwall"
        )
        if self._webhook(_message_update(user_id, query), "search/cold-or-hot"):
            self._callback_data(user_id, "download")

    @task(1)
    @tag("catalog")
    def catalog_routes(self) -> None:
        for query, source, label in (
            ("itunes sample", "itunes", "Apple Music"),
            ("bandcamp sample", "bandcamp", "Bandcamp"),
            ("youtube fallback", "youtube", "YouTube"),
        ):
            user_id = next_id()
            if self._webhook(_message_update(user_id, query), f"search/{source}"):
                self._callback_data(user_id, "download", label)

    @task(1)
    @tag("security")
    def reject_wrong_secret(self) -> None:
        user_id = next_id()
        self._webhook(
            _message_update(user_id, "Oasis Wonderwall"),
            "webhook/wrong-secret",
            secret="invalid_secret_0123456789abcdef",
        )

    @task(1)
    @tag("write")
    def replay_download(self) -> None:
        user_id = next_id()
        if not self._webhook(
            _message_update(user_id, "Oasis Wonderwall"), "search/before-download"
        ):
            return
        download = self._callback_data(user_id, "download")
        if download is None:
            return
        payload = _callback_update(user_id, download)
        if self._webhook(payload, "download/first"):
            self._webhook(payload, "download/replay")

    @task(4)
    @tag("direct", "write")
    def direct_track(self) -> None:
        user_id = next_id()
        identifier = f"{user_id:011d}"[-11:]
        urls = (
            f"https://music.youtube.com/watch?v={identifier}&list=PL123",
            f"https://m.youtube.com/watch?v={identifier}&list=RD123",
            "https://open.spotify.com/track/11dFghVXANMlKmJXsNCbNl",
            "https://spotify.link/AbC123?si=tracker",
            "https://music.apple.com/us/song/example/987654",
            "https://soundcloud.com/artist/example-track",
            "https://on.soundcloud.com/AbC123?utm=share",
            "https://artist.bandcamp.com/track/example-track",
        )
        payload = _message_update(user_id, urls[user_id % len(urls)])
        if not self._webhook(payload, "direct/valid"):
            return
        if user_id % len(urls) == 0:
            self._webhook(payload, "direct/replay")
        for attempt in range(10):
            with self.client.get(
                f"http://telegram-stub:8081/reply/{user_id}",
                name="stub/direct-reply",
                catch_response=True,
                timeout=2,
            ) as response:
                if response.status_code == 200:
                    body = str(response.json()["text"])
                    if body == "Download queued. You'll receive the audio when it's ready.":
                        response.request_meta["name"] = "stub/direct-admitted"
                        response.success()
                    elif body in (
                        "This download has already been requested.",
                        "Your download is being processed.",
                    ):
                        response.request_meta["name"] = "stub/direct-duplicate"
                        response.success()
                    elif body == "The download queue is busy. Please try again later.":
                        response.request_meta["name"] = "stub/direct-backpressure"
                        response.success()
                    elif body == "This source is busy. Please try again later.":
                        response.request_meta["name"] = "stub/direct-provider-busy"
                        response.success()
                    else:
                        response.failure(f"unexpected direct reply: {body}")
                    return
                if response.status_code == 404 and attempt < 9:
                    response.success()
                else:
                    response.failure("direct reply was not captured")
            time.sleep(0.1)

    @task(1)
    @tag("direct", "security")
    def reject_untrusted_direct_url(self) -> None:
        user_id = next_id()
        if not self._webhook(
            _message_update(
                user_id, "https://open.spotify.com.evil.com/track/11dFghVXANMlKmJXsNCbNl"
            ),
            "direct/rejected",
        ):
            return
        with self.client.get(
            f"http://telegram-stub:8081/reply/{user_id}",
            name="stub/rejected-reply",
            catch_response=True,
            timeout=2,
        ) as response:
            if response.status_code == 404:
                response.success()
            else:
                response.failure("untrusted url caused telegram reply")
