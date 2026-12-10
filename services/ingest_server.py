"""
HTTP-приёмник оплат с iPhone. Работает в том же процессе, что и бот.

POST /ingest   — оплата из автоматизации «Транзакция» (JSON или form),
                 ключ пользователя в заголовке «Authorization: Bearer <ключ>»
GET  /health   — проверка, что сервер жив

Ключ передаётся в заголовке, а не в URL, чтобы он не оседал в логах nginx.
"""

import json
import logging
import time
from collections import defaultdict, deque
from functools import partial

from aiogram import Bot
from aiohttp import web

from config import INGEST_ENABLED, INGEST_HOST, INGEST_PORT
from utils import today_str
from services.users import has_access
from services.autopay import get_user_by_token, ingest_payment, notify_user

log = logging.getLogger(__name__)

BOT_KEY = web.AppKey("bot", Bot)

# Лимиты на одного пользователя: защищают от флуда при утечке ключа
# (сообщения в Telegram, лимиты бота на отправку, размер БД)
HOURLY_LIMIT = 30
DAILY_LIMIT = 200


class RateLimiter:
    def __init__(self, hourly: int, daily: int):
        self.hourly = hourly
        self.daily = daily
        self._hits: defaultdict[int, deque] = defaultdict(deque)

    def allow(self, key: int) -> bool:
        now = time.monotonic()
        hits = self._hits[key]
        while hits and now - hits[0] > 86400:
            hits.popleft()

        last_hour = sum(1 for t in hits if now - t <= 3600)
        if last_hour >= self.hourly or len(hits) >= self.daily:
            return False

        hits.append(now)
        return True


rate_limiter = RateLimiter(HOURLY_LIMIT, DAILY_LIMIT)
_no_access_notified: dict[int, str] = {}


def _reject_constant(value):
    raise ValueError(f"Недопустимое число: {value}")


def extract_token(request: web.Request) -> str:
    header = request.headers.get("Authorization", "")
    scheme, _, token = header.partition(" ")
    if scheme.lower() != "bearer":
        return ""
    return token.strip()


STRING_FIELDS = {"sms", "text", "sender", "merchant", "name", "card"}


def _validate_payload(data: dict) -> dict:
    for field in STRING_FIELDS:
        if field in data and data[field] is not None and not isinstance(data[field], str):
            raise ValueError(f"Invalid field type: {field}")

    if "amount" in data and data["amount"] is not None:
        val = data["amount"]
        if isinstance(val, bool) or not isinstance(val, (str, int, float)):
            raise ValueError("Invalid field type: amount")

    return data


async def read_ingest_payload(request: web.Request) -> dict:
    if not request.can_read_body:
        return {}

    if request.content_type == "application/json":
        # parse_constant отбрасывает Infinity/NaN, которые json.loads иначе пропускает
        body = await request.json(loads=partial(json.loads, parse_constant=_reject_constant))
        if not isinstance(body, dict):
            raise ValueError("JSON object expected")
        return _validate_payload(body)

    form = await request.post()
    data = {}
    for key, value in form.items():
        if not isinstance(value, str):
            raise ValueError("Invalid form field")
        data[key] = value
    return _validate_payload(data)


async def handle_ingest(request: web.Request):
    token = extract_token(request)
    found = await get_user_by_token(token) if token else None
    if not found:
        return web.json_response({"ok": False, "error": "unauthorized"}, status=401)

    user_id, base_currency = found
    bot = request.app[BOT_KEY]

    if not rate_limiter.allow(user_id):
        return web.json_response({"ok": False, "error": "rate_limited"}, status=429)

    try:
        payload = await read_ingest_payload(request)
    except ValueError:
        return web.json_response({"ok": False, "error": "bad_payload"}, status=400)

    if not await has_access(user_id):
        if _no_access_notified.get(user_id) != today_str():
            _no_access_notified[user_id] = today_str()
            await notify_user(
                bot, user_id,
                "⛔ Оплаты с iPhone приходят, но не записываются: тестовый доступ закончился. Используйте /pay.",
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
    app.router.add_post("/ingest", handle_ingest)
    app.router.add_get("/health", handle_health)
    return app


async def start_ingest_server(bot: Bot):
    """Запускает приёмник. Если не получилось (например, порт занят) — бот работает без него."""
    if not INGEST_ENABLED:
        return None

    runner = web.AppRunner(build_ingest_app(bot), access_log=None)
    await runner.setup()
    try:
        site = web.TCPSite(runner, INGEST_HOST, INGEST_PORT)
        await site.start()
    except OSError:
        log.exception("Не удалось запустить приёмник оплат на %s:%s — бот работает без него", INGEST_HOST, INGEST_PORT)
        await runner.cleanup()
        return None

    print(f"Ingest server on {INGEST_HOST}:{INGEST_PORT}")
    return runner
