import re

from aiogram import Router, F
from aiogram.dispatcher.event.bases import SkipHandler
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.types import Message, CallbackQuery

from keyboards import main_kb
from states import AutoPay
from utils import money
from parser import parse_category_line
from autopay_parser import parse_bare_amount
from services.users import get_internal_user_id, has_access
from services.categories import add_category
from services.autopay import (
    ensure_autopay_settings,
    set_base_currency,
    ingest_url,
    format_autopay_instructions,
    get_auto_payment,
    get_auto_payment_by_message,
    get_latest_need_amount,
    get_unresolved_payments,
    update_auto_payment,
    assign_auto_category,
    ignore_auto_payment,
    apply_amount_answer,
    category_keyboard,
    change_keyboard,
    format_auto_line,
    need_amount_text,
    pending_category_text,
    assigned_text,
    edit_auto_message,
)

router = Router()

NO_ACCESS_TEXT = "⛔ Тестовый доступ закончился. Используйте /pay."


@router.message(Command("autopay"))
async def autopay_handler(message: Message):
    user_id = await get_internal_user_id(message.from_user.id)
    if not await has_access(user_id):
        await message.answer(NO_ACCESS_TEXT)
        return

    token, base_currency = await ensure_autopay_settings(user_id)
    await message.answer(format_autopay_instructions(token, base_currency), disable_web_page_preview=True)


@router.message(Command("autopay_reset"))
async def autopay_reset_handler(message: Message):
    user_id = await get_internal_user_id(message.from_user.id)
    token, _ = await ensure_autopay_settings(user_id, regenerate=True)
    url = ingest_url(token) or f"/ingest/{token}"
    await message.answer(
        "🔑 Создала новую ссылку. Старая больше не работает.\n"
        "Замените ссылку в действии «Получить содержимое URL» в «Командах»:\n\n"
        f"{url}",
        disable_web_page_preview=True,
    )


@router.message(Command("autopay_currency"))
async def autopay_currency_handler(message: Message):
    user_id = await get_internal_user_id(message.from_user.id)
    parts = (message.text or "").split(maxsplit=1)

    if len(parts) < 2 or not re.fullmatch(r"[A-Za-z]{3}", parts[1].strip()):
        await message.answer("Формат: /autopay_currency GEL")
        return

    currency = parts[1].strip().upper()
    await set_base_currency(user_id, currency)
    await message.answer(
        f"Основная валюта: {currency}. Оплаты в других валютах бот попросит пересчитать в {currency}."
    )


@router.message(Command("pending"))
async def pending_handler(message: Message):
    user_id = await get_internal_user_id(message.from_user.id)
    rows = await get_unresolved_payments(user_id)

    if not rows:
        await message.answer("Все оплаты разобраны 👌")
        return

    _, base_currency = await ensure_autopay_settings(user_id)

    for ap in reversed(rows):
        if ap["status"] == "need_amount":
            msg = await message.answer(need_amount_text(ap, base_currency))
        else:
            msg = await message.answer(
                pending_category_text(ap),
                reply_markup=await category_keyboard(user_id, ap["id"], ap["type"]),
            )
        await update_auto_payment(ap["id"], message_id=msg.message_id)


@router.callback_query(F.data.startswith("ac:"))
async def autopay_choose_category(callback: CallbackQuery, state: FSMContext):
    user_id = await get_internal_user_id(callback.from_user.id)

    try:
        _, auto_id_raw, choice = callback.data.split(":", 2)
        auto_id = int(auto_id_raw)
    except ValueError:
        await callback.answer()
        return

    ap = await get_auto_payment(user_id, auto_id)
    if not ap or ap["status"] in ("ignored", "need_amount", "new"):
        await callback.answer("Эта оплата уже разобрана или не найдена.", show_alert=True)
        return

    if choice == "skip":
        await ignore_auto_payment(user_id, ap)
        await callback.message.edit_text(f"💳 {format_auto_line(ap)}\n🚫 Не учитываю")
        await callback.answer("Убрала из бюджета")
        return

    if choice == "new":
        await state.set_state(AutoPay.new_category)
        await state.update_data(auto_id=auto_id)
        await callback.message.answer(
            "Напишите название новой категории.\n"
            "Можно сразу с псевдонимами: еда | кафе, продукты"
        )
        await callback.answer()
        return

    if not choice.isdigit():
        await callback.answer()
        return

    result = await assign_auto_category(callback.bot, user_id, ap, int(choice))
    if not result:
        await callback.answer("Категория не найдена.", show_alert=True)
        return

    category_name, applied = result
    await callback.message.edit_text(
        assigned_text(ap, category_name, applied),
        reply_markup=change_keyboard(auto_id),
    )
    await callback.answer(f"Категория: {category_name}")


@router.callback_query(F.data.startswith("ae:"))
async def autopay_edit_category(callback: CallbackQuery):
    user_id = await get_internal_user_id(callback.from_user.id)

    try:
        auto_id = int(callback.data.split(":", 1)[1])
    except ValueError:
        await callback.answer()
        return

    ap = await get_auto_payment(user_id, auto_id)
    if not ap or ap["status"] != "recorded":
        await callback.answer("Эта оплата не найдена.", show_alert=True)
        return

    await callback.message.edit_reply_markup(
        reply_markup=await category_keyboard(user_id, auto_id, ap["type"])
    )
    await callback.answer("Выберите категорию")


@router.message(AutoPay.new_category)
async def autopay_new_category_handler(message: Message, state: FSMContext):
    user_id = await get_internal_user_id(message.from_user.id)
    data = await state.get_data()
    await state.clear()

    parsed = parse_category_line(message.text or "")
    ap = await get_auto_payment(user_id, data.get("auto_id", 0))

    if not parsed or not ap:
        await message.answer("Не получилось. Попробуйте ещё раз через /pending")
        return

    name, aliases = parsed
    category_id = await add_category(user_id, ap["type"], name, aliases)
    result = await assign_auto_category(message.bot, user_id, ap, category_id)

    if not result:
        await message.answer(f"Добавила категорию «{name}», но не смогла привязать оплату.")
        return

    category_name, applied = result
    await edit_auto_message(
        message.bot, user_id, ap,
        assigned_text(ap, category_name, applied),
        change_keyboard(ap["id"]),
    )
    await message.answer(f"Добавила категорию «{category_name}» и записала в неё оплату.")


@router.message(F.text.regexp(r"^\s*\d+(?:[.,]\d{1,2})?\s*$"))
async def autopay_amount_answer(message: Message):
    """
    Число без знака — ответ на сообщение об оплате с iPhone: досылает сумму
    или исправляет её. Если отвечать не на что, пропускаем сообщение дальше.
    """
    user_id = await get_internal_user_id(message.from_user.id)
    amount = parse_bare_amount(message.text)

    ap = None
    if amount is not None and await has_access(user_id):
        if message.reply_to_message:
            ap = await get_auto_payment_by_message(user_id, message.reply_to_message.message_id)
        else:
            ap = await get_latest_need_amount(user_id)

    if not ap:
        raise SkipHandler()

    result = await apply_amount_answer(message.bot, user_id, ap, amount)
    if result == "updated":
        await message.answer(f"✅ Исправила сумму: {money(amount)}", reply_markup=main_kb)
    elif result is None:
        await message.answer("Эту оплату уже нельзя изменить.", reply_markup=main_kb)
