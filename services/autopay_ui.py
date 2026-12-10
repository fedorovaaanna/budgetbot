"""Тексты и кнопки автоучёта оплат Apple Pay."""

from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton

from config import PUBLIC_BASE_URL
from utils import money
from services.categories import get_categories


def ingest_url():
    if not PUBLIC_BASE_URL:
        return None
    return f"{PUBLIC_BASE_URL}/ingest"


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


def assigned_text(ap: dict, category_name: str, applied: int = 0, remembered: bool = True) -> str:
    text = f"💳 {format_auto_line(ap)}\n✅ Категория: {category_name}"
    if remembered and ap["merchant_key"] and ap["type"] == "expense":
        text += f"\nЗапомнила: «{ap['merchant_key']}» → {category_name}"
    if applied:
        text += f"\nИ поставила её ещё {applied} оплатам там же"
    return text


def ignored_text(ap: dict) -> str:
    return f"💳 {format_auto_line(ap)}\n🚫 Не учитываю"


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


def need_amount_keyboard(auto_id: int):
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="🚫 Не учитывать", callback_data=f"ac:{auto_id}:skip"),
    ]])


def format_autopay_instructions(token: str, base_currency: str) -> str:
    url = ingest_url() or "⚠️ адрес сервера ещё не настроен (PUBLIC_BASE_URL), напишите администратору бота"

    return (
        "💳 Автоучёт оплат Apple Pay\n\n"
        f"Адрес: {url}\n"
        f"Ваш секретный ключ (никому его не показывайте):\n{token}\n\n"
        f"Основная валюта: {base_currency} (сменить: /autopay_currency USD)\n"
        "Оплаты записываются в личный бюджет.\n\n"
        "Настройка на iPhone, один раз:\n"
        "1. Откройте «Команды» → вкладка «Автоматизация» → «+».\n"
        "2. Выберите «Транзакция».\n"
        "3. Отметьте свои карты. Включите «Запускать сразу» и выключите "
        "«Уведомлять при запуске». Нажмите «Далее».\n"
        "4. «Новая пустая команда» → добавьте действие «Получить содержимое URL».\n"
        "5. Вставьте адрес выше. Нажмите «Показать больше»:\n"
        "   Метод — POST.\n"
        "   Заголовки → «Добавить новый заголовок»:\n"
        "   ключ Authorization, значение Bearer и через пробел ваш ключ.\n"
        "   Текст запроса — JSON.\n"
        "6. Добавьте в JSON три поля типа «Текст»:\n"
        "   amount → «Ввод команды» → «Сумма»\n"
        "   merchant → «Ввод команды» → «Продавец»\n"
        "   card → «Ввод команды» → «Карта или пропуск»\n"
        "   (чтобы выбрать свойство, нажмите на вставленную переменную)\n"
        "7. Готово. После следующей оплаты бот пришлёт сообщение.\n\n"
        "SMS от банка (например Credo — ловит также онлайн-оплаты и переводы):\n"
        "1. «Команды» → «Автоматизация» → «+» → «Сообщение».\n"
        "2. «Сообщение содержит»: Balance: → «Запускать сразу» ВКЛ, «Уведомлять при запуске» ВЫКЛ → «Далее».\n"
        "3. «Новая пустая команда» → сначала добавьте действие «Если»:\n"
        "   «Ввод команды» → «Отправитель» содержит CREDO (или имя вашего банка), иначе посторонние SMS смогут попасть в бюджет.\n"
        "4. Внутрь «Если» добавьте «Получить содержимое URL»:\n"
        "   тот же адрес, Метод — POST, тот же заголовок Authorization: Bearer <ключ>, Тело — JSON.\n"
        "5. Два поля типа «Текст»:\n"
        "   sms → «Ввод команды» → «Содержимое»\n"
        "   sender → «Ввод команды» → «Отправитель»\n"
        "Дубли с Apple Pay отфильтровываются автоматически; входящие и коды подтверждения игнорируются.\n\n"
        "Как это работает:\n"
        "• знакомые продавцы записываются сами, без вопросов;\n"
        "• про новых бот спросит категорию кнопками и запомнит ответ;\n"
        "• если сумма не пришла или она в другой валюте — ответьте на сообщение бота числом;\n"
        "• ответом числом на сообщение об оплате можно исправить сумму.\n\n"
        "/pending — неразобранные оплаты\n"
        "/autopay_reset — новый ключ (старый перестанет работать)"
    )
