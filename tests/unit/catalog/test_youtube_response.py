import io
from contextlib import closing
from typing import Any

import pytest
import requests

from music_bot.catalog.providers import YoutubeMusicProvider


@pytest.fixture
def transport(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    state: dict[str, Any] = {
        "body": b'{"contents":{"sectionListRenderer":{"contents":[]}}}',
        "status": 200,
        "raw": [],
    }

    class Body(io.BytesIO):
        def release_conn(self) -> None:
            self.close()

    class Adapter(requests.adapters.BaseAdapter):
        def send(self, request: Any, **kwargs: Any) -> requests.Response:
            response = requests.Response()
            response.status_code = state["status"]
            response.url = request.url
            response.request = request
            raw = Body(state["body"])
            state["raw"].append(raw)
            response.raw = raw
            return response

        def close(self) -> None:
            state["closed"] = True

    class Session(requests.Session):
        def __init__(self) -> None:
            super().__init__()
            self.mount("https://", Adapter())

    monkeypatch.setattr(requests, "Session", Session)
    return state


@pytest.mark.parametrize("body", [b'{"responseContext":{}}', b'{"error":{}}', b"[]", b"not json"])
def test_malformed_success_never_becomes_empty(transport: dict[str, Any], body: bytes) -> None:
    transport["body"] = body
    with closing(YoutubeMusicProvider()) as provider:
        with pytest.raises((RuntimeError, ValueError)):
            provider.search("Artist Song", 3)
    assert transport["closed"] and transport["raw"][-1].closed


def test_recognized_empty_response_and_continuation(transport: dict[str, Any]) -> None:
    with closing(YoutubeMusicProvider()) as provider:
        assert provider.search("Artist Song", 3) == []
        transport["body"] = b'{"continuationContents":{}}'
        response = provider._client._session.post(
            "https://music.youtube.com/youtubei/v1/search", json={"continuation": "token"}
        )
        assert response.json() == {"continuationContents": {}}
        assert provider._client._send_request(
            "search", {"query": "Artist Song"}, "&ctoken=token&continuation=token"
        ) == {"continuationContents": {}}
        with pytest.raises(RuntimeError):
            provider._client._session.post("https://music.youtube.com/youtubei/v1/search", json={})
    assert transport["closed"] and all(raw.closed for raw in transport["raw"][1:])


def test_failed_visitor_request_closes_response(transport: dict[str, Any]) -> None:
    transport["status"] = 503
    with closing(YoutubeMusicProvider()) as provider:
        with pytest.raises(requests.HTTPError):
            provider.search("Artist Song", 3)
    assert len(transport["raw"]) == 1 and transport["raw"][0].closed


def test_failed_constructor_closes_owned_session(
    transport: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    import ytmusicapi

    def fail(**kwargs: Any) -> None:
        raise RuntimeError("construction failed")

    monkeypatch.setattr(ytmusicapi, "YTMusic", fail)
    with pytest.raises(RuntimeError, match="construction failed"):
        YoutubeMusicProvider()
    assert transport["closed"]
