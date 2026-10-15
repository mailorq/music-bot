import os
from types import SimpleNamespace
from unittest.mock import patch

import pytest

with patch.dict(os.environ, {"LOCUST_SKIP_MONKEY_PATCH": "1"}):
    pytest.importorskip("locust")

from loadtest.locustfile import BotUser


class Response:
    def __init__(self, status: int, text: str = "") -> None:
        self.status_code = status
        self.text = text
        self.request_meta: dict[str, str] = {}
        self.errors: list[str] = []

    def __enter__(self) -> Response:
        return self

    def __exit__(self, *args: object) -> None:
        return None

    def json(self) -> dict[str, str]:
        return {"text": self.text}

    def success(self) -> None:
        return None

    def failure(self, reason: str) -> None:
        self.errors.append(reason)


def test_final_callback_probe_accepts_busy_without_recording_missing_result(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    responses = [Response(404) for _ in range(19)] + [
        Response(200, "поиск загружен. попробуй немного позже")
    ]
    pending = iter(responses)
    user = SimpleNamespace(client=SimpleNamespace(get=lambda *args, **kwargs: next(pending)))
    monkeypatch.setattr("loadtest.locustfile.time.sleep", lambda _: None)
    assert BotUser._callback_data(user, 1, "download") is None
    assert not any(response.errors for response in responses)
    assert responses[-1].request_meta["name"] == "stub/search-provider-busy"


def test_empty_deterministic_catalog_is_a_failure() -> None:
    responses = [
        Response(404),
        Response(200, "ничего не найдено или источники временно недоступны"),
    ]
    pending = iter(responses)
    user = SimpleNamespace(client=SimpleNamespace(get=lambda *args, **kwargs: next(pending)))
    with pytest.raises(RuntimeError, match="no result"):
        BotUser._callback_data(user, 1, "download")
    assert responses[-1].errors == ["deterministic catalog returned no result"]
    assert responses[-1].request_meta["name"] == "stub/search-empty"


@pytest.mark.parametrize(
    "scenario",
    [
        "cached_search",
        "catalog_routes",
        "replay_download",
        "direct_track",
        "reject_untrusted_direct_url",
    ],
)
def test_rejected_webhook_does_not_poll_telegram(scenario: str) -> None:
    def forbidden(*args: object, **kwargs: object) -> None:
        raise AssertionError("rejected ingress must not poll telegram")

    user = SimpleNamespace(
        _webhook=lambda *args, **kwargs: False,
        _callback_data=forbidden,
        client=SimpleNamespace(get=forbidden),
    )
    getattr(BotUser, scenario)(user)
