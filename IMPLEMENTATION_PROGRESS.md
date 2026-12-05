# IMPLEMENTATION_PROGRESS — وضعیت پیشرفت پیاده‌سازی TITAN

> این سند فقط وضعیت واقعی و اثبات‌شده را ثبت می‌کند. هر مرحله تا زمانی که تست‌های مربوطه در محیط هدف اجرا و نتیجه‌اش ثبت نشده باشد، «کامل» محسوب نمی‌شود.
> آخرین به‌روزرسانی: 2026-12-05 ~04:20 UTC (۰۷:۵۰ به وقت تهران)

## نسخهٔ مرجع و هماهنگی محیط‌ها

| محیط | Commit / نسخه | وضعیت |
|---|---|---|
| GitHub `origin/main` (پیش از این سند) | `464300ced9641e2e792d94aa08c294753f95b9bd` | مبنای ممیزی و طراحی |
| Local `/home/user/titan` | `464300c` + مستندات جدید | Working Tree پیش از این سند تمیز بود |
| Production `/opt/titan` | `464300ced9641e2e792d94aa08c294753f95b9bd` | در حال اجرا با ایمیج `titan-worker:latest` (`19c8843bcb43`)؛ **بدون تغییر/Restart در این مرحله** |

**ناهماهنگی ظاهری روی سرور:** `git status` در `/opt/titan` برچسب `[ahead 16]` نشان می‌دهد، چون ref محلی `origin/main` روی سرور روی `a5e05a1` باقی مانده و `git fetch` انجام نشده است. هیچ کد یا Commit محلی اضافه‌ای روی سرور وجود ندارد؛ `HEAD` سرور دقیقاً با GitHub یکی است. در اولین استقرار بعدی، ابتدا `git fetch origin` و سپس `git status` بررسی می‌شود.

---

## فاز صفر/یک — ممیزی کامل، تطبیق GitHub/Production و طراحی «دیتابیس و منابع»
**وضعیت:** ممیزی و طراحی **انجام شد** (فقط‌خواندنی روی تولید). پیاده‌سازی تغییرات زیرساختی **هنوز شروع نشده است**.

### اقدامات واقعی انجام‌شده
- بررسی ساختار مخزن (۲۴٬۲۴۳ خط Python، ۷۸ فایل منبع تحت Mypy، ۱۸۳ تست جمع‌آوری‌شده، ۸ Migration خطی تا `5b37d9ac8421`).
- اجرای Migration Round-trip روی SQLite یک‌بارمصرف (`upgrade head` → `alembic check` بدون Drift → `downgrade base` → `upgrade head`) و حذف فایل موقت.
- اجرای `ruff check src tests`, `mypy src`, `pytest -q` روی نسخهٔ `464300c` (جزئیات در `TEST_RESULTS.md`).
- اتصال Read-only به Production با `StrictHostKeyChecking=yes` و `SSH_ASKPASS` (بدون قرار دادن رمز در argv/لاگ).
- ثبت سیستم‌عامل (`Ubuntu 26.04.1 LTS`, Kernel `7.0.0-43-generic`)، Docker `29.1.3` (containerd snapshotter)، Python کانتینر `3.12.16` و نسخهٔ بسته‌های نصب‌شده روی سرور.
- خواندن تنظیمات غیرمحرمانهٔ اجرایی Worker (بدون خواندن/چاپ `.env` یا مقادیر Secret)؛ تأیید `environment=production`, `trading_enabled=False`, `telegram_enabled=True`, `db_pool_size=10`, `db_max_overflow=10`.
- خواندن آمار PostgreSQL 17.12 داخل `BEGIN TRANSACTION READ ONLY ... ROLLBACK`: تنظیمات حافظه/I/O/Parallelism، حجم و رشد جدول‌ها، ایندکس‌ها، `pg_stat_checkpointer`، نرخ Cache Hit و Rollback، `EXPLAIN` کوئری‌های داغ (بدون `ANALYZE` روی کوئری‌های سنگین).
- بررسی زندهٔ فقط‌خواندنی API عمومی Toobit (`exchangeInfo`, `klines`, `ticker/24hr`, `openInterest`).
- تولید سند مهندسی «دیتابیس و منابع»: `docs/DATABASE_AND_RESOURCES_DESIGN_FA.md`.

