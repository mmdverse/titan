# DEPLOYMENT_LOG — گزارش استقرار و عملیات روی Production

> هیچ رمز، توکن، کلید یا مقدار محرمانه‌ای در این فایل ثبت نمی‌شود. هر ردیف باید بازتاب عملیات واقعی باشد.

## وضعیت فعلی Production (مبنای اندازه‌گیری: 2026-12-05 ~04:15 UTC)

| مورد | مقدار مشاهده‌شده |
|---|---|
| میزبان | Ubuntu 26.04.1 LTS — 1 vCPU / 1,962 MB RAM / 38 GB Disk (17 GB آزاد) — بدون Swap |
| مسیر پروژه | `/opt/titan` |
| Commit مستقرشده | `464300ced9641e2e792d94aa08c294753f95b9bd` (`main`) |
| کانتینرهای فعال | `titan-worker-1` (`titan-worker:latest` = `19c8843bcb43`)، `titan-postgres-1` (`postgres:17-alpine` = `f9cf3e1f0066`)، `titan-redis-1` (`redis:7-alpine` = `7f7d30b7fdd0`) |
| سرویس API/Web | **غیرفعال** (profile `web` بالا نیامده؛ مطابق سیاست Telegram-only) |
| Alembic در دیتابیس | `5b37d9ac8421` (هماهنگ با Head مخزن) |
| RestartCount / OOMKilled | هر سه کانتینر: `0` / `false` |
| فلگ معامله واقعی | `TITAN_TRADING_ENABLED = False` (بدون هیچ تغییری) |
| اعلان‌های تولید | `TRADE_SIGNALS` روشن؛ Short-term روشن (با TFs فعلی `1m,3m,5m,15m,30m,1h,4h` — تغییر داده نشده)؛ `ATL_ALERTS` و `MARKET_ANOMALIES` خاموش |
| بکاپ‌های موجود | `/opt/titan-backups/pre-hotfix-7532401-20261204T180027Z.dump` (404 MB)، `pre-selection-20261204T230516Z.dump` (476 MB)، `pre-selection-20261204T231237Z.dump` (476 MB) — ساختار فایل‌ها در این مرحله با `pg_restore --list` تست نشده است |

---

## رویدادهای این مأموریت

### [2026-12-05 03:55–04:20 UTC] فاز اول — ممیزی و تطبیق فقط‌خواندنی + مستندات طراحی
- **نوع عملیات:** Read-only روی Production + تغییر مستندات در مخزن.
- **تغییر کد اجرایی:** هیچ‌کدام (`src/`, `migrations/`, `Dockerfile`, `docker-compose.yml`, `.env` سرور دست‌نخورده).
- **تغییر روی سرور:** **هیچ‌کدام** — بدون Restart، بدون Migration، بدون نصب پکیج، بدون `ANALYZE`/`VACUUM`، بدون حذف کش/فایل، بدون ارسال پیام تلگرام.
- **کوئری‌های دیتابیس:** تمام خواندن‌ها در `BEGIN TRANSACTION READ ONLY; ... ROLLBACK;` (شمار ردیف کامل روی `market_candles` برای جلوگیری از بار اضافه تکرار نشد؛ رشد جداول با محدودهٔ ایندکسی برآورد شد).
- **Rollback لازم شد؟** خیر (هیچ تغییر وضعیتی روی Production رخ نداد).
- **نتیجه سلامت پس از مشاهده:** سرویس‌ها در همان وضعیت قبلی در حال اجرا؛ خطاهای مشاهده‌شده در لاگ Worker همان Skipهای ناشی از طولانی‌بودن `shared-market-data` و سایر Jobهای اشباع‌شده است.
- **تفاوت باقی‌مانده پس از ثبت مستندات در GitHub:** کامیت مستندات روی `origin/main` قرار می‌گیرد اما روی سرور `git pull` یا Restart انجام نمی‌شود؛ از نظر کد اجرایی `src/`، Migrationها و ایمیج کانتینر، Production و GitHub کاملاً یکسان‌اند. در اولین Deploy واقعی، `/opt/titan` با `git fetch` + `git pull --ff-only` هماهنگ خواهد شد.
- **مرحلهٔ بعدی:** دریافت تأیید مالک برای DB-1 → گرفتن بکاپ تازهٔ تست‌شده → Restore روی PG یک‌بارمصرف → تست Migration/ایندکس‌ها → استقرار مرحله‌ای با Rollback آماده.

