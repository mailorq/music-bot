import unicodedata
from enum import StrEnum
from urllib.parse import urlparse

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


class Provider(StrEnum):
    YOUTUBE_MUSIC = "youtube_music"
    SOUNDCLOUD = "soundcloud"
    SPOTIFY = "spotify"


class SearchQuery(BaseModel):
    model_config = ConfigDict(frozen=True)

    text: str

    @field_validator("text")
    @classmethod
    def validate_text(cls, value: str) -> str:
        normalized = unicodedata.normalize("NFKC", value).strip()
        if not 2 <= len(normalized) <= 100:
            raise ValueError("query length must be between 2 and 100 characters")
        if any(character.isspace() and character != " " for character in normalized):
            raise ValueError("unsupported whitespace in query")
        normalized = " ".join(normalized.split())
        punctuation = frozenset(" -'&()!,+")
        for character in normalized:
            category = unicodedata.category(character)
            if character in {"\ufe0e", "\ufe0f"}:
                raise ValueError("variation selectors are not allowed")
            if character not in punctuation and category[0] not in {"L", "N", "M"}:
                raise ValueError("unsupported character in query")
        return normalized


class Track(BaseModel):
    model_config = ConfigDict(frozen=True)

    provider: Provider
    provider_id: str = Field(min_length=1, max_length=128)
    title: str = Field(min_length=1, max_length=250)
    artist: str = Field(min_length=1, max_length=250)
    url: str
    artwork_url: str | None = None
    duration_seconds: int | None = Field(default=None, ge=0)

    @model_validator(mode="after")
    def validate_urls(self) -> Track:
        host = urlparse(self.url).hostname
        expected_hosts = {
            Provider.YOUTUBE_MUSIC: {"music.youtube.com", "www.youtube.com"},
            Provider.SOUNDCLOUD: {"soundcloud.com", "www.soundcloud.com"},
            Provider.SPOTIFY: {"open.spotify.com"},
        }
        if urlparse(self.url).scheme != "https" or host not in expected_hosts[self.provider]:
            raise ValueError("invalid track url")
        if self.artwork_url is not None and urlparse(self.artwork_url).scheme != "https":
            raise ValueError("invalid artwork url")
        return self
