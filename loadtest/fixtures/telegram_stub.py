import json
from collections import Counter, OrderedDict
from time import time
from typing import Literal

from aiohttp import BodyPartReader, web
from pydantic import BaseModel, ConfigDict, Field, ValidationError

latest: OrderedDict[int, dict[str, str]] = OrderedDict()
latest_text: dict[int, str] = {}
last_reply: OrderedDict[int, str] = OrderedDict()
calls: Counter[str] = Counter()
audio_by_chat: OrderedDict[int, int] = OrderedDict()
audio_bytes = 0
accepted_audio_total = 0
accepted_formats: Counter[str] = Counter()


class AudioControl(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    mode: Literal["success", "retry", "server_error", "rejected", "malformed", "disconnect"]
    remaining: int = Field(default=1, ge=0, le=1000)


audio_control = AudioControl(mode="success", remaining=0)


async def send_audio(request: web.Request) -> web.Response:
    global audio_bytes, accepted_audio_total
    reader = await request.multipart()
    chat_id: int | None = None
    received = 0
    files = 0
    markup = ""
    part_format = ""
    formats = {"track.mp3": "audio/mpeg", "track.m4a": "audio/mp4", "track.flac": "audio/flac"}
    while part := await reader.next():
        if not isinstance(part, BodyPartReader):
            raise web.HTTPBadRequest()
        if part.name == "audio":
            part_format = part.filename or ""
            if formats.get(part.filename or "") != part.headers.get("Content-Type"):
                raise web.HTTPBadRequest()
            files += 1
            prefix = bytearray()
            while chunk := await part.read_chunk(64 * 1024):
                if len(prefix) < 16:
                    prefix.extend(chunk[: 16 - len(prefix)])
                received += len(chunk)
                if received > 50_000_000:
                    raise web.HTTPRequestEntityTooLarge(max_size=50_000_000, actual_size=received)
            valid_header = {
                "track.mp3": prefix.startswith(b"ID3")
                or (len(prefix) >= 2 and prefix[0] == 255 and prefix[1] & 224 == 224),
                "track.m4a": prefix[4:8] == b"ftyp",
                "track.flac": prefix.startswith(b"fLaC"),
            }[part.filename or ""]
            if not valid_header:
                raise web.HTTPBadRequest()
        elif part.name == "thumbnail":
            thumbnail = bytearray()
            while chunk := await part.read_chunk(4096):
                thumbnail.extend(chunk)
                if len(thumbnail) >= 200000:
                    raise web.HTTPBadRequest()
            if (
                not thumbnail.startswith(b"\xff\xd8\xff")
                or part.headers.get("Content-Type") != "image/jpeg"
            ):
                raise web.HTTPBadRequest()
        else:
            value = await part.read_chunk(1024)
            if not part.at_eof():
                raise web.HTTPBadRequest()
            if part.name == "chat_id":
                chat_id = int(value)
            elif part.name == "reply_markup":
                markup = value.decode()
    if chat_id is None or files != 1 or received == 0:
        raise web.HTTPBadRequest()
    audio_bytes += received
    mode = audio_control.mode if audio_control.remaining > 0 else "success"
    audio_control.remaining = max(0, audio_control.remaining - 1)
    if mode == "retry":
        return web.json_response({"ok": False, "parameters": {"retry_after": 1}}, status=429)
    if mode == "rejected":
        return web.json_response({"ok": False}, status=403)
    audio_by_chat[chat_id] = audio_by_chat.get(chat_id, 0) + 1
    accepted_audio_total += 1
    accepted_formats[part_format] += 1
    if len(audio_by_chat) > 4096:
        audio_by_chat.popitem(last=False)
    if mode == "server_error":
        return web.json_response({"ok": False}, status=503)
    if mode == "malformed":
        return web.Response(text="{", content_type="application/json")
    if mode == "disconnect":
        if request.transport is not None:
            request.transport.abort()
        return web.Response()
    if markup:
        record_callbacks(chat_id, markup)
    return web.json_response(
        {
            "ok": True,
            "result": {"audio": {"file_id": f"fixture-{chat_id}-{audio_by_chat[chat_id]}"}},
        }
    )


async def control(request: web.Request) -> web.Response:
    global audio_control
    if request.content_length is None or request.content_length > 4096:
        raise web.HTTPBadRequest()
    try:
        audio_control = AudioControl.model_validate_json(await request.read())
    except ValidationError as error:
        raise web.HTTPBadRequest() from error
    return web.json_response({"ok": True})


def record_callbacks(chat_id: int, markup: str, message_text: str = "") -> None:
    buttons = json.loads(markup).get("inline_keyboard", [])
    for row in buttons:
        for button in row:
            data = button.get("callback_data", "")
            action = data.partition(":")[0]
            if action in {"view", "download", "auto", "compact"}:
                latest.setdefault(chat_id, {})["download" if action == "auto" else action] = data
                latest_text[chat_id] = message_text
                latest.move_to_end(chat_id)
                if len(latest) > 4096:
                    oldest, _ = latest.popitem(last=False)
                    latest_text.pop(oldest, None)


def take_callback(user_id: int, action: str) -> str | None:
    callbacks = latest.get(user_id)
    if callbacks is None:
        return None
    data = callbacks.pop(action, None)
    if not callbacks:
        latest.pop(user_id, None)
        latest_text.pop(user_id, None)
    return data


async def api(request: web.Request) -> web.Response:
    method = request.match_info["method"]
    calls[method] += 1
    if method == "sendAudio":
        return await send_audio(request)
    if method == "setWebhook":
        return web.json_response({"ok": True, "result": True})
    if method == "answerCallbackQuery":
        return web.json_response({"ok": True, "result": True})
    if method == "sendMessage":
        form = await request.post()
        chat_id = int(str(form["chat_id"]))
        if not isinstance(form.get("reply_markup"), str):
            last_reply[chat_id] = str(form.get("text", ""))
            if len(last_reply) > 4096:
                last_reply.popitem(last=False)
        markup = form.get("reply_markup")
        if isinstance(markup, str):
            record_callbacks(chat_id, markup, str(form.get("text", "")))
        return web.json_response(
            {
                "ok": True,
                "result": {
                    "message_id": calls[method],
                    "date": int(time()),
                    "chat": {"id": chat_id, "type": "private"},
                    "text": str(form.get("text", "")),
                },
            }
        )
    return web.json_response({"ok": False, "description": "unsupported method"}, status=400)


async def latest_callback(request: web.Request) -> web.Response:
    user_id = int(request.match_info["user_id"])
    action = request.match_info["action"]
    message_text = latest_text.get(user_id, "")
    data = take_callback(user_id, action)
    return web.json_response(
        {"data": data, "text": message_text}, status=200 if data is not None else 404
    )


async def health(_: web.Request) -> web.Response:
    return web.Response(text="ok")


async def stats(_: web.Request) -> web.Response:
    return web.json_response(
        {
            "calls": dict(calls),
            "audio_by_chat": dict(audio_by_chat),
            "audio_bytes": audio_bytes,
            "accepted_audio_total": accepted_audio_total,
            "accepted_formats": dict(accepted_formats),
            "retained_callbacks": len(latest),
            "retained_replies": len(last_reply),
        }
    )


async def reply(request: web.Request) -> web.Response:
    user_id = int(request.match_info["user_id"])
    text = last_reply.pop(user_id, None)
    return web.json_response({"text": text}, status=200 if text is not None else 404)


app = web.Application(client_max_size=52 * 1024 * 1024)
app.router.add_post("/bot{token}/{method}", api)
app.router.add_get("/latest/{user_id}/{action}", latest_callback)
app.router.add_get("/health", health)
app.router.add_get("/stats", stats)
app.router.add_get("/reply/{user_id}", reply)
app.router.add_post("/control", control)


if __name__ == "__main__":
    web.run_app(app, host="0.0.0.0", port=8081)
