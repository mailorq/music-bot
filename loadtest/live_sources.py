import argparse
import asyncio
import json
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
from music_bot.catalog.providers import (
    BandcampAdapter,
    SearchBackend,
    YoutubeSearchProvider,
    iTunesSearchAdapter,
)
from music_bot.catalog.sdk.protocol import SDKName
from music_bot.catalog.sdk.provider import SDKProvider
from music_bot.catalog.url_parser import (
    InvalidTrackUrl,
    UnsupportedTrackResource,
    parse_direct_track_url,
)
from music_bot.catalog.url_resolver import SoundcloudShortResolver, SpotifyShortResolver
from music_bot.config import Settings
from music_bot.media.contracts import MediaOptions, MediaRequest, OutputMode, read_prepared
from music_bot.models import Provider, Track
from music_bot.runtime.processes import _child_environment, run_python_sync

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
            "https://m.soundcloud.com/k92label/noah-tauber-first-light-k92-u100?si=share",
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


async def check_sources() -> tuple[list[Result], dict[str, Track]]:
    results: list[Result] = []
    for url in _REJECTED:
        try:
            parse_direct_track_url(url)
        except InvalidTrackUrl, UnsupportedTrackResource:
            results.append({"phase": "boundary", "url": url, "status": "passed"})
        else:
            results.append({"phase": "boundary", "url": url, "status": "failed"})

    settings = Settings(bot_token="123456:testtoken")
    spotify_id, spotify_secret = settings.spotify_client_id, settings.spotify_client_secret
    soundcloud_id = settings.soundcloud_client_id
    resolver = DirectResolver(
        SDKProvider(Provider.SPOTIFY, spotify_id, spotify_secret)
        if spotify_id and spotify_secret
        else None,
        SDKProvider(Provider.SOUNDCLOUD, soundcloud_id) if soundcloud_id else None,
    )
    targets = {}
    tracks: dict[str, Track] = {}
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
                tracks[track.url] = track
            except Exception as error:
                result.update(status="failed", error=type(error).__name__)
            result["elapsed_ms"] = round((time.monotonic() - started) * 1000)
            results.append(result)
            await asyncio.sleep(4)
    finally:
        await resolver.aclose()
    return results, tracks


