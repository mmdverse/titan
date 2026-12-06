# TEST_RESULTS — نتایج واقعی تست‌ها و آزمون‌های فقط‌خواندنی

> **Historical / point-in-time:** This document includes dated observations and plans, not verified current production state or current code behavior. For current code documentation see [project handbook](docs/PROJECT_HANDBOOK_FA.md).

> قاعده: هیچ قابلیتی صرفاً با موفقیت Unit Test «آمادهٔ Production» اعلام نمی‌شود. در مرحلهٔ تاریخی ۵ دسامبرِ ابتدای این سند، تست‌های Production فقط‌خواندنی بودند؛ مراحل بعدی در انتهای سند جداگانه ثبت شده‌اند.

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

---

## ۶. آزمون کامل PostgreSQL 17 + Redis 7 یک‌بارمصرف و Soak گرم Production (2026-12-05)

### ۶.۱. وضعیت گرم Production روی `83edabe7fc9f` (پس از Clean Slate ساعت `07:11:21Z`)
| شاخص | مقدار واقعی | توضیح |
|---|---|---|
| Warm Cache Hit (دلتای ۶۰ ثانیه در `08:31Z`) | **93.65%** (26,334 hit / 1,785 read) | عدد تجمعی ۸۴.۷۸٪ شامل خواندن سرد TRUNCATE/VACUUM ساعت ۰۷:۱۱ بود. |
| SMD تک‌فریم `1m` بدون رقابت (`07:44:23Z`) | **18.24s** | ۵۱۳ قرارداد، `failed=0`. |
| SMD میانگین ۳۴ اجرا (`07:14:30–07:55Z`) | avg **49.59s** / p95 **83.04s** / max **179.88s** | برخورد همهٔ Jobها در `:23` (لنگر بوت) + ۵۱۳ HTTP اضافه برای `3m`/`5m` در لین NORMAL. |
| تأخیر بستن `1m` BTC (`07:55:15Z`) | **75.3s** | شروع SMD در `:23` + رقابت CPU/سمافور با `short-term-signals`. |
| FATAL / `idle_in_transaction` / `Too many connections` پس از `07:11:30Z` | **0** | Tracebackهای پیش از `07:11:21Z` مربوط به `CancelledError` خاموش‌شدن کنترل‌شدهٔ اسکجولر بودند. |
| اعداد پس از Clean Slate (`07:55Z`) | `st_signals=228`, `deliveries=53`, `signals=0`, `paper_trades=0`, DB=`1930 MB` | — |
| بازهٔ `08:10–08:30Z` | SMD تا ۲۷۴s / ۱۱۰ skip | هم‌زمان با ۴ اجرای سوییت تست PG/Redis یک‌بارمصرف روی همان ۱ vCPU؛ کانتینرها/ایمیج/شبکهٔ تست بلافاصله حذف شدند. **نتیجه:** اجرای سوییت کامل PG/Redis نباید هم‌زمان با Soak Production روی ۱ vCPU انجام شود. |

### ۶.۲. گیت نهایی روی کانتینرهای ایزوله PG17 + Redis 7 (Python 3.12.16 — `08:35Z`)
- **Migration:** `alembic upgrade head` از دیتابیس کاملاً خالی تا `d9e1f2a3b4c5 (head)` موفق.
- **Schema Drift:** `compare_metadata(Base.metadata)` → **`DRIFT_COUNT: 0`** روی تمام جدول‌ها و ایندکس‌ها (از جمله ایندکس جزئی `ix_st_sub_awaiting_deadline`).
- **Downgrade/Upgrade:** `alembic downgrade c8f1a2b3d4e5` → تعداد جداول تعاملی = `0` و `short_term_signals`/`market_candles` سالم → `alembic upgrade head` موفق.
- **Static checks:** `ruff check src tests` + `ruff --select E9,F63,F7,F82` روی مایگریشن جدید + `mypy src` (۸۲ فایل) → **همه سبز**.
- **Pytest کامل (بدون هیچ Skip):** **`226 passed, 0 failed, 0 skipped` در 95.56s** (شامل تست‌های PG هم‌زمانی انتخاب، ضداسپم، Lifecycle، Shutdown، پلن‌های LATERAL، Rate Limiter Lua ردیس، و رقابت دو کلیک هم‌زمان روی `FOR UPDATE` که یک باگ واقعی بازگشت `ALREADY_CLOSED` به‌جای `ALREADY_ENTERED` در فاز ۳ را گرفت و رفع شد).
- **ضمانت نبود قفل DB هنگام HTTP:** تست `dispatch_interactive_events` در لحظهٔ `editMessageText` و `sendMessage` مقدار `pool.checkedout()` را اندازه گرفت → **`[0, 0]`**.

