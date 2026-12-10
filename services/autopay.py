"""
Автоучёт оплат Apple Pay.

iPhone: «Команды» → автоматизация «Транзакция» → POST /ingest с полями
amount, merchant, card. Оплата сразу записывается в личный бюджет.
Если продавец незнакомый — бот спрашивает категорию кнопками и запоминает
ответ, чтобы в следующий раз поставить категорию сам.

Жизненный цикл записи auto_payments (поле status):

    new ──► need_amount ──(ответ числом)──► new
     │
     └──► finalizing ──► pending_category ──(кнопка)──► recorded
                     └─► recorded
    pending_category / recorded / need_amount ──(«Не учитывать»)──► ignored

Каждый переход «захватывается» условным UPDATE (claim_status), поэтому
двойное нажатие кнопки или два быстрых ответа не дают двойной записи.
"""

import asyncio
import logging
import secrets
from collections import defaultdict
from datetime import datetime, timedelta

import aiosqlite
from aiogram import Bot
from aiogram.types import LinkPreviewOptions

from config import DB_PATH, DEFAULT_BASE_CURRENCY
from utils import now_local, money, cutoff_year_month
from autopay_parser import (
    parse_wallet_amount,
    parse_bank_sms,
    normalize_merchant,
    merchant_contains,
    sanitize_text,
)
from services.categories import get_categories
from services.transactions import (
    insert_personal_transaction,
    set_personal_transaction_category,
    set_personal_transaction_amount,
    delete_personal_transaction,
)
from services.users import get_telegram_id_by_user_id
from services.autopay_ui import (
    format_auto_line,
    need_amount_text,
    pending_category_text,
    recorded_text,
    category_keyboard,
    change_keyboard,
    need_amount_keyboard,
)

log = logging.getLogger(__name__)

DUPLICATE_WINDOW_SECONDS = 120
CROSS_SOURCE_DUPLICATE_WINDOW_SECONDS = 180
STUCK_AFTER_SECONDS = 120
NO_PREVIEW = LinkPreviewOptions(is_disabled=True)

AP_COLUMNS = (
    "id, user_id, merchant_raw, merchant_key, card, amount_raw, amount, "
    "currency, type, status, transaction_id, message_id, origin, created_at"
)

AP_UPDATABLE = {"amount", "currency", "status", "transaction_id", "message_id"}

# Бот работает в одном процессе: этого достаточно, чтобы проверка дублей
# и вставка для одного пользователя шли строго по очереди
_user_locks: defaultdict[int, asyncio.Lock] = defaultdict(asyncio.Lock)


# --- настройки и токен -------------------------------------------------------

async def get_autopay_settings(user_id: int):
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(
            "SELECT token, base_currency FROM autopay_settings WHERE user_id = ?",
            (user_id,),
        )
        return await cur.fetchone()


async def ensure_autopay_settings(user_id: int, regenerate: bool = False):
    if not regenerate:
        row = await get_autopay_settings(user_id)
        if row:
            return row

    token = secrets.token_urlsafe(24)
    async with aiosqlite.connect(DB_PATH) as db:
        if regenerate:
            await db.execute("""
            INSERT INTO autopay_settings (user_id, token, base_currency, created_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(user_id) DO UPDATE SET token = excluded.token
            """, (user_id, token, DEFAULT_BASE_CURRENCY, now_local().isoformat()))
        else:
            await db.execute("""
            INSERT OR IGNORE INTO autopay_settings (user_id, token, base_currency, created_at)
            VALUES (?, ?, ?, ?)
            """, (user_id, token, DEFAULT_BASE_CURRENCY, now_local().isoformat()))
        await db.commit()

    return await get_autopay_settings(user_id)


async def set_base_currency(user_id: int, currency: str):
    await ensure_autopay_settings(user_id)
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("UPDATE autopay_settings SET base_currency = ? WHERE user_id = ?", (currency, user_id))
        await db.commit()


async def get_user_by_token(token: str):
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(
            "SELECT user_id, base_currency FROM autopay_settings WHERE token = ?",
            (token,),
        )
        return await cur.fetchone()


