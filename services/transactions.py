from datetime import datetime

import aiosqlite
from config import DB_PATH
from utils import now_local, current_year_month
from services.categories import detect_personal_category
from services.family import get_user_family, detect_family_category


async def insert_personal_transaction(
    user_id: int,
    category_id,
    category_name: str,
    amount: float,
    type_: str,
    comment: str,
    is_extra: int = 0,
    source: str = "manual",
    created_at: datetime | None = None,
) -> int:
    created_at = created_at or now_local()

    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute("""
        INSERT INTO transactions (
            user_id, category_id, category_name_snapshot,
            amount, type, comment, is_extra, year, month, created_at, source
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (
            user_id, category_id, category_name, amount, type_,
            comment, is_extra, created_at.year, created_at.month, created_at.isoformat(), source,
        ))
        await db.commit()
        return cur.lastrowid


async def set_personal_transaction_category(user_id: int, transaction_id, category_id: int, category_name: str):
    if not transaction_id:
        return 0
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute("""
        UPDATE transactions SET category_id = ?, category_name_snapshot = ?
        WHERE id = ? AND user_id = ?
        """, (category_id, category_name, transaction_id, user_id))
        await db.commit()
        return cur.rowcount


async def set_personal_transaction_amount(user_id: int, transaction_id, amount: float):
    if not transaction_id:
        return 0
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(
            "UPDATE transactions SET amount = ? WHERE id = ? AND user_id = ?",
            (amount, transaction_id, user_id),
        )
        await db.commit()
        return cur.rowcount


async def delete_personal_transaction(user_id: int, transaction_id):
    if not transaction_id:
        return 0
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(
            "DELETE FROM transactions WHERE id = ? AND user_id = ?",
            (transaction_id, user_id),
        )
        await db.commit()
        return cur.rowcount


async def save_personal_transaction(user_id: int, data: dict):
    category_id, category_name, cleaned_comment = await detect_personal_category(user_id, data["type"], data["comment"])
    await insert_personal_transaction(
        user_id, category_id, category_name, data["amount"], data["type"],
        cleaned_comment, data["is_extra"],
    )
    return category_name, cleaned_comment


async def save_family_transaction(user_id: int, data: dict):
    family = await get_user_family(user_id)
    if not family:
        return None, None, "no_family"

    family_id, _, _, member_number, _ = family
    year, month = current_year_month()
    category_id, category_name, cleaned_comment = await detect_family_category(family_id, data["type"], data["comment"])

    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("""
        INSERT INTO family_transactions (
            family_id, created_by_user_id, created_by_member_number,
            category_id, category_name_snapshot,
            amount, type, comment, is_extra, year, month, created_at
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (
            family_id, user_id, member_number, category_id, category_name,
            data["amount"], data["type"], cleaned_comment, data["is_extra"],
            year, month, now_local().isoformat(),
        ))
        await db.commit()
    return category_name, cleaned_comment, None
