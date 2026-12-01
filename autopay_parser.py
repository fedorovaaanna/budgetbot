"""
Разбор данных, которые присылает автоматизация «Транзакция» из приложения
«Команды» на iPhone: сумма в виде отформатированной строки и сырое
название продавца из банковского терминала.

Модуль без зависимостей от бота, чтобы его можно было тестировать отдельно.
"""

import math
import re

# Максимальная правдоподобная сумма одной оплаты: защита от "Infinity" и опечаток
MAX_AMOUNT = 10_000_000

CURRENCY_SYMBOLS = {
    "₾": "GEL",
    "ლ": "GEL",
    "$": "USD",
    "€": "EUR",
    "₽": "RUB",
    "£": "GBP",
    "₺": "TRY",
    "֏": "AMD",
    "₼": "AZN",
    "₴": "UAH",
}

# "CA$12" — это не доллары США: префикс перед "$" важнее самого символа
DOLLAR_PREFIXES = {
    "US": "USD",
    "CA": "CAD",
    "C": "CAD",
    "A": "AUD",
    "AU": "AUD",
    "NZ": "NZD",
    "HK": "HKD",
    "S": "SGD",
    "SG": "SGD",
    "MX": "MXN",
}

CURRENCY_WORDS = {
    "лари": "GEL",
    "lari": "GEL",
    "руб": "RUB",
}

# Слова, которые не помогают узнать магазин: юр. формы, города, страны.
STOP_TOKENS = {
    "llc", "ltd", "inc", "jsc", "co", "pos", "www", "com",
    "შპს", "სს", "shps",
    "ge", "geo", "georgia", "gruzia", "tbilisi", "batumi", "kutaisi", "rustavi",
    "тбилиси", "батуми", "грузия",
}

MINUS_CHARS = "-−–—"

# Управляющие символы, переводы строк и невидимые символы направления текста
UNSAFE_CHARS_RE = re.compile(r"[\x00-\x1f\x7f-\x9f\u200b-\u200f\u2028\u2029\u202a-\u202e\u2066-\u2069]")


def sanitize_text(value, max_len: int) -> str:
    """Однострочный текст из недоверенного источника: без переводов строк и управляющих символов."""
    if value is None:
        return ""
    text = UNSAFE_CHARS_RE.sub(" ", str(value))
    text = re.sub(r"\s+", " ", text).strip()
    return text[:max_len]


def _detect_currency(text: str):
    m = re.search(r"(?<![A-Za-z])([A-Za-z]{1,2})\$", text)
    if m and m.group(1).upper() in DOLLAR_PREFIXES:
        return DOLLAR_PREFIXES[m.group(1).upper()]

    m = re.search(r"(?<![A-Za-z])([A-Za-z]{3})(?![A-Za-z])", text)
    if m:
        return m.group(1).upper()

    for symbol, code in CURRENCY_SYMBOLS.items():
        if symbol in text:
            return code

    lowered = text.lower()
    for word, code in CURRENCY_WORDS.items():
        if word in lowered:
            return code

    return None


def is_valid_amount(value) -> bool:
    return value is not None and math.isfinite(value) and 0 < value <= MAX_AMOUNT


def _normalize_number(num: str):
    num = re.sub(r"[\s\u00a0\u202f']", "", num).rstrip(".,")
    if not num:
        return None

    if "," in num and "." in num:
        if num.rfind(",") > num.rfind("."):
            num = num.replace(".", "").replace(",", ".")
        else:
            num = num.replace(",", "")
    elif "," in num:
        parts = num.split(",")
        if len(parts) == 2 and len(parts[1]) in (1, 2):
            num = num.replace(",", ".")
        else:
            num = num.replace(",", "")
    elif num.count(".") > 1:
        parts = num.split(".")
        if len(parts[-1]) in (1, 2):
            num = "".join(parts[:-1]) + "." + parts[-1]
        else:
            num = num.replace(".", "")

    try:
        return float(num)
    except ValueError:
        return None


def parse_wallet_amount(raw):
    """
    Возвращает (amount, currency, is_negative).

    amount = None, если суммы нет, она нулевая (так бывает у карт, по которым
    банк не передаёт сумму в Wallet) или неправдоподобная (бесконечность,
    больше MAX_AMOUNT) — тогда бот спросит сумму у пользователя.
    currency = None, если валюта в строке не указана.

    Примеры: "₾12.50", "12,50 ₾", "GEL 1 234,56", "$5.00", "-₾3.00", "12.5".
    """
    if raw is None:
        return None, None, False

    if isinstance(raw, bool):
        return None, None, False

    if isinstance(raw, (int, float)):
        value = float(raw)
        if not is_valid_amount(abs(value)):
            return None, None, False
        return round(abs(value), 2), None, value < 0

    text = str(raw).strip()
    if not text:
        return None, None, False

    currency = _detect_currency(text)

    m = re.search(r"\d[\d\s\u00a0\u202f.,']*", text)
    if not m:
        return None, currency, False

    before_number = text[:m.start()]
    is_negative = any(ch in before_number for ch in MINUS_CHARS)

    amount = _normalize_number(m.group(0))
    if not is_valid_amount(amount):
        return None, currency, False

    return round(amount, 2), currency, is_negative


def normalize_merchant(raw) -> str:
    """
    Делает из сырого названия продавца стабильный ключ для запоминания:
    "SPAR 123 TBILISI GE" -> "spar", "WOLT*GEORGIA" -> "wolt",
    "YANDEX.GO" -> "yandex go".
    """
    if not raw:
        return ""

    text = str(raw).lower()
    text = re.sub(r"[^\w\s]", " ", text).replace("_", " ")

    tokens = [
        token for token in text.split()
        if len(token) > 1
        and not any(ch.isdigit() for ch in token)
        and token not in STOP_TOKENS
    ]

    if tokens:
        return " ".join(tokens[:3])

    fallback = re.sub(r"\s+", " ", str(raw).lower()).strip()
    return fallback[:50]


def merchant_contains(merchant_raw: str, variant: str) -> bool:
    """Есть ли название категории/псевдоним в названии продавца целым словом."""
    v = (variant or "").lower().strip()
    if len(v) < 3:
        return False

    haystack = re.sub(r"[^\w\s]", " ", (merchant_raw or "").lower()).replace("_", " ")
    return re.search(rf"(?<!\w){re.escape(v)}(?!\w)", haystack) is not None


def parse_bare_amount(text: str):
    """Число без знака — ответ пользователя на вопрос о сумме."""
    text = (text or "").strip()
    if not re.fullmatch(r"\d{1,9}(?:[.,]\d{1,2})?", text):
        return None
    value = float(text.replace(",", "."))
    return value if is_valid_amount(value) else None