# --- записи auto_payments ----------------------------------------------------

async def _fetch_one(query: str, params: tuple):
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute(query, params)
        row = await cur.fetchone()
        return dict(row) if row else None


async def _fetch_all(query: str, params: tuple):
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute(query, params)
        return [dict(r) for r in await cur.fetchall()]


async def get_auto_payment(user_id: int, auto_id: int):
    return await _fetch_one(
        f"SELECT {AP_COLUMNS} FROM auto_payments WHERE id = ? AND user_id = ?",
        (auto_id, user_id),
    )


async def get_auto_payment_by_message(user_id: int, message_id: int):
    return await _fetch_one(
        f"SELECT {AP_COLUMNS} FROM auto_payments WHERE user_id = ? AND message_id = ?",
        (user_id, message_id),
    )


async def get_latest_need_amount(user_id: int):
    since = (now_local() - timedelta(days=2)).isoformat()
    return await _fetch_one(f"""
        SELECT {AP_COLUMNS} FROM auto_payments
        WHERE user_id = ? AND status = 'need_amount' AND created_at >= ?
        ORDER BY id DESC LIMIT 1
    """, (user_id, since))


async def get_unresolved_payments(user_id: int, limit: int = 10):
    """Ждут ответа пользователя, плюс записи, застрявшие из-за ошибки посреди обработки."""
    stuck_before = (now_local() - timedelta(seconds=STUCK_AFTER_SECONDS)).isoformat()
    return await _fetch_all(f"""
        SELECT {AP_COLUMNS} FROM auto_payments
        WHERE user_id = ?
          AND (
            status IN ('pending_category', 'need_amount')
            OR (status IN ('new', 'finalizing') AND created_at < ?)
          )
        ORDER BY id DESC LIMIT ?
    """, (user_id, stuck_before, limit))


async def update_auto_payment(auto_id: int, **fields):
    unknown = set(fields) - AP_UPDATABLE
    if unknown:
        raise ValueError(f"Нельзя обновить поля: {unknown}")
    if not fields:
        return

    assignments = ", ".join(f"{key} = ?" for key in fields)
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            f"UPDATE auto_payments SET {assignments} WHERE id = ?",
            (*fields.values(), auto_id),
        )
        await db.commit()


async def claim_status(auto_id: int, from_statuses: tuple, to_status: str, require_transaction: bool = False) -> bool:
    """Атомарно переводит запись в новый статус. False — её уже обработал кто-то другой."""
    placeholders = ", ".join("?" for _ in from_statuses)
    extra = " AND transaction_id IS NOT NULL" if require_transaction else ""
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(
            f"UPDATE auto_payments SET status = ? WHERE id = ? AND status IN ({placeholders}){extra}",
            (to_status, auto_id, *from_statuses),
        )
        await db.commit()
        return cur.rowcount == 1


# --- категории и запомненные продавцы ----------------------------------------

async def find_merchant_rule(user_id: int, merchant_key: str, type_: str):
    """Запомненная категория: точное совпадение или более общий ключ ("spar" для "spar express")."""
    if not merchant_key:
        return None

    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute("""
        SELECT c.id, c.name
        FROM merchant_rules r
        JOIN categories c ON c.id = r.category_id AND c.user_id = r.user_id
        WHERE r.user_id = ?
          AND c.is_active = 1
          AND c.type = ?
          AND (
            r.merchant_key = ?
            OR substr(?, 1, length(r.merchant_key) + 1) = r.merchant_key || ' '
          )
        ORDER BY length(r.merchant_key) DESC
        LIMIT 1
        """, (user_id, type_, merchant_key, merchant_key))
        return await cur.fetchone()


async def upsert_merchant_rule(user_id: int, merchant_key: str, category_id: int):
    now = now_local().isoformat()
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("""
        INSERT INTO merchant_rules (user_id, merchant_key, category_id, created_at, updated_at)
        VALUES (?, ?, ?, ?, ?)
        ON CONFLICT(user_id, merchant_key)
        DO UPDATE SET category_id = excluded.category_id, updated_at = excluded.updated_at
        """, (user_id, merchant_key, category_id, now, now))
        await db.commit()


