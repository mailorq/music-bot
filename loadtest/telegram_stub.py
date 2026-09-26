import json
from collections import Counter
from time import time

from aiohttp import web

latest: dict[int, str] = {}
calls: Counter[str] = Counter()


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
        markup = form.get("reply_markup")
        if isinstance(markup, str):
            buttons = json.loads(markup).get("inline_keyboard", [])
            for row in buttons:
                for button in row:
                    data = button.get("callback_data", "")
                    if data.startswith("download:"):
                        latest[chat_id] = data
                        break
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
    data = latest.get(user_id)
    return web.json_response({"data": data}, status=200 if data is not None else 404)


async def health(_: web.Request) -> web.Response:
    return web.Response(text="ok")


async def stats(_: web.Request) -> web.Response:
    return web.json_response({"calls": dict(calls)})


app = web.Application(client_max_size=64 * 1024)
app.router.add_post("/bot{token}/{method}", api)
app.router.add_get("/latest/{user_id}", latest_callback)
app.router.add_get("/health", health)
app.router.add_get("/stats", stats)


if __name__ == "__main__":
    web.run_app(app, host="0.0.0.0", port=8081)
