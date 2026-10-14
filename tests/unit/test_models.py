import pytest
from pydantic import ValidationError

from music_bot.models import Provider, Track


def test_track_rejects_nonstandard_ports_and_credentials() -> None:
    fields = {
        "provider": Provider.YOUTUBE_MUSIC,
        "provider_id": "sample",
        "title": "title",
        "artist": "artist",
        "duration_seconds": 259,
    }
    with pytest.raises(ValidationError):
        Track(**fields, url="https://music.youtube.com:444/watch?v=sample")
    with pytest.raises(ValidationError):
        Track(**fields, url="https://user@music.youtube.com/watch?v=sample")
    track = Track(
        **fields,
        url="https://music.youtube.com/watch?v=sample",
        artwork_url="https://i.ytimg.com:444/a",
    )
    assert track.artwork_url is None