async def detect_auto_category(user_id: int, type_: str, merchant_raw: str, merchant_key: str):
    rule = await find_merchant_rule(user_id, merchant_key, type_)
    if rule:
        return rule[0], rule[1]

    for cid, _, name, aliases, _ in await get_categories(user_id, type_):
        variants = [name] + [a.strip() for a in (aliases or "").split(",") if a.strip()]
        if any(merchant_contains(merchant_raw, v) for v in variants):
            return cid, name

    return None, "иное"


async def get_active_category_name(user_id: int, category_id: int, type_: str):
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute("""
        SELECT name FROM categories
        WHERE id = ? AND user_id = ? AND is_active = 1 AND type = ?
        """, (category_id, user_id, type_))
        row = await cur.fetchone()
        return row[0] if row else None


# --- сообщения пользователю --------------------------------------------------

async def notify_user(bot: Bot, user_id: int, text: str, reply_markup=None, silent: bool = False):
    telegram_id = await get_telegram_id_by_user_id(user_id)
    if not telegram_id:
        return None
    try:
        msg = await bot.send_message(
            telegram_id,
            text,
            reply_markup=reply_markup,
            disable_notification=silent,
            link_preview_options=NO_PREVIEW,
        )
        return msg.message_id
    except Exception:
        log.exception("Не удалось отправить сообщение пользователю %s", user_id)
        return None


async def edit_auto_message(bot: Bot, user_id: int, ap: dict, text: str, reply_markup=None):
    if not ap.get("message_id"):
        return
    telegram_id = await get_telegram_id_by_user_id(user_id)
    if not telegram_id:
        return
    try:
        await bot.edit_message_text(
            text=text,
            chat_id=telegram_id,
            message_id=ap["message_id"],
            reply_markup=reply_markup,
            link_preview_options=NO_PREVIEW,
        )
    except Exception:
        log.debug("Не удалось отредактировать сообщение %s", ap["message_id"], exc_info=True)


# --- основной поток ----------------------------------------------------------

def booking_time(ap: dict) -> datetime:
    """
    Оплата записывается временем покупки, а не временем ответа пользователя.
    Исключение — месяц покупки уже свёрнут в итоги: тогда пишем текущим временем.
    """
    created = datetime.fromisoformat(ap["created_at"])
    if (created.year, created.month) < cutoff_year_month():
        return now_local()
    return created


def _merchants_match(wallet_key: str, sms_key: str) -> bool:
    if not wallet_key or not sms_key:
        return True
    return wallet_key == sms_key or wallet_key in sms_key or sms_key in wallet_key


def _extract_ingest_data(payload: dict, base_currency: str) -> tuple[str, dict | None]:
    """Разбирает входящий payload (SMS или Apple Pay). Возвращает (статус, данные)."""
    if "sms" in payload or ("text" in payload and not payload.get("amount")):
        sms_raw = payload.get("sms") if "sms" in payload else payload.get("text")
        sms_text = sms_raw if isinstance(sms_raw, str) else ""
        sender = payload.get("sender") if isinstance(payload.get("sender"), str) else ""
        parsed = parse_bank_sms(sms_text, sender=sender)
        if parsed is None:
            return "ignored_sms", None

        return "ok", {
            "origin": "sms",
            "merchant_raw": parsed["merchant_raw"],
            "merchant_key": parsed["merchant_key"],
            "card": parsed["card"],
            "amount_raw": parsed["amount_raw"],
            "amount": parsed["amount"],
            "currency": parsed["currency"] or base_currency,
            "type": "expense",
        }

    merchant_raw = sanitize_text(payload.get("merchant") or payload.get("name"), 200)
    card = sanitize_text(payload.get("card"), 100)
    amount_raw = sanitize_text(payload.get("amount"), 64)
    if not amount_raw and not merchant_raw and not card:
        return "ignored_empty", None

    amount, currency, is_negative = parse_wallet_amount(amount_raw)
    return "ok", {
        "origin": "wallet",
        "merchant_raw": merchant_raw,
        "merchant_key": normalize_merchant(merchant_raw),
        "card": card,
        "amount_raw": amount_raw,
        "amount": amount,
        "currency": currency or base_currency,
        "type": "income" if is_negative else "expense",
    }