### ۶.۳. گیت نهایی و Soak تمیز روی نسخهٔ جاری `cbaa9c8d79ab` (`10:50:00Z` → `11:03:00Z` — بدون هیچ بار تست جانبی)
- **گیت PG17 + Redis 7 یک‌بارمصرف (Py3.12):** **`231 passed, 0 failed, 0 skipped` در 105.47s** (`PYTEST_EXIT=0`)، فقط ۱ DeprecationWarning کتابخانهٔ `opentelemetry` و **۰ SAWarning**؛ `DRIFT_COUNT=0`؛ `ruff` + `mypy` (۸۲ فایل) سبز. شامل تست هم‌ارزی بیت‌اکزکت `as_dict()` خلاصهٔ SQL/Index-Only با مرجع پایتون، تأیید پلن `Index Only Scan`، بازیابی فوری قفل مالک مُرده پس از قطع سشن (`aclose` بدون `release`)، و جلوگیری از Re-entrancy یک Manager.
- **پایداری:** `errors_since_boot = 0` (۰ FATAL / ۰ lock timeout بیرونی / ۰ Traceback)؛ سشن `titan-job-locks` = ۱ اتصال `idle` سالم؛ اجرای هم‌زمان Bootstrap و Cron صفر شد.
- **CPU و حافظهٔ PG:** CPU کانتینر `titan-postgres-1` از **39.8% به 15.1%** کاهش یافت؛ `UPDATE contracts SET data_quality_score` = ۱٬۳۲۹ فراخوانی با میانگین **0.22ms** (جمعاً **0.30s** در ۱۳ دقیقه، در برابر ۲۵٬۸۳۶ فراخوانی و ۷۸.۱s پیش از اصلاح). کوئری‌های ۲٬۰۰۰ ردیفی پایتونی و ORM کامل کندل = **0 فراخوانی**.
- **تازگی داده و SMD:**
  - Warm Cache Hit دلتای ۱۳ دقیقه = **92.79%** (3,973,868 hit / 308,602 read).
  - اجرای `1m` بدون رقابت (`10:59:02`): **15.52s** (و در موج قبلی **13.95s**) — عبور از گیت <۲۰s در غیاب Job سنگین هم‌زمان. میانگین کل ۸ اجرای SMD در پنجره = 64.73s (`failed=0` در ۷ اجرا؛ ۱ اجرا با `failed=4` به‌دلیل رقابت CPU با `core-intelligence` که به‌صورت ایزوله ثبت شد و کل Job سبز ماند). `http_saved=513` در هر چرخهٔ `3m`/`5m`.
  - تأخیر بسته‌شدن `1m` BTC (۵۱ نمونهٔ ۱۵ثانیه‌ای): میانهٔ **47.8s**، در دقایق بدون `core-intelligence` **13.2–21.6s**، اما **p95 = 150.8s** (گیت p95 <15s هنوز محقق نشده).
  - **ریشهٔ قطعی p95 باقی‌مانده روی 1 vCPU:** Job `core-intelligence` هر ۵ دقیقه در `:16` به‌طور میانگین **91.75s** پردازندهٔ تک‌هسته را ۱۰۰٪ اشغال می‌کند (هم‌زمان با اجراهای SMD ساعت `10:51:02`=147.75s، `10:56:02`=107.84s و `11:01:02`)؛ `short-term-signals` نیز میانگین 50.65s طول می‌کشد. رسیدن پایدار به p95 <15s روی ۱ vCPU نیازمند تصمیم مالک دربارهٔ (الف) کاهش فرکانس `core-intelligence` تا زمان فعال‌بودن `TRADING_ENABLED=false`، (ب) بازفازبندی آن به ثانیهٔ خلوت `:50`، یا (ج) ارتقای VPS به ۲ vCPU است.
- **نکتهٔ بهره‌برداری ثبت‌شده:** اجرای سوییت کامل PG/Redis یک‌بارمصرف روی همان VPS تک‌هسته‌ای، پنجرهٔ Soak Production را آلوده می‌کند (تا ۳ برابر زمان Job و QueuePool timeout)؛ سنجش پس از استقرار باید همیشه در بازهٔ بدون بار تست انجام شود.

### ۶.۴. Soak تمیز پس از بازفازبندی `core-intelligence` روی `00248a633725` (`23:19:00Z` → `23:32:00Z`)
| شاخص | پیش از بازفازبندی (`1-59/5 :16`) | پس از بازفازبندی (`3-59/5 :40`) | تغییر |
|---|---|---|---|
| Warm Cache Hit (دلتای ۱۳ دقیقه) | 92.79% | **94.94%** (7,597,860 hit / 404,568 read) | +۲.۱۵ واحد درصد |
| SMD میانگین / p95 | 64.73s / 133.78s (یک اجرا با `failed=4`) | **45.56s** / 99.36s (**هر ۱۰ اجرا `failed=0`**) | **−۲۹.۶٪** میانگین، صفر خطای نماد |
| SMD تک‌فریم `1m` خلوت | 13.95s / 15.52s | **14.86s / 15.32s / 15.53s** | پایدار <۲۰s در ۴ دقیقه از هر ۵ دقیقه |
| تأخیر بسته‌شدن `1m` BTC (میانه / p95 / max) | 47.8s / 150.8s / 180.9s | **47.3s / 118.0s / 132.0s** | **−۲۱.۸٪** در p95 |
| `asset-scoring` میانگین | 30.34s | **13.39s** | −۵۵.۹٪ |
| `market-snapshot` / `atl-monitor` میانگین | 25.52s / 26.21s | **17.19s / 9.21s** | −۳۲.۶٪ / −۶۴.۹٪ |
| `short-term-signals` میانگین | 50.65s | **39.29s** | −۲۲.۴٪ |
| `strategy-signals` / `market-overview` میانگین | 9.48s / 15.52s | **0.34s / 0.26s** | حذف انتظار صف CPU/قفل |
| `UPDATE contracts SET data_quality_score` | 1,329 calls / 0.30s | **1,019 calls / 0.18s** (mean 0.18ms) | پایدار |
| خطاهای بوت تا پایان پنجره | 0 | **0** | — |

