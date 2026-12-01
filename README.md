# Budget Bot

Telegram bot for personal and family budgeting.

## Run

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
python bot.py
```

## .env

```env
BOT_TOKEN=your_token
PROMO_CODE=FREEFRIENDS
LIFETIME_PRICE_STARS=2500
```


### Автоучёт оплат Apple Pay (опционально)

```env
PUBLIC_BASE_URL=https://142-93-162-51.sslip.io
INGEST_HOST=127.0.0.1
INGEST_PORT=8080
BASE_CURRENCY=GEL
```

Бот поднимает HTTP-приёмник на `INGEST_HOST:INGEST_PORT`. Снаружи до него
нужно достучаться по HTTPS через reverse proxy, например Caddy:

```
142-93-162-51.sslip.io {
    reverse_proxy 127.0.0.1:8080
}
```

Проверка: `curl https://142-93-162-51.sslip.io/health` → `{"ok": true}`.
Пользователь пишет боту `/autopay` и получает ссылку и инструкцию для iPhone.
Отключить приёмник: `INGEST_ENABLED=0`.
