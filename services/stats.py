from datetime import datetime
import aiosqlite
from config import DB_PATH, TZ
from utils import current_year_month, days_left_in_month, month_key, money
from services.settings import (
    get_user_piggy_start_balance,
    get_family_piggy_start_balance,
    get_user_budget_reset_at,
    get_family_budget_reset_at,
)


def _month_lt_sql():
    return "(year < ? OR (year = ? AND month < ?))"


async def get_personal_budget_carryover(user_id: int, year: int, month: int) -> float:
    reset_at = await get_user_budget_reset_at(user_id)
    reset_year, reset_month = 0, 0
    if reset_at:
        dt = datetime.fromisoformat(reset_at).astimezone(TZ)
        reset_year, reset_month = dt.year, dt.month

    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(f"""
        SELECT COALESCE(SUM(income_total - expense_total), 0)
        FROM monthly_summaries
        WHERE user_id = ? AND {_month_lt_sql()}
          AND (year > ? OR (year = ? AND month > ?))
        """, (user_id, year, year, month, reset_year, reset_year, reset_month))
        summarized = (await cur.fetchone())[0] or 0

        cur = await db.execute(f"""
        SELECT
            COALESCE(SUM(CASE WHEN type = 'income' THEN amount ELSE -amount END), 0)
        FROM transactions t
        WHERE t.user_id = ?
          AND t.is_extra = 0
          AND {_month_lt_sql()}
          AND (t.year > ? OR (t.year = ? AND t.month >= ?))
          AND (? IS NULL OR t.created_at >= ?)
          AND NOT EXISTS (
            SELECT 1
            FROM monthly_summaries ms
            WHERE ms.user_id = t.user_id AND ms.year = t.year AND ms.month = t.month
          )
        """, (user_id, year, year, month, reset_year, reset_year, reset_month, reset_at, reset_at))
        raw = (await cur.fetchone())[0] or 0

    return float(summarized) + float(raw)


async def get_family_budget_carryover(family_id: int, year: int, month: int) -> float:
    reset_at = await get_family_budget_reset_at(family_id)
    reset_year, reset_month = 0, 0
    if reset_at:
        dt = datetime.fromisoformat(reset_at).astimezone(TZ)
        reset_year, reset_month = dt.year, dt.month

    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(f"""
        SELECT COALESCE(SUM(income_total - expense_total), 0)
        FROM family_monthly_summaries
        WHERE family_id = ? AND {_month_lt_sql()}
          AND (year > ? OR (year = ? AND month > ?))
        """, (family_id, year, year, month, reset_year, reset_year, reset_month))
        summarized = (await cur.fetchone())[0] or 0

        cur = await db.execute(f"""
        SELECT
            COALESCE(SUM(CASE WHEN type = 'income' THEN amount ELSE -amount END), 0)
        FROM family_transactions t
        WHERE t.family_id = ?
          AND t.is_extra = 0
          AND {_month_lt_sql()}
          AND (t.year > ? OR (t.year = ? AND t.month >= ?))
          AND (? IS NULL OR t.created_at >= ?)
          AND NOT EXISTS (
            SELECT 1
            FROM family_monthly_summaries ms
            WHERE ms.family_id = t.family_id AND ms.year = t.year AND ms.month = t.month
          )
        """, (family_id, year, year, month, reset_year, reset_year, reset_month, reset_at, reset_at))
        raw = (await cur.fetchone())[0] or 0

    return float(summarized) + float(raw)


