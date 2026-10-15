from html import escape

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from music_bot.models import Provider, Track

_PROVIDER_NAMES: dict[Provider, str] = {
    Provider.YOUTUBE_MUSIC: "YouTube Music",
    Provider.YOUTUBE: "YouTube",
    Provider.SPOTIFY: "Spotify",
    Provider.ITUNES: "Apple Music",
    Provider.SOUNDCLOUD: "SoundCloud",
    Provider.BANDCAMP: "Bandcamp",
}


def search_results_view(tracks: list[Track], token: str) -> tuple[str, InlineKeyboardMarkup]:
    lines = ["Search results:"]
    buttons: list[list[InlineKeyboardButton]] = []
    for index, track in enumerate(tracks):
        title = escape(track.title[:80])
        artist = escape(track.artist[:80])
        source = _PROVIDER_NAMES[track.provider]
        lines.append(f"{index + 1}. <b>{title}</b> - {artist} [{source}]")
        buttons.append(
            [
                InlineKeyboardButton(text=f"{index + 1}. Open track", url=track.url),
                InlineKeyboardButton(
                    text="Download MP3", callback_data=f"download:{token}:{index}"
                ),
            ]
        )
    return "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=buttons)


def track_detail_view(track: Track, token: str, index: int) -> tuple[str, InlineKeyboardMarkup]:
    title = escape(track.title[:120])
    artist = escape(track.artist[:120])
    duration = f"\nDuration: {track.duration_seconds // 60}:{track.duration_seconds % 60:02d}"
    caption = f"<b>{title}</b>\n{artist}\nSource: {_PROVIDER_NAMES[track.provider]}{duration}"
    if track.provider.value in {"spotify", "itunes"}:
        caption += "\nAudio will be matched on YouTube."
    markup = InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="Open track", url=track.url)],
            [InlineKeyboardButton(text="Download MP3", callback_data=f"download:{token}:{index}")],
        ]
    )
    return caption, markup
