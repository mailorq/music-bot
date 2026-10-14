import argparse
import asyncio
import json
import os
import shutil
import subprocess
import sys
import time
from datetime import UTC, datetime
from importlib.metadata import version
from pathlib import Path
from tempfile import TemporaryDirectory

from pydantic import SecretStr

from music_bot.catalog.direct import DirectMetadataInvalid, DirectResolver
from music_bot.catalog.sdk.provider import SDKProvider
from music_bot.catalog.url_parser import (
    InvalidTrackUrl,
    UnsupportedTrackResource,
    parse_direct_track_url,
)
from music_bot.catalog.url_resolver import SoundcloudShortResolver, SpotifyShortResolver
from music_bot.models import Provider, Track

_DIRECT_GROUPS = (
    (
        Provider.YOUTUBE_MUSIC,
        "dQw4w9WgXcQ",
        ("https://music.youtube.com/watch?v=dQw4w9WgXcQ&list=RDdQw4w9WgXcQ&index=1",),
    ),
    (
        Provider.YOUTUBE,
        "dQw4w9WgXcQ",
        (
            "https://youtube.com/watch?v=dQw4w9WgXcQ",
            "https://www.youtube.com/watch?v=dQw4w9WgXcQ&list=RDdQw4w9WgXcQ",
            "https://m.youtube.com/watch?v=dQw4w9WgXcQ",
            "https://youtu.be/dQw4w9WgXcQ?si=share",
        ),
    ),
    (
        Provider.SPOTIFY,
        "0HNYNlw8qpQl0tIV6eDiJm",
        (
            "https://open.spotify.com/track/0HNYNlw8qpQl0tIV6eDiJm?si=share",
            "https://open.spotify.com/intl-fr/track/0HNYNlw8qpQl0tIV6eDiJm",
        ),
    ),
    (
        Provider.ITUNES,
        "1559885421",
        (
            "https://music.apple.com/us/song/never-gonna-give-you-up/1559885421",
            "https://music.apple.com/us/album/never-gonna-give-you-up/1559885420?i=1559885421&uo=4",
        ),
    ),
    (
        Provider.ITUNES,
        "1549485434",
        (
            "https://music.apple.com/jp/song/1549485434",
            "https://music.apple.com/jp/song/夜に駆ける/1549485434",
            "https://music.apple.com/jp/song/%E5%A4%9C%E3%81%AB/1549485434",
            "https://music.apple.com/jp/album/1549485242?i=1549485434",
            "https://music.apple.com/jp/album/%E5%A4%9C%E3%81%AB/1549485242?i=1549485434&uo=4",
        ),
    ),
    (
        Provider.SOUNDCLOUD,
        "k92label/noah-tauber-first-light-k92-u100",
        (
            "https://soundcloud.com/k92label/noah-tauber-first-light-k92-u100",
            "https://www.soundcloud.com/k92label/noah-tauber-first-light-k92-u100?si=share",
        ),
    ),
    (
        Provider.BANDCAMP,
        "kevinmacleod/wholesome",
        ("https://kevinmacleod.bandcamp.com/track/wholesome?from=search",),
    ),
)
_REJECTED = (
    "http://malicious.com/test",
    "https://open.spotify.com.evil.com/track/0HNYNlw8qpQl0tIV6eDiJm",
    "https://127.0.0.1/test",
    "https://169.254.169.254/latest/meta-data/",
    "https://open.spotify.com:443/track/0HNYNlw8qpQl0tIV6eDiJm",
    "https://user@open.spotify.com/track/0HNYNlw8qpQl0tIV6eDiJm",
    "https://open.spotify.com/intl-fr/album/0HNYNlw8qpQl0tIV6eDiJm",
    "https://music.apple.com/jp/album/1549485242",
    "https://soundcloud.com/k92label/sets/first-light",
    "https://kevinmacleod.bandcamp.com/album/complete-collection-creative-commons",
    "https://youtube.com/shorts/dQw4w9WgXcQ",
    "https://music.apple.com/jp/song/%252f/1549485434",
)

type Result = dict[str, str | int | bool | None]


