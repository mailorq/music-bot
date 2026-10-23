import json
import time
from urllib.error import HTTPError
from urllib.request import Request, urlopen

_BOT = "http://bot:8080/webhook"
_STUB = "http://telegram-stub:8081"
_SECRET = "loadtest_secret_0123456789abcdef"


def webhook(user_id: int, text: str, secret: str = _SECRET, message_id: int = 1) -> int:
    payload = {
        "update_id": user_id + message_id,
        "message": {
            "message_id": message_id,
            "date": int(time.time()),
            "chat": {"id": user_id, "type": "private"},
            "from": {"id": user_id, "is_bot": False, "first_name": "smoke"},
            "text": text,
        },
    }
    request = Request(
        _BOT,
        data=json.dumps(payload).encode(),
        headers={
            "Content-Type": "application/json",
            "X-Telegram-Bot-Api-Secret-Token": secret,
        },
    )
    try:
        with urlopen(request, timeout=10) as response:
            return int(response.status)
    except HTTPError as error:
        return error.code


def reply(user_id: int) -> str | None:
    for _ in range(10):
        try:
            with urlopen(f"{_STUB}/reply/{user_id}", timeout=2) as response:
                return str(json.load(response)["text"])
        except HTTPError as error:
            if error.code != 404:
                raise
        time.sleep(0.1)
    return None


def main() -> None:
    first = 7_000_000_000
    assert webhook(first, "Oasis Wonderwall", secret="invalid_secret_0123456789abcdef") == 401
    assert reply(first) is None

    rejected = (
        "http://malicious.com/test",
        "https://open.spotify.com.evil.com/track/11dFghVXANMlKmJXsNCbNl",
        "https://127.0.0.1/test",
        "https://youtube.com/watch?v=xxx&list=PL123",
    )
    for index, url in enumerate(rejected, start=1):
        user_id = first + index
        assert webhook(user_id, url) == 200
        assert reply(user_id) is None

    for index, url in enumerate(
        (
            "https://open.spotify.com/album/11dFghVXANMlKmJXsNCbNl",
            "https://music.apple.com/us/album/example/123456",
            "https://soundcloud.com/artist/sets/example",
        ),
        start=5,
    ):
        user_id = first + index
        assert webhook(user_id, url) == 200
        assert reply(user_id) is None

    accepted = (
        "https://music.youtube.com/watch?v=dQw4w9WgXcQ&list=PL123",
        "https://youtu.be/ZrOKjDZOtkA",
        "https://m.youtube.com/watch?v=abcdefghijk&list=RD123",
        "https://open.spotify.com/track/11dFghVXANMlKmJXsNCbNl",
        "https://spotify.link/AbC123?si=tracker",
        "https://music.apple.com/us/song/example/987654",
        "https://soundcloud.com/artist/example-track",
        "https://on.soundcloud.com/AbC123?utm=share",
        "https://m.soundcloud.com/artist/example-track?utm_source=clipboard",
        "https://artist.bandcamp.com/track/example-track",
        "https://open.spotify.com/intl-fr/track/0HNYNlw8qpQl0tIV6eDiJm?si=share",
        "https://music.apple.com/jp/song/1549485434",
        "https://music.apple.com/jp/song/夜に駆ける/1549485434",
        "https://music.apple.com/jp/song/%E5%A4%9C%E3%81%AB/1549485434",
        "https://music.apple.com/jp/album/1549485242?i=1549485434",
        "https://music.apple.com/jp/album/%E5%A4%9C%E3%81%AB/1549485242?i=1549485434&uo=4",
    )
    for index, url in enumerate(accepted, start=8):
        if "music.apple.com" in url:
            time.sleep(4.1)
        user_id = first + index
        assert webhook(user_id, url) == 200
        assert reply(user_id) == "Download queued. You'll receive the audio when it's ready."
        if index == 8:
            assert webhook(user_id, url) == 200
            assert reply(user_id) == "This download has already been requested."

    print(f"direct webhook smoke passed for six providers and {len(accepted)} url forms")


if __name__ == "__main__":
    main()