- **توضیح باقی‌ماندهٔ p95 = 118s:** ۴ چرخه از هر ۵ چرخهٔ SMD (`m=0,1,2,3`) کاملاً بدون `core-intelligence` اجرا می‌شوند. فقط چرخهٔ `m=4 :02` (`23:24:02`=99.58s و `23:29:02`=79.51s) با بخشی از اجرای ~۸۵ ثانیه‌ای `core-intelligence` (`m=3 :40` → `m=5 :05`) و `short-term-signals` در `:26` هم‌زمان می‌شود. با حفظ دورهٔ ۵ دقیقه (انتخاب مالک)، عبور از گیت p95 <15s روی ۱ vCPU از نظر فیزیکی ممکن نیست و نیازمند کاهش فرکانس آن Job یا VPS ۲ هسته‌ای است.

## ۲۰۲۶-۱۲-۰۶ — execution guardrails (`3c1ebbc`)
- local Python 3.13: 233 passed، 11 skipped (PostgreSQL/Redis موقت برای این اجرا پیکربندی نشده بود). تست هدفمند 19 passed؛ Ruff و Mypy موفق.
- گپ/ترتیب/کندل ناقص/قیمت ناسازگار رد می‌شوند؛ هزینه بستن اجباری در equity نهایی لحاظ می‌شود؛ fingerprint به context حساس است و generate به ردیف آینده دسترسی مستقیم ندارد. `prepare` کل داده را می‌بیند: این تست‌ها اثبات عدم lookahead همهٔ featureها نیستند.
- اجرای پیشین 240 passed روی PG/Redis موقت مربوط به commit قبلی بود؛ به‌عنوان نتیجهٔ integration تغییر جدید گزارش نمی‌شود.

### Повторный полный integration run / اجرای مجدد یکپارچه — ۲۰۲۶-۱۲-۰۶
کد `3c1ebbc` (مخزن `6438564`) با PostgreSQL 17 و Redis 7 یک‌بارمصرف، schema تازه تا `d9e1f2a3b4c5`، از طریق SSH با کلید میزبان تأییدشده: **244 passed, 0 failed, 0 skipped** در 240.48 ثانیه؛ Python تست 3.13. تست‌ها دادهٔ Production را استفاده نکردند. کانتینرهای موقت و تونل پس از اجرا حذف شدند؛ worker، PostgreSQL و Redis تولید در بررسی لحظه‌ای healthy بودند. این نتیجه آزمون سرتاسری زندهٔ تلگرام، بار/soak بلندمدت یا اعتبار آماری استراتژی‌ها نیست.

### تست اصلاح حذف timeout — ۲۰۲۶-۱۲-۰۶
- اجرای کامل با PostgreSQL 17 و Redis 7 موقت: **247 passed, 0 skipped**؛ بعد از آن تست اختصاصی سازگاری JSON و retry روی PostgreSQL اضافه شد و کل فایل interactive با سرویس PG: **16 passed**. Ruff و Mypy موفق.
- Telegram در تست‌ها mock بود؛ موفقیت واقعی حذف هر پیام یا علت همهٔ موارد گزارش‌شده توسط مالک از این تست‌ها ثابت نمی‌شود.

### مشاهدهٔ زنده پس از استقرار `78a9fa8`
در ساعت ۱۸:۰۱:۱۲ UTC دو پیام واقعی منقضی بدون پاسخ پردازش شدند؛ job خروجی `expired=2`, `telegram_deleted=2`, `retry=0` و ثبت `DELETED` برای دو اشتراک داشت. این مشاهده به پاسخ API تلگرام محدود است و همهٔ سناریوهای خطای شبکه را پوشش نمی‌دهد.

### لحن پیام‌ها — ۲۰۲۶-۱۲-۰۶
تمام تست‌ها با PostgreSQL 17 و Redis 7 موقت و ایزوله: **251 passed, 0 skipped**. Ruff، Mypy و آزمون‌های متن، مقادیر قیمت/SL/TP، وضعیت نامشخص و callbackها موفق بودند. مقایسهٔ ساختاری AST چهار فایل تولید متن، پس از بی‌اثرکردن رشته‌های فارسی، تفاوتی در منطق نشان نداد. Telegram در تست‌ها mock بود.
