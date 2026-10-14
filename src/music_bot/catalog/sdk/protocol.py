from typing import Annotated, Literal

import orjson
from pydantic import BaseModel, ConfigDict, Field, SecretStr, TypeAdapter, model_validator

from music_bot.catalog.url_parser import parse_direct_track_url
from music_bot.models import DirectTrackUrl, Provider, SearchQuery, Track

REQUEST_LIMIT = 4096
RESPONSE_LIMIT = 64 * 1024
type SDKName = Literal[Provider.YOUTUBE_MUSIC, Provider.SPOTIFY, Provider.SOUNDCLOUD]


class SDKConfig(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    provider: SDKName
    client_id: SecretStr | None = None
    client_secret: SecretStr | None = None

    def wire(self) -> bytes:
        return orjson.dumps(
            {
                "provider": self.provider.value,
                "client_id": self.client_id.get_secret_value() if self.client_id else None,
                "client_secret": (
                    self.client_secret.get_secret_value() if self.client_secret else None
                ),
            }
        )


class SDKReady(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    status: Literal["ready"]


class SDKSearch(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    operation: Literal["search"] = "search"
    request_id: int = Field(default=1, ge=1, le=2**63 - 1)
    query: SearchQuery
    limit: int = Field(ge=1, le=10)


class SDKLookup(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    operation: Literal["lookup"] = "lookup"
    request_id: int = Field(default=1, ge=1, le=2**63 - 1)
    direct: DirectTrackUrl

    @model_validator(mode="after")
    def validate_identity(self) -> SDKLookup:
        if self.direct.provider not in {Provider.SPOTIFY, Provider.SOUNDCLOUD} or (
            parse_direct_track_url(self.direct.clean_url) != self.direct
        ):
            raise ValueError("sdk lookup requires a canonical supported track")
        return self


type SDKRequest = SDKSearch | SDKLookup
SDK_REQUEST: TypeAdapter[SDKRequest] = TypeAdapter(
    Annotated[SDKRequest, Field(discriminator="operation")]
)


class SDKResponse(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    request_id: int = Field(ge=1, le=2**63 - 1)
    tracks: list[Track] = Field(default_factory=list, max_length=10)
    error: Literal["invalid", "unavailable"] | None = None

    @model_validator(mode="after")
    def validate_result(self) -> SDKResponse:
        if self.error is not None and self.tracks:
            raise ValueError("error response contains tracks")
        return self
