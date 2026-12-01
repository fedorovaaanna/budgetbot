"""
HTTP-приёмник оплат с iPhone. Работает в том же процессе, что и бот.

POST /ingest/<token>  — оплата из автоматизации «Транзакция» (JSON или form)
GET  /health          — проверка, что сервер жив
"""

import logging

from aiogram import Bot
from aiohttp import web

from config import INGEST_ENABLED, INGEST_HOST, INGEST_PORT
from services.users import has_access
from services.autopay import get_user_by_token, ingest_payment, notify_user

log = logging.getLogger(__name__)

BOT_KEY = web.AppKey("bot", Bot)


async def read_ingest_payload(request: web.Request) -> dict:
    data = dict(request.query)
    if request.can_read_body:
        if request.content_type == "application/json":
            body = await request.json()
            if isinstance(body, dict):
                data.update(body)
        else:
            form = await request.post()
            data.update({key: str(value) for key, value in form.items()})
    return data


async def handle_ingest(request: web.Request):
    token = request.match_info.get("token", "")
    found = await get_user_by_token(token) if token else None
    if not found:
        return web.json_response({"ok": False, "error": "unknown_token"}, status=404)

    user_id, base_currency = found
    bot = request.app[BOT_KEY]

    try:
        payload = await read_ingest_payload(request)
    except ValueError:
        return web.json_response({"ok": False, "error": "bad_payload"}, status=400)

    if not await has_access(user_id):
        await notify_user(
            bot, user_id,
            "⛔ Оплата с iPhone пришла, но не записана: тестовый доступ закончился. Используйте /pay.",
        )
        return web.json_response({"ok": False, "error": "no_access"}, status=402)

    try:
        result = await ingest_payment(bot, user_id, base_currency, payload)
    except Exception:
        log.exception("Ошибка при обработке оплаты пользователя %s", user_id)
        return web.json_response({"ok": False, "error": "internal"}, status=500)

    return web.json_response(result)


async def handle_health(request: web.Request):
    return web.json_response({"ok": True})


def build_ingest_app(bot: Bot) -> web.Application:
    app = web.Application(client_max_size=16 * 1024)
    app[BOT_KEY] = bot
    app.router.add_post("/ingest/{token}", handle_ingest)
    app.router.add_get("/health", handle_health)
    return app


async def start_ingest_server(bot: Bot):
    if not INGEST_ENABLED:
        return None

    # access_log=None: в URL лежит секретный токен, не пишем его в логи
    runner = web.AppRunner(build_ingest_app(bot), access_log=None)
    await runner.setup()
    site = web.TCPSite(runner, INGEST_HOST, INGEST_PORT)
    await site.start()
    print(f"Ingest server on {INGEST_HOST}:{INGEST_PORT}")
    return runner