async def _find_cross_duplicate(
    db, user_id: int, origin: str, type_: str, currency: str, amount: float, since_iso: str
):
    cur = await db.execute("""
    SELECT id FROM auto_payments
    WHERE user_id = ? AND origin != ? AND type = ? AND currency = ?
      AND amount IS NOT NULL AND ABS(amount - ?) < 0.005
      AND status != 'ignored' AND created_at >= ?
    LIMIT 1
    """, (user_id, origin, type_, currency, amount, since_iso))
    return await cur.fetchone()


async def ingest_payment(bot: Bot, user_id: int, base_currency: str, payload: dict) -> dict:
    extract_status, data = _extract_ingest_data(payload, base_currency)
    if data is None:
        return {"ok": True, "status": extract_status}

    origin = data["origin"]
    merchant_raw = data["merchant_raw"]
    merchant_key = data["merchant_key"]
    card = data["card"]
    amount_raw = data["amount_raw"]
    amount = data["amount"]
    currency = data["currency"]
    type_ = data["type"]

    merged_ap = None
    auto_id = None

    async with _user_locks[user_id]:
        async with aiosqlite.connect(DB_PATH) as db:
            now = now_local()
            # Автоматизация иногда срабатывает дважды на одну оплату.
            # Без суммы дубли не ловим: так можно потерять две разные покупки в одном магазине.
            if amount_raw:
                since = (now - timedelta(seconds=DUPLICATE_WINDOW_SECONDS)).isoformat()
                cur = await db.execute("""
                SELECT id FROM auto_payments
                WHERE user_id = ? AND origin = ? AND merchant_key = ? AND card = ? AND amount_raw = ? AND created_at >= ?
                LIMIT 1
                """, (user_id, origin, merchant_key, card, amount_raw, since))
                duplicate = await cur.fetchone()
                if duplicate:
                    return {"ok": True, "status": "duplicate", "id": duplicate[0]}

            # Кросс-источниковый дубль между Apple Pay и SMS
            if amount is not None:
                cross_since = (now - timedelta(seconds=CROSS_SOURCE_DUPLICATE_WINDOW_SECONDS)).isoformat()
                cross_dup = await _find_cross_duplicate(
                    db, user_id, origin, type_, currency, amount, cross_since
                )
                if cross_dup:
                    return {"ok": True, "status": "duplicate", "id": cross_dup[0]}

            # Если Apple Pay пришёл без суммы (need_amount), а следом пришла SMS с суммой —
            # атомарно захватываем запись прямо под блокировкой
            if origin == "sms" and amount is not None and currency == base_currency:
                merge_since = (now - timedelta(seconds=DUPLICATE_WINDOW_SECONDS)).isoformat()
                db.row_factory = aiosqlite.Row
                cur = await db.execute(f"""
                SELECT {AP_COLUMNS} FROM auto_payments
                WHERE user_id = ? AND origin = 'wallet' AND status = 'need_amount'
                  AND amount IS NULL AND created_at >= ?
                ORDER BY id DESC LIMIT 1
                """, (user_id, merge_since))
                wallet_row = await cur.fetchone()
                if wallet_row:
                    wallet_ap = dict(wallet_row)
                    if _merchants_match(wallet_ap["merchant_key"], merchant_key):
                        upd = await db.execute("""
                        UPDATE auto_payments
                        SET amount = ?, currency = ?, status = 'new',
                            merchant_raw = COALESCE(NULLIF(merchant_raw, ''), ?),
                            merchant_key = COALESCE(NULLIF(merchant_key, ''), ?),
                            card = COALESCE(NULLIF(card, ''), ?)
                        WHERE id = ? AND status = 'need_amount'
                        """, (amount, base_currency, merchant_raw, merchant_key, card, wallet_ap["id"]))
                        if upd.rowcount == 1:
                            await db.commit()
                            wallet_ap["amount"] = amount
                            wallet_ap["currency"] = base_currency
                            if not wallet_ap["merchant_raw"]:
                                wallet_ap["merchant_raw"] = merchant_raw
                                wallet_ap["merchant_key"] = merchant_key
                            if not wallet_ap["card"]:
                                wallet_ap["card"] = card
                            merged_ap = wallet_ap

            if merged_ap is None:
                cur = await db.execute("""
                INSERT INTO auto_payments (
                    user_id, merchant_raw, merchant_key, card, amount_raw,
                    amount, currency, type, status, origin, created_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'new', ?, ?)
                """, (
                    user_id, merchant_raw, merchant_key, card, amount_raw,
                    amount, currency, type_, origin, now.isoformat(),
                ))
                auto_id = cur.lastrowid
                await db.commit()

    if merged_ap is not None:
        await edit_auto_message(
            bot, user_id, merged_ap,
            f"💳 {format_auto_line(merged_ap)}\n✅ Сумма: {money(amount)} {base_currency}",
        )
        await finalize_auto_payment(bot, user_id, merged_ap["id"])
        return {"ok": True, "status": "merged_amount", "id": merged_ap["id"]}

    return await process_new_payment(bot, user_id, auto_id, base_currency)


