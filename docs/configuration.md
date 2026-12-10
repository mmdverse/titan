# پیکربندی و توسعه

## تنظیمات اصلی

تنظیمات برنامه در `src/titan/core/config.py` تعریف شده‌اند و متغیرهای محیطی پیشوند `TITAN_` دارند. از جمله:

- `TITAN_DATABASE_URL` و `TITAN_REDIS_URL`: اتصال پایگاه داده و محدودکنندهٔ نرخ؛ شامل اعتبارنامه هستند و نباید چاپ یا commit شوند.
- `TITAN_TELEGRAM_ENABLED`، `TITAN_TELEGRAM_BOT_TOKEN` و `TITAN_TELEGRAM_CHAT_IDS`: تنظیم ارسال تلگرام؛ دسترسی ربات و فعال بودن دستهٔ اعلان در DB نیز اهمیت دارند.
- `TITAN_SHORT_TERM_SCAN_INTERVAL_SECONDS` و `TITAN_SHORT_TERM_MAX_CONTRACTS`: فاصلهٔ اسکن و سقف قراردادها؛ سقف واقعی از محیط فعال خوانده می‌شود.
- `TITAN_MARKET_DATA_SYNC_INTERVAL_SECONDS`: فاصلهٔ همگام‌سازی دادهٔ مشترک.
- `TITAN_TRADING_ENABLED`: باید false باشد؛ این نسخه قابلیت مسیریابی سفارش واقعی ندارد.

مقادیر پیش‌فرض در کد با تنظیمات مستقر ممکن است متفاوت باشند. تنظیمات short-term و دسته‌های اعلان علاوه بر محیط در PostgreSQL هم نگهداری می‌شوند. تغییر آن‌ها می‌تواند رفتار عملیاتی را تغییر دهد و باید کنترل‌شده و قابل بازگشت باشد.

## توسعه و تست

Python 3.12 یا بالاتر و محیط جداگانه لازم است:

```bash
python -m venv .venv
. .venv/bin/activate
pip install -e '.[dev]'
pytest -q
ruff check src tests
mypy src
```

برای تست‌های نیازمند PostgreSQL و Redis از سرویس‌های **موقتی و ایزوله** استفاده کنید؛ هرگز آدرس DB تولید را در متغیرهای تست قرار ندهید، چون بعضی تست‌ها داده‌ها را پاک می‌کنند. تست واحد یا بک‌تست مثبت تضمین عملکرد آینده یا اجرای واقعی نیست.

## مسیرهای مهم کد

- `src/titan/exchange/toobit/`: اتصال عمومی صرافی و محدودیت نرخ.
- `src/titan/modules/market_data/` و `universe/`: جمع‌آوری و طبقه‌بندی بازار.
- `src/titan/modules/sniper/` و `short_term/`: ارزیابی الگو و چرخهٔ عمر سیگنال.
- `src/titan/modules/atl/`: تاریخچه و رویدادهای کف.
- `src/titan/modules/notifications/`: قالب‌ها، تلگرام و delivery.
- `src/titan/workers/`: زمان‌بندی و اجرای jobها.
- `src/titan/db/` و `alembic/`: مدل داده و migrationها.