---

### [2026-12-05 05:07–07:11 UTC] اجرای مرحله‌ای DB-1، رفع گلوگاه‌های Soak و Clean Slate
- **`05:07:03Z` بکاپ پیش از DB-1:** `/opt/titan-backups/pre_db1_20261205T050703Z.dump` (521MB، `.list` و `.sha256` تأییدشده؛ Restore کامل روی PG17 یک‌بارمصرف در ۱۹۸ ثانیه تست شد). میزبان: حذف 10.85GB Build Cache، Journald ≤200MB، Swap 2GB (`swappiness=10`)، ایمیج `titan-worker:rollback-464300c`.
- **`05:49:58Z` Cutover DB-1 (`b7883fa441ee`):** `alembic upgrade head` (`c8f1a2b3d4e5`) در ۱۷ ثانیه + PG Profile A (پنجرهٔ ری‌استارت PG ≈ ۷ ثانیه). Rollback لازم نشد.
- **`06:18:11Z` (`61177ae2e74e`):** رفع FATALهای `idle_in_transaction` (HTTP خارج از تراکنش) + حذف خواندن مضاعف ۲٬۰۰۰ ردیف + Upsert مشروط + Pool/Cooldown ردیس. نتیجه: ۰ FATAL، ۰ Fallback ردیس، Retention 46.15s.
- **`06:43:23Z` (`322463c8c6f4`):** Memoization پانداس/NumPy موتور کوتاه‌مدت (`py-spy` نشان داده بود 74.73% CPU صرف محاسبات تکراری همگام می‌شد). نتیجه: 207 تست سبز.
- **`07:03:02Z` (`83edabe7fc9f`):** رفع اتصال اضافی کلاینت ردیس با `_eval_lock` + `toobit_max_concurrency=12` + `1m`-first. نتیجه: 0 خطای ردیس.
- **`07:09:03Z` بکاپ پیش از Clean Slate:** `/opt/titan-backups/pre_cleanslate_20261205T070903Z.dump` (172MB، بدون کندل؛ `.list` + `.sha256` سالم). *(تلاش اول `07:07:17Z` به‌دلیل مصرف stdin توسط `docker run -i` پیش از هر تغییر DB متوقف شد.)*
- **`07:11:21Z` Clean Slate (با مجوز مالک):** حذف ۲۴ پیام قدیمی ST در تلگرام (۹ مورد قبلاً موجود نبود)، `TRUNCATE` ۲۸ جدول سیگنال/صف/اسنپ‌شات قدیمی (`signals=0`, `paper_trades=0` تأیید شد؛ `telegram_update_offset` حفظ شد)، بازنشانی آمار Paper، `VACUUM` جداول داغ. حجم DB: **3354MB → 1911MB**؛ آخرین کندل‌های تاریخی/حسابرسی محافظت‌شده دست‌نخورده ماندند. `TITAN_TRADING_ENABLED=false` در تمام مراحل حفظ شد.

---

## الگوی ثبت برای استقرارهای بعدی (از DB-1 به بعد برای هر استقرار تکمیل می‌شود)
- تاریخ/ساعت شروع و پایان (UTC و تهران):
- Commit مبدأ و مقصد + SHA ایمیج قبلی و جدید (`titan-worker:<git-sha>`):
- فایل‌های تغییریافته و Migrationهای اعمال‌شده:
- مسیر فایل بکاپ پیش از تغییر + نتیجهٔ `pg_restore --list` + SHA256:
- وضعیت سیگنال‌های فعال و Outbox پیش از Restart:
- دستورات اجراشده (بدون Secret):
- نتیجهٔ تست سلامت روی سرور (لاگ، تازگی 1m/5m، تأخیر Outbox، CPU/RAM/Disk، `EXPLAIN`):
- آیا Rollback لازم شد؟ (در صورت بله، دقیقاً کدام مرحله و چگونه):
- تأیید نهایی پس از پنجرهٔ پایش ۳۰ دقیقه‌ای:
