import os
from zoneinfo import ZoneInfo
from dotenv import load_dotenv

load_dotenv()

BOT_TOKEN = os.getenv("BOT_TOKEN")
PROMO_CODE = os.getenv("PROMO_CODE", "FREEFRIENDS")
LIFETIME_PRICE_STARS = int(os.getenv("LIFETIME_PRICE_STARS", "2500"))

DB_PATH = os.getenv("DB_PATH", "budget.db")
TZ = ZoneInfo(os.getenv("TIMEZONE", "Asia/Tbilisi"))
RETENTION_MONTHS = int(os.getenv("RETENTION_MONTHS", "3"))

# Автоучёт оплат Apple Pay: iPhone («Команды») → POST /ingest/<token>
INGEST_ENABLED = os.getenv("INGEST_ENABLED", "1") == "1"
INGEST_HOST = os.getenv("INGEST_HOST", "127.0.0.1")
INGEST_PORT = int(os.getenv("INGEST_PORT", "8080"))
PUBLIC_BASE_URL = os.getenv("PUBLIC_BASE_URL", "").rstrip("/")
DEFAULT_BASE_CURRENCY = os.getenv("BASE_CURRENCY", "GEL").upper()

if not BOT_TOKEN:
    raise RuntimeError("BOT_TOKEN не найден в .env")
