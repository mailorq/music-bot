import unicodedata
from datetime import date
from enum import StrEnum
from typing import Annotated
from urllib.parse import urlparse

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

ARTWORK_HOSTS = frozenset(
    {
        "i.scdn.co",
        "lh3.googleusercontent.com",
        "i.ytimg.com",
        "yt3.ggpht.com",
        "i1.sndcdn.com",
        "i2.sndcdn.com",
        "i3.sndcdn.com",
        "i4.sndcdn.com",
        "is1-ssl.mzstatic.com",
        "is2-ssl.mzstatic.com",
        "is3-ssl.mzstatic.com",
        "is4-ssl.mzstatic.com",
        "f4.bcbits.com",
    }
)


def _validate_query_characters(value: str) -> None:
    punctuation = frozenset(" -'&()!,+.")
    for index, character in enumerate(value):
        if character == "." and (index == 0 or index + 1 == len(value) or value[index + 1] != " "):
            raise ValueError("period must separate title words")
        category = unicodedata.category(character)
        if character in {"\ufe0e", "\ufe0f"}:
            raise ValueError("variation selectors are not allowed")
        if (
            character not in punctuation
            and category[0] not in {"L", "N"}
            and category not in {"Mn", "Mc"}
        ):
            raise ValueError("unsupported character in query")


class Provider(StrEnum):
    YOUTUBE_MUSIC = "youtube_music"
    SOUNDCLOUD = "soundcloud"
    SPOTIFY = "spotify"
    ITUNES = "itunes"
    BANDCAMP = "bandcamp"
    YOUTUBE = "youtube"


class SearchQuery(BaseModel):
    model_config = ConfigDict(frozen=True, strict=True, extra="forbid")

    text: str

    @field_validator("text")
    @classmethod
    def validate_text(cls, value: str) -> str:
        if len(value) > 100:
            raise ValueError("query length must be between 2 and 100 characters")
        _validate_query_characters(value)
        if any(unicodedata.normalize("NFKC", character) != character for character in value):
            raise ValueError("compatibility characters are not allowed")
        normalized = unicodedata.normalize("NFKC", value).strip()
        if not 2 <= len(normalized) <= 100:
            raise ValueError("query length must be between 2 and 100 characters")
        if any(character.isspace() and character != " " for character in normalized):
            raise ValueError("unsupported whitespace in query")
        normalized = " ".join(normalized.split())
        _validate_query_characters(normalized)
        return normalized


type MetadataText = Annotated[str, Field(min_length=1, max_length=250)]


class CatalogMetadata(BaseModel):
    model_config = ConfigDict(frozen=True, strict=True, extra="forbid")

    artists: tuple[MetadataText, ...] = Field(default=(), max_length=20)
    album: MetadataText | None = None
    album_artists: tuple[MetadataText, ...] = Field(default=(), max_length=20)
    release_date: str | None = Field(default=None, pattern=r"^\d{4}(-\d{2})?(-\d{2})?$")
    track_number: int | None = Field(default=None, ge=1, le=9999)
    track_count: int | None = Field(default=None, ge=1, le=9999)
    disc_number: int | None = Field(default=None, ge=1, le=999)
    disc_count: int | None = Field(default=None, ge=1, le=999)
    explicit: bool | None = None

    @field_validator("release_date")
    @classmethod
    def validate_release_date(cls, value: str | None) -> str | None:
        if value is not None:
            date.fromisoformat(value + {4: "-01-01", 7: "-01", 10: ""}[len(value)])
        return value

    @model_validator(mode="after")
    def validate_text(self) -> CatalogMetadata:
        for value in (*self.artists, *self.album_artists, self.album):
            if value is not None and any(unicodedata.category(c) in {"Cc", "Cs"} for c in value):
                raise ValueError("metadata contains control characters")
        return self


class Track(BaseModel):
    model_config = ConfigDict(frozen=True, strict=True, extra="forbid")

    provider: Provider
    provider_id: str = Field(min_length=1, max_length=128)
    title: str = Field(min_length=1, max_length=250)
    artist: str = Field(min_length=1, max_length=250)
    url: str = Field(max_length=2048)
    artwork_url: str | None = None
    duration_seconds: int = Field(ge=30, le=1200)
    isrc: str | None = Field(default=None, pattern=r"^[A-Z]{2}[A-Z0-9]{3}[0-9]{7}$")
    direct: bool = False
    metadata: CatalogMetadata | None = None
    resolved_provider_id: str | None = Field(default=None, pattern=r"^[A-Za-z0-9]{22}$")

    @field_validator("title", "artist")
    @classmethod
    def validate_labels(cls, value: str) -> str:
        if not value.strip() or any(unicodedata.category(c) in {"Cc", "Cs"} for c in value):
            raise ValueError("track label contains control characters or is empty")
        return value

    @field_validator("artwork_url")
    @classmethod
    def validate_artwork(cls, value: str | None) -> str | None:
        if value is None:
            return None
        try:
            parsed = urlparse(value)
            valid_port = parsed.port is None
        except ValueError:
            return None
        if (
            len(value) > 2048
            or parsed.scheme != "https"
            or parsed.hostname not in ARTWORK_HOSTS
            or not valid_port
            or parsed.username is not None
            or parsed.password is not None
        ):
            return None
        return value

    @model_validator(mode="after")
    def validate_urls(self) -> Track:
        parsed = urlparse(self.url)
        expected_hosts = {
            Provider.YOUTUBE_MUSIC: {"music.youtube.com", "www.youtube.com"},
            Provider.SOUNDCLOUD: {"soundcloud.com", "www.soundcloud.com"},
            Provider.SPOTIFY: {"open.spotify.com"},
            Provider.ITUNES: {"itunes.apple.com", "music.apple.com"},
            Provider.YOUTUBE: {"www.youtube.com", "youtube.com"},
        }
        try:
            valid_port = parsed.port is None
        except ValueError as error:
            raise ValueError("invalid track url") from error
        if (
            parsed.scheme != "https"
            or (
                parsed.hostname not in expected_hosts.get(self.provider, set())
                and not (
                    self.provider is Provider.BANDCAMP
                    and parsed.hostname is not None
                    and parsed.hostname.endswith(".bandcamp.com")
                    and parsed.path.startswith("/track/")
                )
            )
            or not valid_port
            or parsed.username is not None
            or parsed.password is not None
        ):
            raise ValueError("invalid track url")
        return self


class DirectTrackUrl(BaseModel):
    model_config = ConfigDict(frozen=True, strict=True, extra="forbid")

    provider: Provider
    track_id: str = Field(min_length=1, max_length=128)
    clean_url: str = Field(min_length=1, max_length=2048)
