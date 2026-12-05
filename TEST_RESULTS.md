# TEST_RESULTS — نتایج واقعی تست‌ها و آزمون‌های فقط‌خواندنی

> قاعده: هیچ قابلیتی صرفاً با موفقیت Unit Test «آمادهٔ Production» اعلام نمی‌شود. تست‌های Production این مرحله همگی **Read-only** بوده‌اند؛ هیچ تست تغییردهنده، پیام آزمایشی تلگرام، Restart یا معاملهٔ واقعی انجام نشده است.

## ۱. تست‌های محلی روی `464300c` (محیط `/home/user/titan/.venv` — Python 3.13.18)

زمان اجرای آخرین دور: 2026-12-05 ~04:18 UTC

| ابزار / دستور | نتیجهٔ واقعی | جزئیات |
|---|---|---|
| `ruff check src tests` | **PASS** | `All checks passed!` |
| `mypy src` | **PASS** | `Success: no issues found in 78 source files` |
| `pytest -q` | **177 passed, 6 skipped** در `15.65s` | ۱ هشدار Deprecation از `fastapi/telemetry` (`opentelemetry._logs`) |
| `ruff format --check` (ممیزی قبلی روی همان HEAD) | **FAIL روی 17 فایل** | عمدتاً تست‌های جدید و Migrationهای تاریخی |
| `ruff check migrations` (ممیزی قبلی روی همان HEAD) | **101 خطا (E501/I001)** | Migrationهای اعمال‌شده بازنویسی نمی‌شوند؛ در اصلاح پیکربندی lint تفکیک خواهند شد |

**۶ تست Skip‌شده (نیازمند `TITAN_TEST_PG_URL` روی PostgreSQL یک‌بارمصرف):**
- `tests/unit/test_antispam_postgres.py::...` (۱ مورد)
- `tests/unit/test_lifecycle_postgres.py::...` (۱ مورد)
- `tests/unit/test_selection_postgres.py` (۳ مورد)
- `tests/unit/test_worker_shutdown.py` (۱ مورد)

> **اقدام بدهی تست:** این ۶ تست باید پیش از اولین تغییر تراکنشی/قفل‌گذاری (DB-1) روی یک PostgreSQL 17 یک‌بارمصرف (نه دیتابیس Production) اجرا شوند و همچنین تست‌ها باید داخل ایمیج `Python 3.12` سرور نیز تکرار شوند.

## ۲. تست Migration (SQLite یک‌بارمصرف، خارج از مخزن)
- `alembic upgrade head` → `alembic current` = `5b37d9ac8421`
- `alembic check` → `No new upgrade operations detected` (بدون Schema Drift)
- `alembic downgrade base` → `alembic upgrade head` → موفق؛ فایل `/tmp/titan_migration_audit_*.db` حذف شد و `git status` تمیز ماند.

## ۳. آزمون زندهٔ فقط‌خواندنی Toobit (GETهای عمومی، بدون کلید)

| Endpoint / آزمون | نتیجهٔ واقعی |
|---|---|
| `GET /api/v1/exchangeInfo` | HTTP 200 — ۷۹۹ قرارداد خام: ۲۸۶ غیرکریپتو/RWA، ۵۰۳ پرپچوال کریپتو USDT با متادیتای معتبر، ۱۰ پرپچوال کریپتو غیر-USDT. سقف `REQUEST_WEIGHT` = `3000/min`. |
| `GET /quote/v1/klines` (`limit=5` و `limit=1000`) | HTTP 200 — بدون هدر مصرف وزن در پاسخ مشاهده‌شد. |
| `GET /quote/v1/contract/ticker/24hr` | دارای `t,s,c,h,l,o,b,a,v,qv,op,pc,pcp`؛ `pcp` نسبت است (مثلاً `-0.1541` برای `-15.41%`). بدون `bq/aq` (مقادیر Bid/Ask Qty از `bookTicker` تأمین می‌شود). |
| `GET /quote/v1/openInterest` (بدون `symbol`) | **HTTP 400**: `{"code":-100012,"msg":"Parameter symbol [String] missing!"}` → اندپوینت دسته‌ای وجود ندارد. |
| `GET /quote/v1/openInterest?symbol=BTCUSDT` | **HTTP 400**: `{"code":-100011,"msg":"Not supported symbols"}` → فرمت داخلی `BTCUSDT` در این اندپوینت پذیرفته نیست. |
| `GET /quote/v1/openInterest?symbol=BTC-SWAP-USDT` | **HTTP 200**: `{"openInterestList":[{"size":"54915.529415","symbol":"BTC-SWAP-USDT"}]}` → نماد بومی صرافی صحیح است. |

## ۴. آزمون‌های فقط‌خواندنی روی Production (2026-12-05)
- **Git & ایمیج:** `/opt/titan` تمیز و دقیقاً روی `464300c`؛ Python کانتینر `3.12.16`؛ Alembic روی `5b37d9ac8421`.
- **اتصال به Toobit از Worker:** `market-snapshot` هر دقیقه ۵۱۳ اسنپ‌شات با `open_interest_errors: 0` ثبت می‌کند (مدت ۳۱ تا ۱۲۴ ثانیه).
- **ارسال واقعی Outcome در تلگرام:** پس از آخرین استقرار `464300c` (حدود ۰۱:۴۷ UTC) تا ۰۴:۱۵ UTC **هیچ خطای جدید `SHORT_TERM_OUTCOME`** ثبت نشده است (۱۶۳ Outcome موفق انباشته؛ ۱۵۴ خطای قبلی همگی قدیمی‌تر از آخرین استقرارند).
- **پلن اجرای کوئری‌ها (`EXPLAIN` بدون `ANALYZE`):**
  - `_missing_timeframes`: Parallel Seq Scan روی `market_candles` + Sort + HashAggregate (Cost ≈ 602k).
  - `detect_market_anomalies` (کندل 35m 1m): Parallel Seq Scan روی `market_candles` (Cost ≈ 170k).
- **تأخیر جاب‌ها (۲ ساعت):** `shared-market-data` میانگین `1,080s` / حداکثر `1,191s`؛ ده‌ها Skip با پیام `maximum number of running instances reached (1)`.

## ۵. مواردی که هنوز تست نشده‌اند (نباید انجام‌شده فرض شوند)
- اتصال واقعی WebSocket `trade` به Toobit، معنای فیلد `v`، ۶۰ Trade اولیه (Snapshot/Replay)، سقف Subscription در هر اتصال، و رفتار Reconnect/Gap در سرور.
- اجرای ۶ تست PostgreSQL Skip‌شده.
- سلامت خوانایی فایل‌های `.dump` موجود در `/opt/titan-backups` با `pg_restore --list` و تست Restore کامل.
- تست بار (Soak/Burst)، تست Crash/Restart مسیر Live Monitor، تست Backpressure صف Outbox، و هرگونه Cutover به LAST Price.
