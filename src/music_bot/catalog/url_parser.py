import re
import unicodedata
from urllib.parse import parse_qsl, unquote, urlsplit

from music_bot.models import DirectTrackUrl, Provider

_VIDEO_ID = re.compile(r"[A-Za-z0-9_-]{11}\Z")
_SPOTIFY_TRACK = re.compile(r"/(?:intl-[a-z]{2}/)?track/([A-Za-z0-9]{22})/?\Z")
_SHORT_PATH = re.compile(r"/([A-Za-z0-9_-]{1,64})/?\Z")
_APPLE_SONG = re.compile(r"/([a-z]{2})/song/(?:([^/]{1,1024})/)?([1-9][0-9]{0,19})/?\Z")
_APPLE_ALBUM = re.compile(r"/([a-z]{2})/album/(?:([^/]{1,1024})/)?([1-9][0-9]{0,19})/?\Z")
_SOUNDCLOUD_TRACK = re.compile(r"/([A-Za-z0-9_-]{1,60})/([A-Za-z0-9_-]{1,60})/?\Z")
_BANDCAMP_HOST = re.compile(r"([a-z0-9](?:[a-z0-9-]{0,38}[a-z0-9])?)\.bandcamp\.com\Z")
_BANDCAMP_TRACK = re.compile(r"/track/([a-z0-9-]{1,80})/?\Z")


class InvalidTrackUrl(ValueError):
    pass


class UnsupportedTrackResource(ValueError):
    pass


def looks_like_url(value: str) -> bool:
    if "://" in value:
        return True
    return any("." in word and not word.endswith(".") for word in value.split())


def _query_pairs(query: str) -> list[tuple[str, str]]:
    if len(query) > 512 or not query.isascii():
        raise InvalidTrackUrl("invalid query length or characters")
    try:
        return parse_qsl(query, keep_blank_values=True, strict_parsing=True, max_num_fields=8)
    except ValueError as error:
        raise InvalidTrackUrl("invalid query") from error


def _validate_apple_slug(slug: str | None) -> None:
    if slug is None:
        return
    if re.search(r"%(?![0-9A-Fa-f]{2})", slug):
        raise InvalidTrackUrl("invalid apple slug encoding")
    try:
        decoded = unquote(slug, encoding="utf-8", errors="strict")
    except UnicodeDecodeError as error:
        raise InvalidTrackUrl("invalid apple slug encoding") from error
    if decoded in {".", ".."} or any(
        character in "/\\?#@:%"
        or character.isspace()
        or unicodedata.category(character)[0] in {"C", "Z"}
        for character in decoded
    ):
        raise InvalidTrackUrl("invalid apple display slug")


def _parse_short_url(value: str, expected_host: str) -> str | None:
    if not 1 <= len(value) <= 2048:
        raise InvalidTrackUrl("invalid url characters")
    try:
        parsed = urlsplit(value)
        host = parsed.hostname
        port = parsed.port
    except ValueError as error:
        raise InvalidTrackUrl("invalid url syntax") from error
    if host != expected_host:
        return None
    if any(not 33 <= ord(character) <= 126 for character in value):
        raise InvalidTrackUrl("invalid url characters")
    if (
        parsed.scheme != "https"
        or port is not None
        or parsed.username is not None
        or parsed.password is not None
        or "@" in parsed.netloc
        or "%" in parsed.netloc
        or "%" in parsed.path
        or "\\" in value
        or parsed.fragment
    ):
        raise InvalidTrackUrl("untrusted url")
    _query_pairs(parsed.query)
    matched = _SHORT_PATH.fullmatch(parsed.path)
    if matched is None:
        raise InvalidTrackUrl("invalid short link path")
    return f"https://{expected_host}/{matched.group(1)}"


def parse_spotify_short_url(value: str) -> str | None:
    return _parse_short_url(value, "spotify.link")


def parse_soundcloud_short_url(value: str) -> str | None:
    return _parse_short_url(value, "on.soundcloud.com")


