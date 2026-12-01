"""
Автоучёт оплат Apple Pay.

iPhone: «Команды» → автоматизация «Транзакция» → POST /ingest/<token>
с полями amount, merchant, card. Оплата сразу записывается в личный бюджет.
Если продавец незнакомый — бот спрашивает категорию кнопками и запоминает
ответ, чтобы в следующий раз поставить категорию сам.
"""

import logging
import secrets
from datetime import timedelta

import aiosqlite
from aiogram import Bot
from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton

from config import DB_PATH, PUBLIC_BASE_URL, DEFAULT_BASE_CURRENCY
from utils import now_local, money
from autopay_parser import parse_wallet_amount, normalize_merchant, merchant_contains
from services.categories import get_categories
from services.transactions import insert_personal_transaction
from services.users import get_telegram_id_by_user_id

log = logging.getLogger(__name__)

DUPLICATE_WINDOW_SECONDS = 120

AP_COLUMNS = (
    "id, user_id, merchant_raw, merchant_key, card, amount_raw, amount, "
    "currency, type, status, transaction_id, message_id, created_at"
)

AP_UPDATABLE = {"amount", "currency", "status", "transaction_id", "message_id"}


def clean_text(value, max_len: int) -> str:
    if value is None:
        return ""
    return str(value).strip()[:max_len]


# --- настройки и токен -------------------------------------------------------

async def get_autopay_settings(user_id: int):
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(
            "SELECT token, base_currency FROM autopay_settings WHERE user_id = ?",
            (user_id,),
        )
        return await cur.fetchone()


async def ensure_autopay_settings(user_id: int, regenerate: bool = False):
    row = await get_autopay_settings(user_id)
    if row and not regenerate:
        return row

    token = secrets.token_urlsafe(24)
    async with aiosqlite.connect(DB_PATH) as db:
        if row:
            await db.execute("UPDATE autopay_settings SET token = ? WHERE user_id = ?", (token, user_id))
            base_currency = row[1]
        else:
            base_currency = DEFAULT_BASE_CURRENCY
            await db.execute("""
            INSERT INTO autopay_settings (user_id, token, base_currency, created_at)
            VALUES (?, ?, ?, ?)
            """, (user_id, token, base_currency, now_local().isoformat()))
        await db.commit()

    return token, base_currency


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


def ingest_url(token: str):
    if not PUBLIC_BASE_URL:
        return None
    return f"{PUBLIC_BASE_URL}/ingest/{token}"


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
    return await _fetch_all(f"""
        SELECT {AP_COLUMNS} FROM auto_payments
        WHERE user_id = ? AND status IN ('pending_category', 'need_amount')
        ORDER BY id DESC LIMIT ?
    """, (user_id, limit))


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


async def set_transaction_category(user_id: int, transaction_id, category_id: int, category_name: str):
    if not transaction_id:
        return
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("""
        UPDATE transactions
        SET category_id = ?, category_name_snapshot = ?
        WHERE id = ? AND user_id = ?
        """, (category_id, category_name, transaction_id, user_id))
        await db.commit()


# --- тексты и кнопки ---------------------------------------------------------

def format_auto_line(ap: dict) -> str:
    merchant = ap["merchant_raw"] or "неизвестный продавец"
    card = f" ({ap['card']})" if ap["card"] else ""

    if ap["amount"] is None:
        return f"{merchant}{card}"

    sign = "+" if ap["type"] == "income" else "−"
    return f"{sign}{money(ap['amount'])} {ap['currency']} · {merchant}{card}"


def need_amount_text(ap: dict, base_currency: str) -> str:
    if ap["amount"] is None:
        return (
            f"💳 Оплата: {format_auto_line(ap)}\n"
            f"Сумма не пришла. Ответьте на это сообщение суммой в {base_currency}, например 12.50"
        )
    return (
        f"💳 Оплата: {format_auto_line(ap)}\n"
        f"Это не {base_currency}. Ответьте на это сообщение суммой в {base_currency}, "
        f"чтобы статистика была в одной валюте."
    )


def pending_category_text(ap: dict) -> str:
    return (
        f"💳 {format_auto_line(ap)}\n"
        f"Записала в личный бюджет как «иное». Какая это категория?\n"
        f"Запомню продавца и дальше буду ставить категорию сама."
    )


def recorded_text(ap: dict, category_name: str) -> str:
    return f"💳 {format_auto_line(ap)}\nКатегория: {category_name}"