async def check_sources() -> tuple[list[Result], Track | None]:
    results: list[Result] = []
    for url in _REJECTED:
        try:
            parse_direct_track_url(url)
        except InvalidTrackUrl, UnsupportedTrackResource:
            results.append({"phase": "boundary", "url": url, "status": "passed"})
        else:
            results.append({"phase": "boundary", "url": url, "status": "failed"})

    spotify_id, spotify_secret = os.getenv("SPOTIFY_CLIENT_ID"), os.getenv("SPOTIFY_CLIENT_SECRET")
    soundcloud_id = os.getenv("SOUNDCLOUD_CLIENT_ID")
    resolver = DirectResolver(
        SDKProvider(Provider.SPOTIFY, SecretStr(spotify_id), SecretStr(spotify_secret))
        if spotify_id and spotify_secret
        else None,
        SDKProvider(Provider.SOUNDCLOUD, SecretStr(soundcloud_id)) if soundcloud_id else None,
    )
    targets = {}
    bandcamp: Track | None = None
    try:
        for provider, identifier, urls in _DIRECT_GROUPS:
            for url in urls:
                try:
                    direct = parse_direct_track_url(url)
                    if (direct.provider, direct.track_id) != (provider, identifier):
                        raise ValueError("unexpected identity")
                    targets[direct.clean_url] = direct
                    results.append(
                        {
                            "phase": "parse",
                            "url": url,
                            "status": "passed",
                            "canonical": direct.clean_url,
                        }
                    )
                except ValueError:
                    results.append({"phase": "parse", "url": url, "status": "failed"})

        for short_resolver, url, short_id in (
            (SpotifyShortResolver(), "https://spotify.link/TIG6rLB7yDb", "56y1jOTK0XSvJzVv9vHQBK"),
            (
                SoundcloudShortResolver(),
                "https://on.soundcloud.com/4omXMEMeAitNr3mK6",
                "k92label/noah-tauber-first-light-k92-u100",
            ),
            (SpotifyShortResolver(), "https://spotify.link/c1PSOk0RtXb", None),
            (SoundcloudShortResolver(), "https://on.soundcloud.com/pJMG9", None),
        ):
            started = time.monotonic()
            result: Result = {"phase": "short", "url": url}
            try:
                direct = await short_resolver.resolve(url)
                result["status"] = "passed" if direct.track_id == short_id else "failed"
                result["canonical"] = direct.clean_url
                if short_id is not None:
                    targets[direct.clean_url] = direct
            except DirectMetadataInvalid:
                result["status"] = "passed" if short_id is None else "failed"
            except Exception as error:
                result.update(status="failed", error=type(error).__name__)
            result["elapsed_ms"] = round((time.monotonic() - started) * 1000)
            results.append(result)

        for direct in targets.values():
            result = {"phase": "metadata", "url": direct.clean_url}
            if (direct.provider is Provider.SPOTIFY and not (spotify_id and spotify_secret)) or (
                direct.provider is Provider.SOUNDCLOUD and not soundcloud_id
            ):
                results.append({**result, "status": "skipped", "reason": "missing credentials"})
                continue
            started = time.monotonic()
            try:
                track = await resolver.resolve(direct)
                result.update(
                    status="passed",
                    title=track.title,
                    artist=track.artist,
                    duration_seconds=track.duration_seconds,
                    artwork=track.artwork_url is not None,
                )
                if track.provider is Provider.BANDCAMP:
                    bandcamp = track
            except Exception as error:
                result.update(status="failed", error=type(error).__name__)
            result["elapsed_ms"] = round((time.monotonic() - started) * 1000)
            results.append(result)
            await asyncio.sleep(4)
    finally:
        await resolver.aclose()
    return results, bandcamp


def check_bandcamp_audio(track: Track) -> Result:
    result: Result = {"phase": "mp3", "url": track.url}
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        return {**result, "status": "skipped", "reason": "missing ffmpeg or ffprobe"}
    started = time.monotonic()
    try:
        with TemporaryDirectory(prefix="music-bot-live-") as directory:
            subprocess.run(
                [sys.executable, "-m", "music_bot.media.job", directory],
                input=track.model_dump_json().encode(),
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=True,
                timeout=450,
            )
            result.update(status="passed", bytes=(Path(directory) / "track.mp3").stat().st_size)
            probe = subprocess.run(
                [
                    "ffprobe",
                    "-v",
                    "error",
                    "-show_entries",
                    "stream=codec_type:stream_disposition=attached_pic:format_tags=title,artist",
                    "-of",
                    "json",
                    str(Path(directory) / "track.mp3"),
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                check=True,
                timeout=15,
            )
            media = json.loads(probe.stdout)
            result["cover"] = any(
                stream.get("disposition", {}).get("attached_pic") == 1
                for stream in media.get("streams", [])
            )
            tags = media.get("format", {}).get("tags", {})
            result["title_tag"] = tags.get("title") == track.title
            result["artist_tag"] = tags.get("artist") == track.artist
            if not result["title_tag"] or not result["artist_tag"]:
                result.update(status="failed", error="unexpected mp3 tags")
        result["temporary_directory_removed"] = not Path(directory).exists()
    except Exception as error:
        result.update(status="failed", error=type(error).__name__)
    result["elapsed_ms"] = round((time.monotonic() - started) * 1000)
    return result


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path, default=Path("tmp/live-sources.json"))
    parser.add_argument("--download-bandcamp", action="store_true")
    args = parser.parse_args()
    results, bandcamp = asyncio.run(check_sources())
    if args.download_bandcamp:
        results.append(
            check_bandcamp_audio(bandcamp)
            if bandcamp is not None
            else {
                "phase": "mp3",
                "status": "skipped",
                "reason": "missing Bandcamp metadata",
            }
        )
    summary = {
        status: sum(row["status"] == status for row in results)
        for status in ("passed", "failed", "skipped")
    }
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(
        json.dumps(
            {
                "checked_at": datetime.now(UTC).isoformat(),
                "python": sys.version.split()[0],
                "dependencies": {
                    name: version(name) for name in ("yt-dlp", "spotipy", "soundcloud-v2")
                },
                "summary": summary,
                "results": results,
            },
            ensure_ascii=True,
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    print(json.dumps(summary))
    if summary["failed"]:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