async def get_personal_stats(user_id: int):
    year, month = current_year_month()
    piggy_start = await get_user_piggy_start_balance(user_id)
    reset_at = await get_user_budget_reset_at(user_id)
    budget_carryover = await get_personal_budget_carryover(user_id, year, month)
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute("""
        SELECT type, is_extra, category_name_snapshot, SUM(amount)
        FROM transactions
        WHERE user_id = ? AND year = ? AND month = ? AND (? IS NULL OR created_at >= ?)
        GROUP BY type, is_extra, category_name_snapshot
        """, (user_id, year, month, reset_at, reset_at))
        rows = await cur.fetchall()

        cur = await db.execute("""
        SELECT
            COALESCE(SUM(CASE WHEN type = 'income' THEN amount ELSE 0 END), 0),
            COALESCE(SUM(CASE WHEN type = 'expense' THEN amount ELSE 0 END), 0)
        FROM transactions
        WHERE user_id = ? AND is_extra = 1
        """, (user_id,))
        extra_income_tx, extra_expense_tx = await cur.fetchone()

        cur = await db.execute("""
        SELECT
            COALESCE(SUM(extra_income_total), 0),
            COALESCE(SUM(extra_expense_total), 0)
        FROM monthly_summaries
        WHERE user_id = ?
        """, (user_id,))
        extra_income_old, extra_expense_old = await cur.fetchone()

        cur = await db.execute("""
        SELECT year, month, income_total, expense_total,
               extra_income_total, extra_expense_total, balance
        FROM monthly_summaries
        WHERE user_id = ?
        ORDER BY year DESC, month DESC
        LIMIT 12
        """, (user_id,))
        old_rows = await cur.fetchall()

    stats = build_stats_dict(year, month, rows, old_rows)
    stats["budget_carryover"] = budget_carryover
    piggy_total_income = (extra_income_tx or 0) + (extra_income_old or 0)
    piggy_total_expense = (extra_expense_tx or 0) + (extra_expense_old or 0)
    stats["piggy_start_balance"] = piggy_start
    stats["piggy_balance"] = piggy_start + piggy_total_income - piggy_total_expense
    return stats


async def get_family_stats(family_id: int):
    year, month = current_year_month()
    piggy_start = await get_family_piggy_start_balance(family_id)
    reset_at = await get_family_budget_reset_at(family_id)
    budget_carryover = await get_family_budget_carryover(family_id, year, month)
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute("""
        SELECT type, is_extra, category_name_snapshot, SUM(amount)
        FROM family_transactions
        WHERE family_id = ? AND year = ? AND month = ? AND (? IS NULL OR created_at >= ?)
        GROUP BY type, is_extra, category_name_snapshot
        """, (family_id, year, month, reset_at, reset_at))
        rows = await cur.fetchall()

        cur = await db.execute("""
        SELECT
            COALESCE(SUM(CASE WHEN type = 'income' THEN amount ELSE 0 END), 0),
            COALESCE(SUM(CASE WHEN type = 'expense' THEN amount ELSE 0 END), 0)
        FROM family_transactions
        WHERE family_id = ? AND is_extra = 1
        """, (family_id,))
        extra_income_tx, extra_expense_tx = await cur.fetchone()

        cur = await db.execute("""
        SELECT
            COALESCE(SUM(extra_income_total), 0),
            COALESCE(SUM(extra_expense_total), 0)
        FROM family_monthly_summaries
        WHERE family_id = ?
        """, (family_id,))
        extra_income_old, extra_expense_old = await cur.fetchone()

        cur = await db.execute("""
        SELECT year, month, income_total, expense_total,
               extra_income_total, extra_expense_total, balance
        FROM family_monthly_summaries
        WHERE family_id = ?
        ORDER BY year DESC, month DESC
        LIMIT 12
        """, (family_id,))
        old_rows = await cur.fetchall()

    stats = build_stats_dict(year, month, rows, old_rows)
    stats["budget_carryover"] = budget_carryover
    piggy_total_income = (extra_income_tx or 0) + (extra_income_old or 0)
    piggy_total_expense = (extra_expense_tx or 0) + (extra_expense_old or 0)
    stats["piggy_start_balance"] = piggy_start
    stats["piggy_balance"] = piggy_start + piggy_total_income - piggy_total_expense
    return stats


def build_stats_dict(year: int, month: int, rows, old_rows):
    result = {
        "year": year,
        "month": month,
        "income": 0,
        "expense": 0,
        "extra_income": 0,
        "extra_expense": 0,
        "income_by_category": {},
        "expense_by_category": {},
        "old_months": old_rows,
    }

    for type_, is_extra, category, amount in rows:
        amount = amount or 0
        category = category or "иное"

        if type_ == "income":
            if is_extra:
                result["extra_income"] += amount
            else:
                result["income"] += amount
                result["income_by_category"][category] = result["income_by_category"].get(category, 0) + amount

        elif type_ == "expense":
            if is_extra:
                result["extra_expense"] += amount
            else:
                result["expense"] += amount
                result["expense_by_category"][category] = result["expense_by_category"].get(category, 0) + amount

    return result