def check_audio(track: Track, options: MediaOptions | None = None) -> Result:
    options = options or MediaOptions(mode=OutputMode.AUTO, policy_version=1)
    result: Result = {"phase": "media", "url": track.url, "provider": track.provider.value}
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        return {**result, "status": "skipped", "reason": "missing ffmpeg or ffprobe"}
    started = time.monotonic()
    temporary_path: Path | None = None
    try:
        with TemporaryDirectory(prefix="music-bot-live-") as directory:
            temporary_path = Path(directory)
            run_python_sync(
                "music_bot.media.job",
                MediaRequest(track=track, options=options).model_dump_json().encode(),
                timeout=450,
                arguments=(directory,),
            )
            prepared = read_prepared(Path(directory))
            if prepared.mode is not options.mode or (
                prepared.format.value == "flac" and not options.flac_enabled
            ):
                raise ValueError("unexpected media profile")
            result.update(
                bytes=prepared.size_bytes,
                format=prepared.format.value,
                processing=prepared.processing,
                reason=prepared.reason,
            )
            probe = subprocess.run(
                [
                    "ffprobe",
                    "-v",
                    "error",
                    "-protocol_whitelist",
                    "file,pipe",
                    "-show_entries",
                    "stream=codec_type,codec_name,sample_rate,channels,bits_per_raw_sample,bits_per_sample:stream_disposition=attached_pic:format=duration:format_tags",
                    "-of",
                    "json",
                    str(Path(directory) / prepared.filename),
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                check=True,
                timeout=15,
                env=_child_environment(),
            )
            media = json.loads(probe.stdout)
            audio = [s for s in media.get("streams", []) if s.get("codec_type") == "audio"]
            duration = float(media.get("format", {}).get("duration", 0))
            margin = 2 * {"mp3": 1152, "aac": 1024}.get(prepared.codec, 0) / prepared.sample_rate
            if (
                len(audio) != 1
                or audio[0].get("codec_name") != prepared.codec
                or not 30 <= duration <= 1200 + margin
                or abs(duration - prepared.duration_seconds) > 0.3
                or abs(duration - track.duration_seconds) > max(5, track.duration_seconds * 0.02)
                or int(audio[0].get("sample_rate", 0)) != prepared.sample_rate
                or int(audio[0].get("channels", 0)) != prepared.channels
                or (
                    prepared.bit_depth is not None
                    and int(
                        audio[0].get("bits_per_raw_sample", 0) or audio[0].get("bits_per_sample", 0)
                    )
                    != prepared.bit_depth
                )
            ):
                raise ValueError("unexpected audio format or duration")
            result["duration_seconds"] = round(duration)
            result["artwork_expected"] = track.artwork_url is not None
            result["cover"] = any(
                stream.get("disposition", {}).get("attached_pic") == 1
                for stream in media.get("streams", [])
            )
            tags = media.get("format", {}).get("tags", {})
            tags = {key.casefold(): value for key, value in tags.items()}
            result["title_tag"] = tags.get("title") == track.title
            credits = track.metadata.artists if track.metadata else ()
            result["artist_tag"] = tags.get("artist") == (
                "; ".join(credits) if credits else track.artist
            )
            expected = {"source_url": track.url}
            if track.isrc:
                expected["isrc"] = track.isrc
            if track.metadata:
                if track.metadata.album:
                    expected["album"] = track.metadata.album
                if track.metadata.release_date:
                    expected["release_date"] = track.metadata.release_date
            folded_tags = {key.casefold(): value for key, value in tags.items()}
            result["catalog_tags"] = all(
                folded_tags.get(key) == value for key, value in expected.items()
            )
            if not result["title_tag"] or not result["artist_tag"] or not result["catalog_tags"]:
                raise ValueError("unexpected media tags")
            result["status"] = "passed"
    except Exception as error:
        result.update(status="failed", error=type(error).__name__)
        if isinstance(error, subprocess.CalledProcessError):
            result["exit_code"] = error.returncode
    finally:
        if temporary_path is not None:
            result["temporary_directory_removed"] = not temporary_path.exists()
    result["elapsed_ms"] = round((time.monotonic() - started) * 1000)
    return result


async def check_catalogs() -> list[Result]:
    settings = Settings(bot_token="123456:testtoken")
    results: list[Result] = []
    providers: list[SearchBackend] = [
        SDKProvider(Provider.YOUTUBE_MUSIC),
        iTunesSearchAdapter(),
        BandcampAdapter(),
        YoutubeSearchProvider(),
    ]
    credentials: tuple[tuple[SDKName, SecretStr | None, SecretStr | None], ...] = (
        (Provider.SPOTIFY, settings.spotify_client_id, settings.spotify_client_secret),
        (Provider.SOUNDCLOUD, settings.soundcloud_client_id, None),
    )
    for name, client_id, secret in credentials:
        if client_id is not None and (name is not Provider.SPOTIFY or secret is not None):
            providers.append(SDKProvider(name, client_id, secret))
        else:
            results.append(
                {
                    "phase": "search",
                    "provider": name.value,
                    "status": "skipped",
                    "reason": "missing credentials",
                }
            )
    for provider in providers:
        query = (
            "Kevin MacLeod Wholesome"
            if provider.name is Provider.BANDCAMP
            else "Rick Astley Never Gonna Give You Up"
        )
        result: Result = {"phase": "search", "provider": provider.name.value, "query": query}
        started = time.monotonic()
        try:
            if isinstance(provider, SDKProvider):
                await provider.warmup()
            tracks = await provider.asearch(query, 3)
            result.update(status="passed" if tracks else "failed", count=len(tracks))
            if tracks:
                result.update(
                    title=tracks[0].title,
                    artist=tracks[0].artist,
                    provider_id=tracks[0].provider_id,
                    url=tracks[0].url,
                    duration_seconds=tracks[0].duration_seconds,
                    direct=tracks[0].direct,
                )
        except Exception as error:
            result.update(status="failed", error=type(error).__name__)
        finally:
            if isinstance(provider, SDKProvider):
                await provider.aclose()
        result["elapsed_ms"] = round((time.monotonic() - started) * 1000)
        results.append(result)
        await asyncio.sleep(4)
    return results


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path, default=Path("tmp/live-sources.json"))
    parser.add_argument("--download-bandcamp", action="store_true")
    parser.add_argument("--catalog-search", action="store_true")
    parser.add_argument("--legacy-mp3", action="store_true")
    parser.add_argument("--flac-enabled", action="store_true")
    parser.add_argument("--require-complete", action="store_true")
    parser.add_argument(
        "--download-providers",
        nargs="*",
        choices=[provider.value for provider in Provider],
        default=[],
    )
    args = parser.parse_args()
    results, tracks = asyncio.run(check_sources())
    if args.catalog_search:
        results.extend(asyncio.run(check_catalogs()))
    downloads = set(args.download_providers) | ({"bandcamp"} if args.download_bandcamp else set())
    options = (
        MediaOptions()
        if args.legacy_mp3
        else MediaOptions(mode=OutputMode.AUTO, policy_version=1, flac_enabled=args.flac_enabled)
    )
    for provider in sorted(downloads):
        selected = [track for track in tracks.values() if track.provider is Provider(provider)]
        if selected:
            results.extend(check_audio(track, options) for track in selected)
        else:
            results.append(
                {
                    "phase": "media",
                    "status": "skipped",
                    "provider": provider,
                    "reason": "missing metadata",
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
    if summary["failed"] or (args.require_complete and summary["skipped"]):
        raise SystemExit(1)


if __name__ == "__main__":
    main()