### یافته‌های کلیدی ثبت‌شده (ورودی اصلاحات بعدی)
1. `shared-market-data` به‌طور میانگین **1,080s (~18 دقیقه)** به‌جای <60s طول می‌کشد؛ CPU روی 1 vCPU حدود **95–96%** و Swap صفر است.
2. دو کوئری دقیقه‌ای (`_missing_timeframes` و `detect_market_anomalies`) روی ۵٫۷ میلیون ردیف `market_candles` **Parallel Seq Scan** می‌زنند.
3. PostgreSQL با پیش‌فرض کارخانه (`shared_buffers=128MB`, `random_page_cost=4`, `effective_io_concurrency=1`, `jit=on`, `max_parallel_workers=8` روی ۱ هسته) اجرا می‌شود؛ Cache Hit = **60.86%**.
4. حدود **10.85 GB Build Cache** در containerd و **959 MB** Journald روی دیسک 38 GB اشغال شده است.
5. سه بکاپ دستی `pg_dump` (۴ دسامبر) در `/opt/titan-backups` موجود است، اما بکاپ زمان‌بندی‌شده، تست Restore خودکار و کپی Off-host وجود ندارد.
6. بازهٔ توقف/Restart روی مانیتورینگ: در لحظهٔ بررسی `6 ACTIVE, 8 TP1_HIT, 68 TP2_HIT, 5 NEW` سیگنال کوتاه‌مدت و `0` معاملهٔ Paper باز و `0` رویداد Outbox در انتظار وجود داشت؛ همه در PostgreSQL پایدارند.
7. اندپوینت `openInterest` صرافی `symbol` اجباری با فرمت بومی `BTC-SWAP-USDT` می‌خواهد؛ بنابراین حذف ۵۱۳ درخواست دقیقه‌ای با «یک فراخوانی دسته‌ای» ممکن نیست و باید با چرخش فرکانس/اولویت حل شود.

---

## نقشهٔ فازهای بعدی (برنامه‌ریزی‌شده — اجرا/تست نشده)

| فاز / بسته | محتوا | پیش‌نیاز | وضعیت |
|---|---|---|---|
| **DB-1 (پیش‌نیاز فاز ۲)** | `candle_sync_state`، حذف Seq Scanها، Bulk Upsert + اعتبارسنجی پیش از ذخیره، خارج‌کردن HTTP از تراکنش DB، Pool کوچک Bot، Rate Limiter مشترک Redis، Tuning PG17، چرخش لاگ Docker، Healthcheck، Lockfile و تگ ایمیج SHA، بکاپ خودکار و Swap اضطراری | تأیید مالک برای Restart کوتاه PG و گاردریل‌های میزبان (§۹ سند طراحی) | طراحی‌شده؛ در انتظار مجوز اجرا |
| **فاز ۲ — Live Market Data & Candle Engine** | اتصال Shadow سپس عملیاتی WS `trade` برای تمام Futures کریپتو، Shard Health/GAP، ساخت کندل canonical 1m و تجمیع/تطبیق HTF، تفکیک نقش‌های `live/analytics/notifier` | DB-1 + آزمون پروتکل WS Toobit + تصمیم بودجهٔ VPS | شروع‌نشده |
| **فاز ۳ — Signal Engine & BEST** | صف تحلیل Idempotent، Snapshot سازگار MTF، حفظ دقیق پنجرهٔ ۵ دقیقه‌ای، ۳ برتر هر جهت، Tie-break و کوتاه‌کردن Lock انتخاب | فاز ۲ + Foundation تراکنشی Outbox + تأیید سیاست‌های BEST سند فنی | شروع‌نشده |
| **فاز ۴ — Live Trade Monitor (ALL & LAST)** | `MonitorRegistry`، Evaluator مبتنی بر `trade` با `Decimal`، Adapterهای مستقل ShortTerm/Signal/PaperTrade، ثبت `AMBIGUOUS` در Gap | فاز ۲ + Outbox اتمیک (فاز ۵ پایه) + تصمیم مالک دربارهٔ Break-even و Gap | شروع‌نشده |
| **فاز ۵ — Lifecycle & Notification Outbox** | Intent اتمیک per-event/per-chat، Lease/Fencing، تاریخچهٔ Attempt، تفکیک `UNKNOWN/RETRYABLE/PERMANENT_FAILURE`، Reply امن به پیام اصلی | Schema Review طبق سند فنی | شروع‌نشده (بخش اتمیک پیش از Cutover فاز ۴ لازم است) |
| **DB-3 (موازی فاز ۶)** | پارتیشن‌بندی ماهانهٔ `market_candles` با PK طبیعی، آرشیو Parquet+Zstd با Manifest/Restore Test و کپی Off-host | پایداری DB-1/DB-2 + تأیید سیاست Retention Hot | طراحی‌شده |
| **فاز ۶ و ۷ — فشار، پایداری و تحویل** | Replay، Shadow بدون پیام، تست Crash/Restart/قطعی، Canary و اعتبارسنجی نهایی Production | گذر از دروازه‌های فازهای ۲–۵ | شروع‌نشده |

## تصمیم‌های باز منتظر مالک (از سند فنی پیوست و سند دیتابیس)
- تصمیمات §۹ `docs/DATABASE_AND_RESOURCES_DESIGN_FA.md` (اجرا/Restart DB-1، مقصد بکاپ Off-host، سقف Hot برای 1m/3m، جداول بازنشستهٔ `floor_*`، ارتقای VPS).
- تصمیمات §۱۱ سند فنی بازطراحی (حفظ یا حذف انتقال SL به Entry پس از TP1 در `PaperTrade`، سیاست Gap/`AMBIGUOUS`، تعریف دقیق دامنهٔ ALL، جایگزینی رتبهٔ بعدی در BEST هنگام ابطال پیش از ارسال، شرط ورود در محدوده پیش از ارسال، PnL در جهش قیمت، سیاست Timeout نامعلوم تلگرام). **تا اعلام نظر مالک، هیچ‌کدام از رفتارهای معاملاتی/استراتژیک فعلی تغییر داده نمی‌شوند.**
