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
INGEST_PORT=8091
BASE_CURRENCY=GEL
```

Бот поднимает HTTP-приёмник на `INGEST_HOST:INGEST_PORT` (только локально).
iPhone шлёт `POST /ingest` с заголовком `Authorization: Bearer <ключ>`:
ключ в заголовке, а не в URL, поэтому не попадает в логи прокси.
Принимает оплаты Apple Pay (`{"amount": "...", "merchant": "...", "card": "..."}`) и банковские SMS (`{"sms": "...", "sender": "..."}`) с защитой от дублей между ними.
Если порт занят, бот пишет ошибку в лог и работает без приёмника.

Снаружи — HTTPS через nginx, например `/etc/nginx/sites-available/budgetbot`:

```nginx
limit_req_zone $binary_remote_addr zone=budget_ingest:1m rate=30r/m;

server {
    listen 80;
    server_name 142-93-162-51.sslip.io;

    location = /ingest {
        access_log off;
        limit_req zone=budget_ingest burst=10 nodelay;
        client_max_body_size 16k;
        proxy_pass http://127.0.0.1:8091;
    }

    location = /health {
        access_log off;
        proxy_pass http://127.0.0.1:8091;
    }

    location / {
        return 404;
    }
}
```

Сертификат: `certbot --nginx -d 142-93-162-51.sslip.io` (добавит HTTPS и редирект).

Проверка: `curl https://142-93-162-51.sslip.io/health` → `{"ok": true}`.
Пользователь пишет боту `/autopay` и получает адрес, ключ и инструкцию для iPhone.
Отключить приёмник: `INGEST_ENABLED=0`.
