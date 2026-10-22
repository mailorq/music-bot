import sys
from contextlib import ExitStack, redirect_stdout

from music_bot.catalog.providers import SoundcloudProvider, SpotifyProvider, YoutubeMusicProvider
from music_bot.catalog.sdk.protocol import (
    REQUEST_LIMIT,
    RESPONSE_LIMIT,
    SDK_REQUEST,
    SDKConfig,
    SDKLookup,
    SDKReady,
    SDKResponse,
)
from music_bot.models import Provider


def run() -> None:
    source, output = sys.stdin.buffer, sys.stdout.buffer
    initialization = source.readline(REQUEST_LIMIT + 1)
    if len(initialization) > REQUEST_LIMIT or not initialization.endswith(b"\n"):
        raise ValueError("sdk initialization frame is invalid")
    config = SDKConfig.model_validate_json(initialization)
    with ExitStack() as stack, redirect_stdout(sys.stderr):
        client: YoutubeMusicProvider | SpotifyProvider | SoundcloudProvider
        if config.provider is Provider.YOUTUBE_MUSIC:
            client = YoutubeMusicProvider()
            stack.callback(client.close)
        elif config.provider is Provider.SPOTIFY:
            if config.client_id is None or config.client_secret is None:
                raise ValueError("spotify credentials are unavailable")
            client = SpotifyProvider(
                config.client_id.get_secret_value(), config.client_secret.get_secret_value()
            )
            stack.callback(client.close)
        else:
            if config.client_id is None:
                raise ValueError("soundcloud credentials are unavailable")
            client = SoundcloudProvider(config.client_id.get_secret_value())
        output.write(SDKReady(status="ready").model_dump_json().encode() + b"\n")
        output.flush()
        while line := source.readline(REQUEST_LIMIT + 1):
            if len(line) > REQUEST_LIMIT or not line.endswith(b"\n"):
                raise ValueError("sdk request frame is invalid")
            request = SDK_REQUEST.validate_json(line)
            try:
                if isinstance(request, SDKLookup):
                    if isinstance(client, YoutubeMusicProvider):
                        raise ValueError("youtube music lookup is unsupported")
                    tracks = [client.lookup(request.direct)]
                else:
                    tracks = client.search(request.query.text, request.limit)[: request.limit]
                response = SDKResponse(request_id=request.request_id, tracks=tracks)
            except ValueError:
                response = SDKResponse(request_id=request.request_id, error="invalid")
            except Exception:
                # provider exceptions may contain credentials and response payloads
                response = SDKResponse(request_id=request.request_id, error="unavailable")
            payload = response.model_dump_json().encode()
            # a rich search result may reduce the batch size within the fixed ipc budget
            while (
                len(payload) + 1 > RESPONSE_LIMIT
                and response.tracks
                and not isinstance(request, SDKLookup)
            ):
                response.tracks.pop()
                payload = response.model_dump_json().encode()
            if len(payload) + 1 > RESPONSE_LIMIT:
                raise ValueError("sdk response frame is too large")
            output.write(payload + b"\n")
            output.flush()


if __name__ == "__main__":
    run()