def stats_balance(stats: dict):
    return (stats.get("budget_carryover") or 0) + stats["income"] - stats["expense"]


def budget_per_day(balance: float, days: int) -> float:
    # Уход в минус не превращается в отрицательный дневной бюджет
    return max(balance, 0) / max(days, 1)


def daily_budget(stats: dict):
    return budget_per_day(stats_balance(stats), days_left_in_month())


def format_stats(stats: dict, title_prefix: str = "Личный бюджет"):
    title = month_key(stats["year"], stats["month"])
    balance = stats_balance(stats)
    days_left = days_left_in_month()
    budget_day = daily_budget(stats)

    text = (
        f"📊 {title_prefix}: {title}\n\n"
        f"Перенос с прошлого месяца (бюджет): {money(stats.get('budget_carryover'))}\n"
        f"Доходы в рамках бюджета: {money(stats['income'])}\n"
        f"Расходы в рамках бюджета: {money(stats['expense'])}\n"
        f"Копилка за месяц: +{money(stats['extra_income'])} / -{money(stats['extra_expense'])}\n"
        f"Копилка сейчас: {money(stats.get('piggy_balance'))} (старт {money(stats.get('piggy_start_balance'))})\n\n"
        f"Доступно сейчас (бюджет): {money(balance)}\n"
        f"Дней до конца месяца: {days_left}\n"
        f"Бюджет на день: {money(budget_day)}\n\n"
        f"Расчет: доходы в рамках бюджета минус расходы в рамках бюджета, "
        f"делим на оставшиеся календарные дни месяца, включая сегодня.\n"
    )

    if stats["expense_by_category"]:
        text += "\nРасходы по категориям:\n"
        for category, amount in sorted(stats["expense_by_category"].items()):
            text += f"• {category}: {money(amount)}\n"

    if stats["income_by_category"]:
        text += "\nДоходы по категориям:\n"
        for category, amount in sorted(stats["income_by_category"].items()):
            text += f"• {category}: {money(amount)}\n"

    if stats["old_months"]:
        text += "\nСтарые месяцы, агрегировано:\n"
        for year, month, income, expense, extra_income, extra_expense, old_balance in stats["old_months"][:6]:
            budget_balance = (income or 0) - (expense or 0)
            piggy_delta = (extra_income or 0) - (extra_expense or 0)
            text += (
                f"• {month_key(year, month)}: "
                f"бюджет {money(budget_balance)}, "
                f"копилка {money(piggy_delta)}, "
                f"суммарно {money(old_balance)}\n"
            )
    return text


async def personal_spent_today(user_id: int):
    start = datetime.combine(datetime.now(TZ).date(), datetime.min.time(), tzinfo=TZ).isoformat()
    end = datetime.combine(datetime.now(TZ).date(), datetime.max.time(), tzinfo=TZ).isoformat()
    reset_at = await get_user_budget_reset_at(user_id)
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute("""
        SELECT SUM(amount)
        FROM transactions
        WHERE user_id = ? AND type = 'expense' AND is_extra = 0 AND created_at BETWEEN ? AND ?
          AND (? IS NULL OR created_at >= ?)
        """, (user_id, start, end, reset_at, reset_at))
        row = await cur.fetchone()
        return row[0] or 0


async def family_spent_today(family_id: int):
    start = datetime.combine(datetime.now(TZ).date(), datetime.min.time(), tzinfo=TZ).isoformat()
    end = datetime.combine(datetime.now(TZ).date(), datetime.max.time(), tzinfo=TZ).isoformat()
    reset_at = await get_family_budget_reset_at(family_id)
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute("""
        SELECT SUM(amount)
        FROM family_transactions
        WHERE family_id = ? AND type = 'expense' AND is_extra = 0 AND created_at BETWEEN ? AND ?
          AND (? IS NULL OR created_at >= ?)
        """, (family_id, start, end, reset_at, reset_at))
        row = await cur.fetchone()
        return row[0] or 0