async def process_new_payment(bot: Bot, user_id: int, auto_id: int, base_currency: str) -> dict:
    ap = await get_auto_payment(user_id, auto_id)

    if ap["amount"] is None or ap["currency"] != base_currency:
        if not await claim_status(auto_id, ("new",), "need_amount"):
            return {"ok": True, "status": "busy", "id": auto_id}
        message_id = await notify_user(
            bot, user_id, need_amount_text(ap, base_currency), need_amount_keyboard(auto_id)
        )
        if message_id:
            await update_auto_payment(auto_id, message_id=message_id)
        return {"ok": True, "status": "need_amount", "id": auto_id}

    return await finalize_auto_payment(bot, user_id, auto_id)


async def finalize_auto_payment(bot: Bot, user_id: int, auto_id: int) -> dict:
    """Записывает оплату с известной суммой в личный бюджет и сообщает пользователю."""
    if not await claim_status(auto_id, ("new",), "finalizing"):
        return {"ok": True, "status": "busy", "id": auto_id}

    ap = await get_auto_payment(user_id, auto_id)
    try:
        category_id, category_name = await detect_auto_category(
            user_id, ap["type"], ap["merchant_raw"], ap["merchant_key"]
        )
        comment = ap["merchant_raw"] or ""
        if ap["card"]:
            comment = f"{comment} ({ap['card']})".strip()

        transaction_id = await insert_personal_transaction(
            user_id, category_id, category_name, ap["amount"], ap["type"], comment,
            is_extra=0, source="auto", created_at=booking_time(ap),
        )
    except Exception:
        await update_auto_payment(auto_id, status="new")
        raise

    await update_auto_payment(auto_id, transaction_id=transaction_id)

    if category_id:
        status = "recorded"
        text = recorded_text(ap, category_name)
        markup = change_keyboard(auto_id)
        silent = True
    else:
        status = "pending_category"
        text = pending_category_text(ap)
        markup = await category_keyboard(user_id, auto_id, ap["type"])
        silent = False

    message_id = await notify_user(bot, user_id, text, markup, silent)
    await update_auto_payment(auto_id, status=status, message_id=message_id)
    return {"ok": True, "status": status, "id": auto_id, "category": category_name}


async def recover_stuck_payment(bot: Bot, user_id: int, ap: dict, base_currency: str):
    """Дообрабатывает запись, застрявшую в new/finalizing после ошибки."""
    if ap["status"] == "finalizing" and ap["transaction_id"]:
        if await claim_status(ap["id"], ("finalizing",), "pending_category"):
            message_id = await notify_user(
                bot, user_id, pending_category_text(ap),
                await category_keyboard(user_id, ap["id"], ap["type"]),
            )
            await update_auto_payment(ap["id"], message_id=message_id)
        return

    if ap["status"] == "finalizing":
        await claim_status(ap["id"], ("finalizing",), "new")

    await process_new_payment(bot, user_id, ap["id"], base_currency)


