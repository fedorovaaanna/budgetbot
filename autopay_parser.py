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


_SMS_IGNORE_RE = re.compile(
    r"(?:"
    r"\b(?:incoming|deposit|credit|refund|cashback|top[\s-]?up|received)\b"
    r"|зачислени|пополнени|возврат|входящ|ჩარიცხვა"
    r"|\b(?:otp|one-time|verification|password|passcode|pin|3d[\s-]?s|code)\b"
    r"|код\s+подтвержд|пароль|კოდი"
    r"|\b(?:declined|failed|insufficient|rejected|cancelled|canceled|blocked)\b"
    r"|отклон|недостат|отмен|უარყოფ"
    r")",
    re.IGNORECASE,
)

_SMS_PAYMENT_RE = re.compile(
    r"^(?:payment|card\s+payment|purchase|cash\s+withdrawal|atm\s+withdrawal|withdrawal|pos|оплата|покупка|списание|снятие)\s*:\s*(.+)$",
    re.IGNORECASE,
)
_SMS_CARD_RE = re.compile(r"^(?:card(?:\s+n(?:o\.?)?)?|карта)\s*[:#]?\s*(.+)$", re.IGNORECASE)
_SMS_BALANCE_RE = re.compile(r"^(?:balance|avail(?:able)?|остаток|баланс)\s*:", re.IGNORECASE)
_SMS_DATE_RE = re.compile(r"^(?:date|дата)\s*:|^\d{1,2}[./-]\d{1,2}[./-]\d{2,4}\b", re.IGNORECASE)
_SMS_TRANSFER_RE = re.compile(r"^(?:outgoing\s+transfer|transfer\s+out|исходящий\s+перевод)\b", re.IGNORECASE)
_SMS_AMOUNT_RE = re.compile(r"^(?:amount|sum|сумма)\s*:\s*(.+)$", re.IGNORECASE)


def _sms_bank_label(raw_text: str, sender: str) -> str:
    if "credo" in f"{sender} {raw_text}".lower():
        return "Credo"
    return sanitize_text(sender, 40)


def parse_bank_sms(text: str, sender: str = "") -> dict | None:
    """
    Разбирает банковские SMS о расходах (оплаты картой, снятия, исходящие переводы).
    Возвращает dict с amount/currency/merchant/card или None, если SMS нужно проигнорировать.
    """
    if not text or not str(text).strip():
        return None

    raw_text = str(text)
    # Убираем URL перед проверкой стоп-слов (короткие ссылки вроде mycredo.page.link/Pdk)
    text_no_urls = re.sub(r"https?://\S+", " ", raw_text)
    if _SMS_IGNORE_RE.search(text_no_urls):
        return None

    lines = []
    for raw_line in raw_text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        low = line.lower()
        if re.search(r"^https?://", low) or low.startswith("details:") or low.startswith("check details"):
            continue
        lines.append(line)

    if not lines:
        return None

    bank_label = _sms_bank_label(raw_text, sender)

    # Формат A — оплата картой / снятие
    payment_idx = None
    amount_raw = ""
    for idx, line in enumerate(lines):
        m = _SMS_PAYMENT_RE.match(line)
        if m:
            payment_idx = idx
            amount_raw = m.group(1).strip().rstrip(";")
            break

    if payment_idx is not None:
        amount, currency, is_negative = parse_wallet_amount(amount_raw)
        if amount is None or is_negative:
            return None

        card_idx = None
        card_val = ""
        for idx, line in enumerate(lines):
            if idx == payment_idx:
                continue
            m = _SMS_CARD_RE.match(line)
            if m:
                card_idx = idx
                card_val = sanitize_text(m.group(1), 60)
                break

        if bank_label and card_val:
            card = f"{bank_label} {card_val}"
        else:
            card = bank_label or card_val

        candidates = []
        for idx, line in enumerate(lines):
            if idx in (payment_idx, card_idx):
                continue
            if _SMS_BALANCE_RE.match(line) or _SMS_DATE_RE.match(line):
                continue
            candidates.append(line)

        merchant_line = ""
        non_short = [c for c in candidates if not re.fullmatch(r"[A-Za-z]{1,2}", c)]
        if non_short:
            merchant_line = non_short[0]
        elif candidates:
            merchant_line = candidates[0]

        if ">" in merchant_line:
            before_gt = merchant_line.split(">", 1)[0].strip()
            if before_gt:
                merchant_line = before_gt

        merchant_raw = sanitize_text(merchant_line, 200)
        merchant_key = normalize_merchant(merchant_raw)
        return {
            "amount_raw": sanitize_text(amount_raw, 64),
            "amount": amount,
            "currency": currency,
            "merchant_raw": merchant_raw,
            "merchant_key": merchant_key,
            "card": sanitize_text(card, 100),
        }

    # Формат B — исходящий перевод (Outgoing transfer)
    has_transfer = any(_SMS_TRANSFER_RE.match(line) for line in lines)
    if has_transfer:
        amount_raw = ""
        for line in lines:
            m = _SMS_AMOUNT_RE.match(line)
            if m:
                amount_raw = m.group(1).strip().rstrip(";")
                break
        if amount_raw:
            amount, currency, is_negative = parse_wallet_amount(amount_raw)
            if amount is None or is_negative:
                return None
            return {
                "amount_raw": sanitize_text(amount_raw, 64),
                "amount": amount,
                "currency": currency,
                "merchant_raw": "Перевод",
                "merchant_key": "",
                "card": sanitize_text(bank_label, 100),
            }

    return None