def assigned_text(ap: dict, category_name: str, applied: int) -> str:
    text = f"💳 {format_auto_line(ap)}\n✅ Категория: {category_name}"
    if ap["merchant_key"] and ap["type"] == "expense":
        text += f"\nЗапомнила: «{ap['merchant_key']}» → {category_name}"
    if applied:
        text += f"\nИ поставила её ещё {applied} оплатам там же"
    return text


async def category_keyboard(user_id: int, auto_id: int, type_: str):
    rows, row = [], []
    for cid, _, name, _, _ in await get_categories(user_id, type_):
        row.append(InlineKeyboardButton(text=name[:32], callback_data=f"ac:{auto_id}:{cid}"))
        if len(row) == 2:
            rows.append(row)
            row = []
    if row:
        rows.append(row)

    rows.append([
        InlineKeyboardButton(text="➕ Новая категория", callback_data=f"ac:{auto_id}:new"),
        InlineKeyboardButton(text="🚫 Не учитывать", callback_data=f"ac:{auto_id}:skip"),
    ])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def change_keyboard(auto_id: int):
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="✏️ Изменить категорию", callback_data=f"ae:{auto_id}"),
    ]])


# --- сообщения пользователю --------------------------------------------------

async def notify_user(bot: Bot, user_id: int, text: str, reply_markup=None, silent: bool = False):
    telegram_id = await get_telegram_id_by_user_id(user_id)
    if not telegram_id:
        return None
    try:
        msg = await bot.send_message(
            telegram_id, text, reply_markup=reply_markup, disable_notification=silent,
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
            text=text, chat_id=telegram_id, message_id=ap["message_id"], reply_markup=reply_markup,
        )
    except Exception:
        log.debug("Не удалось отредактировать сообщение %s", ap["message_id"], exc_info=True)


# --- основной поток ----------------------------------------------------------

async def ingest_payment(bot: Bot, user_id: int, base_currency: str, payload: dict) -> dict:
    merchant_raw = clean_text(payload.get("merchant") or payload.get("name"), 200)
    card = clean_text(payload.get("card"), 100)
    amount_raw = clean_text(payload.get("amount"), 64)

    amount, currency, is_negative = parse_wallet_amount(amount_raw)
    currency = currency or base_currency
    merchant_key = normalize_merchant(merchant_raw)
    type_ = "income" if is_negative else "expense"

    since = (now_local() - timedelta(seconds=DUPLICATE_WINDOW_SECONDS)).isoformat()

    async with aiosqlite.connect(DB_PATH) as db:
        # Автоматизация иногда срабатывает дважды на одну оплату
        cur = await db.execute("""
        SELECT id FROM auto_payments
        WHERE user_id = ? AND merchant_key = ? AND amount_raw = ? AND created_at >= ?
        LIMIT 1
        """, (user_id, merchant_key, amount_raw, since))
        duplicate = await cur.fetchone()
        if duplicate:
            return {"ok": True, "status": "duplicate", "id": duplicate[0]}

        cur = await db.execute("""
        INSERT INTO auto_payments (
            user_id, merchant_raw, merchant_key, card, amount_raw,
            amount, currency, type, status, created_at
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'new', ?)
        """, (
            user_id, merchant_raw, merchant_key, card, amount_raw,
            amount, currency, type_, now_local().isoformat(),
        ))
        auto_id = cur.lastrowid
        await db.commit()

    if amount is None or currency != base_currency:
        await update_auto_payment(auto_id, status="need_amount")
        ap = await get_auto_payment(user_id, auto_id)
        message_id = await notify_user(bot, user_id, need_amount_text(ap, base_currency))
        if message_id:
            await update_auto_payment(auto_id, message_id=message_id)
        return {"ok": True, "status": "need_amount", "id": auto_id}

    return await finalize_auto_payment(bot, user_id, auto_id)


async def finalize_auto_payment(bot: Bot, user_id: int, auto_id: int) -> dict:
    """Записывает оплату с известной суммой в личный бюджет и сообщает пользователю."""
    ap = await get_auto_payment(user_id, auto_id)
    category_id, category_name = await detect_auto_category(
        user_id, ap["type"], ap["merchant_raw"], ap["merchant_key"]
    )

    comment = ap["merchant_raw"] or ""
    if ap["card"]:
        comment = f"{comment} ({ap['card']})".strip()

    transaction_id = await insert_personal_transaction(
        user_id, category_id, category_name, ap["amount"], ap["type"], comment, 0, "auto"
    )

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
    await update_auto_payment(auto_id, status=status, transaction_id=transaction_id, message_id=message_id)
    return {"ok": True, "status": status, "id": auto_id, "category": category_name}