def parse_direct_track_url(value: str) -> DirectTrackUrl:
    if not 1 <= len(value) <= 2048 or any(
        ord(character) < 33 or ord(character) == 127 for character in value
    ):
        raise InvalidTrackUrl("invalid url characters")
    if "\\" in value or "#" in value:
        raise InvalidTrackUrl("invalid url syntax")
    try:
        parsed = urlsplit(value)
        host = parsed.hostname
        port = parsed.port
    except ValueError as error:
        raise InvalidTrackUrl("invalid url syntax") from error
    if (
        parsed.scheme != "https"
        or host is None
        or port is not None
        or parsed.username is not None
        or parsed.password is not None
        or "@" in parsed.netloc
        or "%" in parsed.netloc
        or (host != "music.apple.com" and ("%" in parsed.path or not value.isascii()))
        or parsed.fragment
    ):
        raise InvalidTrackUrl("untrusted url")
    pairs = _query_pairs(parsed.query)

    if host in {"youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com"}:
        if parsed.path == "/playlist":
            raise UnsupportedTrackResource("playlist is not a track")
        if parsed.path != "/watch":
            raise InvalidTrackUrl("invalid youtube track path")
        ids = [item for key, item in pairs if key == "v"]
        if len(ids) != 1 or _VIDEO_ID.fullmatch(ids[0]) is None:
            raise InvalidTrackUrl("invalid youtube video id")
        provider = Provider.YOUTUBE_MUSIC if host == "music.youtube.com" else Provider.YOUTUBE
        clean_host = (
            "music.youtube.com" if provider is Provider.YOUTUBE_MUSIC else "www.youtube.com"
        )
        return DirectTrackUrl(
            provider=provider,
            track_id=ids[0],
            clean_url=f"https://{clean_host}/watch?v={ids[0]}",
        )

    if host == "youtu.be":
        identifier = parsed.path.removeprefix("/")
        if _VIDEO_ID.fullmatch(identifier) is None:
            raise InvalidTrackUrl("invalid youtube video id")
        return DirectTrackUrl(
            provider=Provider.YOUTUBE,
            track_id=identifier,
            clean_url=f"https://www.youtube.com/watch?v={identifier}",
        )

    if host == "open.spotify.com":
        matched = _SPOTIFY_TRACK.fullmatch(parsed.path)
        if matched is None:
            if parsed.path.startswith(("/album/", "/playlist/", "/artist/", "/collection/")):
                raise UnsupportedTrackResource("spotify resource is not a track")
            raise InvalidTrackUrl("invalid spotify track path")
        identifier = matched.group(1)
        return DirectTrackUrl(
            provider=Provider.SPOTIFY,
            track_id=identifier,
            clean_url=f"https://open.spotify.com/track/{identifier}",
        )

    if host == "music.apple.com":
        song = _APPLE_SONG.fullmatch(parsed.path)
        album = _APPLE_ALBUM.fullmatch(parsed.path)
        if song is not None:
            _validate_apple_slug(song.group(2))
            identifier = song.group(3)
            ids = [item for key, item in pairs if key == "i"]
            if len(ids) > 1 or (ids and ids[0] != identifier):
                raise InvalidTrackUrl("conflicting apple track id")
            return DirectTrackUrl(
                provider=Provider.ITUNES,
                track_id=identifier,
                clean_url=f"https://music.apple.com/{song.group(1)}/song/{identifier}",
            )
        if album is not None:
            _validate_apple_slug(album.group(2))
            ids = [item for key, item in pairs if key == "i"]
            if len(ids) != 1 or not re.fullmatch(r"[1-9][0-9]{0,19}", ids[0]):
                raise UnsupportedTrackResource("apple album requires a song id")
            return DirectTrackUrl(
                provider=Provider.ITUNES,
                track_id=ids[0],
                clean_url=f"https://music.apple.com/{album.group(1)}/song/{ids[0]}",
            )
        if "/album/" in parsed.path or "/playlist/" in parsed.path:
            raise UnsupportedTrackResource("apple resource is not a track")
        raise InvalidTrackUrl("invalid apple track path")

    if host in {"soundcloud.com", "www.soundcloud.com", "m.soundcloud.com"}:
        matched = _SOUNDCLOUD_TRACK.fullmatch(parsed.path)
        if matched is None or matched.group(2).lower() in {
            "sets",
            "albums",
            "playlists",
            "tracks",
            "likes",
            "reposts",
        }:
            raise UnsupportedTrackResource("soundcloud resource is not a track")
        identifier = f"{matched.group(1)}/{matched.group(2)}"
        return DirectTrackUrl(
            provider=Provider.SOUNDCLOUD,
            track_id=identifier,
            clean_url=f"https://soundcloud.com/{identifier}",
        )

    bandcamp = _BANDCAMP_HOST.fullmatch(host)
    if bandcamp is not None and not bandcamp.group(1).startswith("xn--"):
        matched = _BANDCAMP_TRACK.fullmatch(parsed.path)
        if matched is None:
            if parsed.path.startswith("/album/"):
                raise UnsupportedTrackResource("bandcamp album is not a track")
            raise InvalidTrackUrl("invalid bandcamp track path")
        identifier = f"{bandcamp.group(1)}/{matched.group(1)}"
        return DirectTrackUrl(
            provider=Provider.BANDCAMP,
            track_id=identifier,
            clean_url=f"https://{host}/track/{matched.group(1)}",
        )

    raise InvalidTrackUrl("untrusted url host")
