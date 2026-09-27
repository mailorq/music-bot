import json
from collections import Counter, OrderedDict
from time import time

from aiohttp import web

latest: dict[int, dict[str, str]] = {}
latest_text: dict[int, str] = {}
last_reply: OrderedDict[int, str] = OrderedDict()
calls: Counter[str] = Counter()


def record_callbacks(chat_id: int, markup: str, message_text: str = "") -> None:
    buttons = json.loads(markup).get("inline_keyboard", [])
    for row in buttons:
        for button in row:
            data = button.get("callback_data", "")
            action = data.partition(":")[0]
            if action in {"view", "download"}:
                latest.setdefault(chat_id, {})[action] = data
                latest_text[chat_id] = message_text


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
    return web.json_response({"calls": dict(calls)})


async def reply(request: web.Request) -> web.Response:
    user_id = int(request.match_info["user_id"])
    text = last_reply.pop(user_id, None)
    return web.json_response({"text": text}, status=200 if text is not None else 404)


app = web.Application(client_max_size=64 * 1024)
app.router.add_post("/bot{token}/{method}", api)
app.router.add_get("/latest/{user_id}/{action}", latest_callback)
app.router.add_get("/health", health)
app.router.add_get("/stats", stats)
app.router.add_get("/reply/{user_id}", reply)


if __name__ == "__main__":
    web.run_app(app, host="0.0.0.0", port=8081)