async def assign_auto_category(bot: Bot, user_id: int, ap: dict, category_id: int):
    """Ставит категорию, запоминает продавца и применяет её к другим неразобранным оплатам там же."""
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute("""
        SELECT name FROM categories
        WHERE id = ? AND user_id = ? AND is_active = 1 AND type = ?
        """, (category_id, user_id, ap["type"]))
        row = await cur.fetchone()

    if not row:
        return None

    category_name = row[0]
    await set_transaction_category(user_id, ap["transaction_id"], category_id, category_name)
    await update_auto_payment(ap["id"], status="recorded")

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
            await set_transaction_category(user_id, other["transaction_id"], category_id, category_name)
            await update_auto_payment(other["id"], status="recorded")
            await edit_auto_message(
                bot, user_id, other,
                f"💳 {format_auto_line(other)}\n✅ Категория: {category_name}",
                change_keyboard(other["id"]),
            )
            applied += 1

    return category_name, applied


async def ignore_auto_payment(user_id: int, ap: dict):
    if ap["transaction_id"]:
        async with aiosqlite.connect(DB_PATH) as db:
            await db.execute("DELETE FROM transactions WHERE id = ? AND user_id = ?", (ap["transaction_id"], user_id))
            await db.commit()
    await update_auto_payment(ap["id"], status="ignored", transaction_id=None)


async def apply_amount_answer(bot: Bot, user_id: int, ap: dict, amount: float):
    """Ответ числом на сообщение об оплате: досылает недостающую сумму или исправляет записанную."""
    _, base_currency = await ensure_autopay_settings(user_id)

    if ap["status"] == "need_amount":
        await update_auto_payment(ap["id"], amount=amount, currency=base_currency)
        await edit_auto_message(
            bot, user_id, ap, f"💳 {format_auto_line(ap)}\n✅ Сумма: {money(amount)} {base_currency}"
        )
        await finalize_auto_payment(bot, user_id, ap["id"])
        return "finalized"

    if ap["status"] in ("recorded", "pending_category") and ap["transaction_id"]:
        async with aiosqlite.connect(DB_PATH) as db:
            cur = await db.execute(
                "UPDATE transactions SET amount = ? WHERE id = ? AND user_id = ?",
                (amount, ap["transaction_id"], user_id),
            )
            await db.commit()
        if cur.rowcount:
            await update_auto_payment(ap["id"], amount=amount, currency=base_currency)
            return "updated"

    return None


def format_autopay_instructions(token: str, base_currency: str) -> str:
    url = ingest_url(token)
    url_text = url or "⚠️ Адрес сервера ещё не настроен (PUBLIC_BASE_URL). Напишите администратору бота."

    return (
        "💳 Автоучёт оплат Apple Pay\n\n"
        "Ваша личная ссылка (никому её не показывайте):\n"
        f"{url_text}\n\n"
        f"Основная валюта: {base_currency} (сменить: /autopay_currency USD)\n"
        "Оплаты записываются в личный бюджет.\n\n"
        "Настройка на iPhone, один раз:\n"
        "1. Откройте «Команды» → вкладка «Автоматизация» → «+».\n"
        "2. Выберите «Транзакция».\n"
        "3. Отметьте свои карты. Включите «Запускать сразу» и выключите "
        "«Уведомлять при запуске». Нажмите «Далее».\n"
        "4. «Новая пустая команда» → добавьте действие «Получить содержимое URL».\n"
        "5. Вставьте ссылку выше. Нажмите «Показать больше»: "
        "Метод — POST, Текст запроса — JSON.\n"
        "6. Добавьте три поля типа «Текст»:\n"
        "   amount → «Ввод команды» → «Сумма»\n"
        "   merchant → «Ввод команды» → «Продавец»\n"
        "   card → «Ввод команды» → «Карта или пропуск»\n"
        "   (чтобы выбрать свойство, нажмите на вставленную переменную)\n"
        "7. Готово. После следующей оплаты бот пришлёт сообщение.\n\n"
        "Как это работает:\n"
        "• знакомые продавцы записываются сами, без вопросов;\n"
        "• про новых бот спросит категорию кнопками и запомнит ответ;\n"
        "• если сумма не пришла или она в другой валюте — ответьте на сообщение бота числом;\n"
        "• ответом числом на сообщение об оплате можно исправить сумму.\n\n"
        "/pending — неразобранные оплаты\n"
        "/autopay_reset — новая ссылка (старая перестанет работать)"
    )
