import asyncio
from hmac import compare_digest

from aiogram import Bot, Dispatcher
from aiogram.types import Update
from aiohttp import web
from pydantic import ValidationError

BODY_LIMIT = 64 * 1024
_BODY_TIMEOUT_SECONDS = 5.0


class TelegramWebhook:
    def __init__(self, bot: Bot, dispatcher: Dispatcher, secret: str) -> None:
        self._bot = bot
        self._dispatcher = dispatcher
        self._secret = secret

    async def handle(self, request: web.Request) -> web.Response:
        supplied = request.headers.get("X-Telegram-Bot-Api-Secret-Token", "")
        if not supplied.isascii() or not compare_digest(supplied, self._secret):
            raise web.HTTPUnauthorized()
        if request.headers.get("Content-Encoding", "identity").strip().casefold() != "identity":
            raise web.HTTPUnsupportedMediaType()
        try:
            async with asyncio.timeout(_BODY_TIMEOUT_SECONDS):
                body = await request.read()
        except TimeoutError:
            raise web.HTTPRequestTimeout() from None
        try:
            update = Update.model_validate_json(body, context={"bot": self._bot})
        except ValidationError:
            raise web.HTTPBadRequest() from None
        await self._dispatcher.feed_update(self._bot, update)
        return web.json_response({})
