import signal
import sys
import time
from contextlib import nullcontext
from typing import Any

import pytest

from music_bot.media import matching
from music_bot.media.errors import DownloadError
from music_bot.models import CatalogMetadata, Provider, Track

_ID = "abcdefghijk"
_OTHER = "ZrOKjDZOtkA"


def _track(**changes: Any) -> Track:
    return Track.model_validate(
        {
            "provider": Provider.SPOTIFY,
            "provider_id": "11dFghVXANMlKmJXsNCbNl",
            "url": "https://open.spotify.com/track/11dFghVXANMlKmJXsNCbNl",
            "title": "Wonderwall",
            "artist": "Oasis",
            "duration_seconds": 259,
            **changes,
        }
    )


def _info(**changes: Any) -> dict[str, Any]:
    return {
        "id": _ID,
        "title": "Oasis - Wonderwall (Official Audio)",
        "duration": 259,
        "webpage_url": f"https://www.youtube.com/watch?v={_ID}",
        **changes,
    }


@pytest.fixture
def sources(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    state: dict[str, Any] = {"primary": [], "fallback": [], "full": {}, "calls": [], "closed": 0}

    class ProviderClient:
        def search(self, query: str, limit: int) -> list[Track]:
            state["calls"].append("music")
            if isinstance(state["primary"], Exception):
                raise state["primary"]
            return state["primary"]

        def close(self) -> None:
            state["closed"] += 1

    class Ydl:
        def __init__(self, options: dict[str, Any]) -> None:
            assert options["retries"] == 0 and options["cachedir"] is False

        def __enter__(self) -> Ydl:
            return self

        def __exit__(self, *args: Any) -> None:
            state["closed"] += 1

        def extract_info(self, url: str, download: bool) -> dict[str, Any]:
            assert not download
            state["calls"].append(url)
            result = (
                {"entries": state["fallback"]}
                if url.startswith("ytsearch3:")
                else state["full"][url]
            )
            if isinstance(result, Exception):
                raise result
            return result

    monkeypatch.setattr(matching, "selection_deadline", nullcontext)
    monkeypatch.setattr(matching, "YoutubeMusicProvider", ProviderClient)
    monkeypatch.setattr(matching, "YoutubeDL", Ydl)
    return state


def _primary(video_id: str = _ID, **changes: Any) -> Track:
    return _track(
        provider=Provider.YOUTUBE_MUSIC,
        provider_id=video_id,
        url=f"https://music.youtube.com/watch?v={video_id}",
        **changes,
    )


def test_music_primary_uses_structured_artist_and_title(sources: dict[str, Any]) -> None:
    candidate = _primary()
    sources["primary"] = [candidate]
    sources["full"][candidate.url] = _info(title="Wonderwall", artists=["Oasis"])
    result = matching.select_source(_track())
    assert result.video_id == _ID
    assert sources["calls"] == ["music", candidate.url]
    assert sources["closed"] == 2


@pytest.mark.parametrize("primary", [[], [_primary(title="Wonderwall (Live)")]])
def test_successful_empty_or_rejected_primary_allows_fallback(
    sources: dict[str, Any], primary: list[Track]
) -> None:
    sources["primary"] = primary
    sources["fallback"] = [_info()]
    sources["full"][_info()["webpage_url"]] = _info()
    assert matching.select_source(_track()).video_id == _ID
    assert sources["calls"] == ["music", "ytsearch3:Oasis Wonderwall", _info()["webpage_url"]]


def test_primary_outage_never_falls_back(sources: dict[str, Any]) -> None:
    sources["primary"] = OSError("unavailable")
    with pytest.raises(DownloadError, match="search failed"):
        matching.select_source(_track())
    assert sources["calls"] == ["music"]
    assert sources["closed"] == 1


def test_full_extraction_outage_does_not_masquerade_as_mismatch(sources: dict[str, Any]) -> None:
    candidate = _primary()
    sources["primary"] = [candidate]
    sources["full"][candidate.url] = TimeoutError()
    with pytest.raises(DownloadError, match="search failed"):
        matching.select_source(_track())
    assert sources["calls"] == ["music", candidate.url]
    assert sources["closed"] == 2


def test_rejected_full_candidate_does_not_hide_next_valid_one(sources: dict[str, Any]) -> None:
    first, second = _primary(), _primary(_OTHER)
    sources["primary"] = [first, second]
    sources["full"][first.url] = _info(title="Oasis Wonderwall Live")
    sources["full"][second.url] = _info(id=_OTHER, webpage_url=second.url)
    assert matching.select_source(_track()).video_id == _OTHER
    assert sources["calls"] == ["music", first.url, second.url]


@pytest.mark.parametrize("duration", [60, None, True, float("nan"), float("inf"), 1201, 10**1000])
def test_fallback_skips_invalid_duration(sources: dict[str, Any], duration: object) -> None:
    valid = _info(id=_OTHER, webpage_url=f"https://www.youtube.com/watch?v={_OTHER}")
    sources["fallback"] = [_info(duration=duration), valid]
    sources["full"][valid["webpage_url"]] = valid
    assert matching.select_source(_track()).video_id == _OTHER
    assert _info()["webpage_url"] not in sources["calls"]


@pytest.mark.parametrize(
    "suffix", ["karaoke", "remix", "slowed", "instrumental", "live", "cover", "remastered"]
)
def test_version_mismatch_rejected(suffix: str) -> None:
    with pytest.raises(matching.SourceMismatch):
        matching.validate_source(_track(), _info(title=f"Oasis Wonderwall {suffix}"), _ID)


@pytest.mark.parametrize(
    "changes",
    [
        {"id": _OTHER},
        {"webpage_url": f"https://www.youtube.com/watch?v={_OTHER}"},
        {"webpage_url": f"https://www.youtube.com:443/watch?v={_ID}"},
        {"webpage_url": f"https://user@www.youtube.com/watch?v={_ID}"},
        {"webpage_url": "https://www.youtube.com/playlist?list=123"},
        {"webpage_url": "https://127.0.0.1/"},
        {"is_live": True},
        {"live_status": "is_upcoming"},
        {"entries": []},
        {"artist": "Someone else", "title": "Wonderwall"},
        {"title": "Wall Wonder Oasis"},
        {"title": "Wonderwall"},
        {"title": "Oasis Wonderwall Live", "track": "Wonderwall", "artist": "Oasis"},
        {"track": "Other song", "artist": "Oasis"},
    ],
)
def test_full_identity_and_boundaries_rejected(changes: dict[str, Any]) -> None:
    with pytest.raises(matching.SourceMismatch):
        matching.validate_source(_track(), _info(**changes), _ID)


@pytest.mark.parametrize(
    ("artist", "title"), [("!!!", "!!!"), ("Oasis", "!!!"), ("___", "Wonderwall")]
)
def test_missing_meaningful_artist_or_title_rejected(artist: str, title: str) -> None:
    with pytest.raises(matching.SourceMismatch):
        matching.validate_source(_track(artist=artist, title=title), _info(), _ID)


def test_word_order_and_field_boundaries_preserved() -> None:
    track = _track(artist="One Two", title="Three Four")
    with pytest.raises(matching.SourceMismatch):
        matching.validate_source(track, _info(artist="One Three", title="Two Four"), _ID)
    with pytest.raises(matching.SourceMismatch):
        matching.validate_source(track, _info(artist="One Two", title="Four Three"), _ID)


def test_full_credits_and_known_explicit_isrc_conflicts() -> None:
    track = _track(
        metadata=CatalogMetadata(artists=("Oasis", "Guest"), explicit=False), isrc="GBABC1234567"
    )
    info = _info(
        artists=["Oasis", "Guest"], title="Wonderwall", explicit=False, isrc="GBABC1234567"
    )
    assert matching.validate_source(track, info, _ID) is info
    for change in [{"artists": ["Oasis"]}, {"explicit": True}, {"isrc": "GBABC1234568"}]:
        with pytest.raises(matching.SourceMismatch):
            matching.validate_source(track, {**info, **change}, _ID)


def test_candidates_are_bounded(sources: dict[str, Any]) -> None:
    sources["fallback"] = [_info(title="wrong")] * 3 + [_info()]
    with pytest.raises(DownloadError, match="no matching"):
        matching.select_source(_track())
    assert len(sources["calls"]) == 2


@pytest.mark.skipif(sys.platform == "win32", reason="production deadline requires posix signals")
def test_deadline_during_provider_call_closes_session_and_never_falls_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    closed: list[bool] = []

    class HangingProvider:
        def search(self, *args: Any) -> None:
            time.sleep(5)

        def close(self) -> None:
            closed.append(True)

    original = matching.selection_deadline
    monkeypatch.setattr(matching, "selection_deadline", lambda: original(0.05))
    monkeypatch.setattr(matching, "YoutubeMusicProvider", HangingProvider)

    def forbidden(*args: Any) -> None:
        pytest.fail("fallback must not run after timeout")

    monkeypatch.setattr(matching, "YoutubeDL", forbidden)
    with pytest.raises(DownloadError, match="timed out"):
        matching.select_source(_track())
    assert closed == [True]


@pytest.mark.skipif(sys.platform == "win32", reason="production deadline requires posix signals")
def test_deadline_interrupts_vendor_catch_and_restores_signal() -> None:
    previous = signal.getsignal(signal.SIGALRM)
    started = time.monotonic()
    with pytest.raises(DownloadError, match="timed out"):
        with matching.selection_deadline(0.05):
            try:
                time.sleep(5)
            except Exception:
                pytest.fail("vendor catch must not swallow the deadline")
    assert time.monotonic() - started < 1
    assert signal.getitimer(signal.ITIMER_REAL)[0] == 0
    assert signal.getsignal(signal.SIGALRM) == previous


@pytest.mark.skipif(sys.platform == "win32", reason="production deadline requires posix signals")
def test_existing_alarm_not_replaced() -> None:
    signal.setitimer(signal.ITIMER_REAL, 5)
    try:
        with pytest.raises(DownloadError, match="active alarm"), matching.selection_deadline():
            pytest.fail("must not enter deadline")
        assert signal.getitimer(signal.ITIMER_REAL)[0] > 0
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