async def assign_auto_category(bot: Bot, user_id: int, ap: dict, category_id: int):
    """
    Ставит категорию, запоминает продавца и применяет её к другим неразобранным
    оплатам там же. None — оплата уже отменена/не записана или категория недоступна.
    """
    category_name = await get_active_category_name(user_id, category_id, ap["type"])
    if not category_name:
        return None

    if not await claim_status(ap["id"], ("pending_category", "recorded"), "recorded", require_transaction=True):
        return None

    await set_personal_transaction_category(user_id, ap["transaction_id"], category_id, category_name)

    applied = 0
    # Возвраты не запоминаем, чтобы не перезаписать категорию расходов у этого продавца
    if ap["merchant_key"] and ap["type"] == "expense":
        await upsert_merchant_rule(user_id, ap["merchant_key"], category_id)

        others = await _fetch_all(f"""
            SELECT {AP_COLUMNS} FROM auto_payments
            WHERE user_id = ? AND merchant_key = ? AND status = 'pending_category'
              AND type = 'expense' AND id != ?
        """, (user_id, ap["merchant_key"], ap["id"]))

        for other in others:
            if not await claim_status(other["id"], ("pending_category",), "recorded", require_transaction=True):
                continue
            await set_personal_transaction_category(user_id, other["transaction_id"], category_id, category_name)
            await edit_auto_message(
                bot, user_id, other,
                f"💳 {format_auto_line(other)}\n✅ Категория: {category_name}",
                change_keyboard(other["id"]),
            )
            applied += 1

    return category_name, applied


async def ignore_auto_payment(user_id: int, ap: dict) -> bool:
    if not await claim_status(ap["id"], ("pending_category", "recorded", "need_amount"), "ignored"):
        return False

    fresh = await get_auto_payment(user_id, ap["id"])
    await delete_personal_transaction(user_id, fresh["transaction_id"])
    await update_auto_payment(ap["id"], transaction_id=None)
    return True


async def apply_amount_answer(bot: Bot, user_id: int, ap: dict, amount: float):
    """Ответ числом на сообщение об оплате: досылает недостающую сумму или исправляет записанную."""
    _, base_currency = await ensure_autopay_settings(user_id)

    if ap["status"] == "need_amount":
        cross_since = (now_local() - timedelta(seconds=CROSS_SOURCE_DUPLICATE_WINDOW_SECONDS)).isoformat()
        async with aiosqlite.connect(DB_PATH) as db:
            cross_dup = await _find_cross_duplicate(
                db, user_id, ap.get("origin") or "wallet", ap["type"], base_currency, amount, cross_since
            )
            if cross_dup:
                cur = await db.execute(
                    "UPDATE auto_payments SET status = 'ignored' WHERE id = ? AND status = 'need_amount'",
                    (ap["id"],),
                )
                await db.commit()
                if cur.rowcount == 1:
                    other_source = "Apple Pay" if (ap.get("origin") == "sms") else "SMS"
                    await edit_auto_message(
                        bot, user_id, ap,
                        f"💳 {format_auto_line(ap)}\n🔁 Уже учтено через {other_source}",
                    )
                    return "duplicate"
                return None

            cur = await db.execute("""
            UPDATE auto_payments SET amount = ?, currency = ?, status = 'new'
            WHERE id = ? AND status = 'need_amount'
            """, (amount, base_currency, ap["id"]))
            await db.commit()
        if cur.rowcount != 1:
            return None

        await edit_auto_message(
            bot, user_id, ap, f"💳 {format_auto_line(ap)}\n✅ Сумма: {money(amount)} {base_currency}"
        )
        await finalize_auto_payment(bot, user_id, ap["id"])
        return "finalized"

    if ap["status"] in ("recorded", "pending_category") and ap["transaction_id"]:
        if await set_personal_transaction_amount(user_id, ap["transaction_id"], amount):
            await update_auto_payment(ap["id"], amount=amount, currency=base_currency)
            return "updated"

    return None
