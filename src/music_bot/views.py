from html import escape

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from music_bot.models import Track


def search_results_view(tracks: list[Track], token: str) -> tuple[str, InlineKeyboardMarkup]:
    lines = ["найденные треки:"]
    buttons: list[list[InlineKeyboardButton]] = []
    for index, track in enumerate(tracks):
        title = escape(track.title[:80])
        artist = escape(track.artist[:80])
        source = track.provider.value.replace("_", " ")
        lines.append(f"{index + 1}. <b>{title}</b> - {artist} [{source}]")
        buttons.append(
            [
                InlineKeyboardButton(
                    text=f"{index + 1}. подробнее", callback_data=f"view:{token}:{index}"
                )
            ]
        )
    return "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=buttons)


def track_detail_view(track: Track, token: str, index: int) -> tuple[str, InlineKeyboardMarkup]:
    title = escape(track.title[:120])
    artist = escape(track.artist[:120])
    duration = (
        f"\nдлительность: {track.duration_seconds // 60}:{track.duration_seconds % 60:02d}"
        if track.duration_seconds is not None
        else ""
    )
    caption = f"<b>{title}</b>\n{artist}\nисточник: {track.provider.value}{duration}"
    if track.provider.value == "spotify":
        caption += "\nmp3 будет найден по названию на youtube"
    markup = InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="открыть трек", url=track.url)],
            [InlineKeyboardButton(text="скачать mp3", callback_data=f"download:{token}:{index}")],
        ]
    )
    return caption, markup
