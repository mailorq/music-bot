import json
from pathlib import Path

import pytest

from loadtest.fixtures.harness import SyntheticProvider
from loadtest.fixtures.telegram_stub import latest, latest_text, record_callbacks, take_callback
from loadtest.ids import next_id
from music_bot.media.processing import NoSizeReduction
from music_bot.models import Provider


def test_stub_records_view_then_download_for_same_user() -> None:
    user_id = 123456789
    latest.pop(user_id, None)
    record_callbacks(
        user_id,
        json.dumps(
            {"inline_keyboard": [[{"text": "view", "callback_data": "view:abcdefghijkl:0"}]]}
        ),
    )
    record_callbacks(
        user_id,
        json.dumps(
            {
                "inline_keyboard": [
                    [{"text": "download", "callback_data": "download:abcdefghijkl:0"}]
                ]
            }
        ),
    )

    assert latest[user_id] == {
        "view": "view:abcdefghijkl:0",
        "download": "download:abcdefghijkl:0",
    }
    assert take_callback(user_id, "view") == "view:abcdefghijkl:0"
    assert take_callback(user_id, "download") == "download:abcdefghijkl:0"
    assert user_id not in latest
    assert user_id not in latest_text


async def test_synthetic_catalog_routes_match_source_cases() -> None:
    providers = [
        SyntheticProvider(Provider.YOUTUBE_MUSIC),
        SyntheticProvider(Provider.ITUNES),
        SyntheticProvider(Provider.BANDCAMP),
        SyntheticProvider(Provider.YOUTUBE),
    ]
    for query, expected in (
        ("Oasis Wonderwall", Provider.YOUTUBE_MUSIC),
        ("itunes sample", Provider.ITUNES),
        ("bandcamp sample", Provider.BANDCAMP),
        ("youtube fallback", Provider.YOUTUBE),
    ):
        tracks = [track for provider in providers for track in await provider.asearch(query, 1)]
        assert [track.provider for track in tracks] == [expected]


def test_load_ids_fit_telegram_integer_and_do_not_repeat() -> None:
    identifiers = {next_id() for _ in range(1000)}
    assert len(identifiers) == 1000
    assert all(0 < identifier < (1 << 63) for identifier in identifiers)


def test_stub_bounds_unconsumed_callbacks_and_retains_recent_chat() -> None:
    latest.clear()
    latest_text.clear()
    try:
        for user_id in range(10000):
            record_callbacks(
                user_id,
                json.dumps(
                    {
                        "inline_keyboard": [
                            [
                                {
                                    "text": "Smaller file",
                                    "callback_data": f"compact:{user_id:032x}",
                                }
                            ]
                        ]
                    }
                ),
                "fixture",
            )
        assert len(latest) == len(latest_text) == 4096
        assert take_callback(0, "compact") is None
        assert take_callback(9999, "compact") == f"compact:{9999:032x}"
        assert 9999 not in latest_text
    finally:
        latest.clear()
        latest_text.clear()


def test_fixture_preserves_compact_no_reduction_exit(monkeypatch: pytest.MonkeyPatch) -> None:
    from loadtest.fixtures import media_job

    def no_reduction() -> None:
        raise NoSizeReduction("source already compact")

    monkeypatch.setattr(media_job.job, "run", no_reduction)
    with pytest.raises(SystemExit) as result:
        media_job.run()
    assert result.value.code == 4


def test_fixture_barrier_waits_for_explicit_release(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from loadtest.fixtures import barriers

    path = tmp_path / "before"
    path.touch()
    monkeypatch.setenv("LOAD_FAULT_CONTROL_DIRECTORY", str(tmp_path))
    sleeps: list[float] = []

    def release(delay: float) -> None:
        assert path.exists()
        sleeps.append(delay)
        path.unlink()

    monkeypatch.setattr(barriers.time, "sleep", release)
    barriers.wait_barrier("before", 30)
    assert sleeps == [0.05]


def test_fixture_barrier_has_a_bounded_deadline(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from loadtest.fixtures import barriers

    (tmp_path / "before").touch()
    monkeypatch.setenv("LOAD_FAULT_CONTROL_DIRECTORY", str(tmp_path))
    clock = iter((0.0, 181.0))
    monkeypatch.setattr(barriers.time, "monotonic", lambda: next(clock))
    with pytest.raises(TimeoutError, match="barrier"):
        barriers.wait_barrier("before", 30)
