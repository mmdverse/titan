# طراحی مهندسی‌شدهٔ راهکار دیتابیس و منابع TITAN (حل مسئلهٔ ۵)

> **Historical / point-in-time:** This document includes dated observations and plans, not verified current production state or current code behavior. For current code documentation see [project handbook](PROJECT_HANDBOOK_FA.md).

- **نسخهٔ مبنای کد و تولید:** `464300ced9641e2e792d94aa08c294753f95b9bd` (`main`)
- **تاریخ:** ۵ دسامبر ۲۰۲۶
- **وضعیت این سند:** طراحی مهندسی مبتنی بر اندازه‌گیری مستقیم Production (فقط‌خواندنی). **هنوز هیچ Migration، تغییر تنظیم PostgreSQL، Restart، حذف فایل یا تغییر فلگی روی سرور انجام نشده است.**
- **قیدهای غیرقابل‌مذاکره:** فقط Futures کریپتو روی Toobit؛ بدون معاملهٔ واقعی (`trading_enabled=False`)； حفظ کامل کیفیت و تاریخچهٔ داده (هیچ حذف غیرقابل‌بازگشتی بدون بکاپ تست‌شده و مجوز صریح مالک)； حفظ معماری **BEST / ALL / LAST**؛ عدم دخالت در `camaclift`، Nginx و سرویس‌های خارج از TITAN.

---

## ۱. خط پایهٔ واقعی اندازه‌گیری‌شده روی Production

تمام اعداد زیر در ۵ دسامبر ۲۰۲۶ حدود ۰۴:۰۰ تا ۰۴:۱۵ UTC مستقیماً از سرور خوانده شدند.

### ۱.۱. میزبان و سیستم‌عامل
| مؤلفه | مقدار واقعی | پیامد مهندسی |
|---|---|---|
| OS / Kernel | Ubuntu 26.04.1 LTS، Kernel `7.0.0-43-generic` | مدرن؛ NTP (`chrony`) فعال است. |
| Docker | Engine `29.1.3`، Compose `2.40.3`، Storage Driver `overlayfs` با **containerd snapshotter** | ایمیج‌ها و BuildKit cache در `/var/lib/containerd` ذخیره می‌شوند (نه `/var/lib/docker`). |
| CPU | **1 vCPU** — مصرف `us=95–96%`، `id=0%`، Load ≈ `1.4` | ظرفیت بیکاری صفر؛ هر کار اضافه مستقیماً تأخیر سایر Jobها را زیاد می‌کند. |
| RAM | **1,962 MB** کل، ~931 MB Available، **Swap = 0** | نبود Swap + نبود `mem_limit` کانتینرها = ریسک OOM کل سیستم در جهش حافظه. |
| دیسک | **38 GB** روی `/dev/vda1` — **22 GB مصرف، 17 GB آزاد (57%)**؛ Inode مصرف 12% | فضای آزاد برای رشد بدون‌سقف کندل‌ها و نگهداری بکاپ کافی نیست. |
| `/var/lib/containerd` | **11 GB** — طبق `docker system df` حدود **10.85 GB Build Cache بلااستفاده** | ~۲۸٪ کل دیسک صرف کش ساخت ایمیج شده است. |
| `journald` | **959 MB** بدون سقف اختصاصی TITAN | قابل محدودسازی به 200 MB. |
| `/opt/titan-backups` | **3 فایل `pg_dump` دستی (1.4 GB)** آخرین مورد `2026-12-04 23:14 UTC` | بکاپ زمان‌بندی‌شده، تست Restore خودکار و **کپی خارج از سرور (Off-host) وجود ندارد**. |
| `/opt/titan/data/titan.db` | **569 MB** SQLite متعلق به ۲ دسامبر | بلااستفاده در تولید؛ نباید بدون تأیید حذف شود. |
| لاگ کانتینرها | `json-file` با `{}` (بدون `max-size`/`max-file`) — فعلاً ~2.4 MB | در بلندمدت یا یک حلقهٔ خطا می‌تواند دیسک را پر کند. |
| سیاست Restart Worker | `restart: "on-failure:3"` و `healthcheck: disable: true` | بعد از ۳ کرش متوالی Worker **کاملاً می‌میرد** و گیر کردن Event Loop هم تشخیص داده نمی‌شود. |

### ۱.۲. ناهماهنگی‌ها و تفاوت‌های GitHub ↔ سرور (فاز اول)
1. **کد یکسان است:** هر دو روی `464300ced9641e2e792d94aa08c294753f95b9bd` هستند و Working Tree هر دو تمیز است (`git diff` خالی).
2. **Ref ریموت روی سرور قدیمی است:** `git status` سرور `[ahead 16]` نشان می‌دهد چون `origin/main` کش‌شده روی سرور روی `a5e05a1` مانده و روی سرور `git fetch` انجام نشده است. هیچ کامیت محلی اضافه‌ای روی سرور وجود ندارد (`HEAD == origin/main@GitHub == 464300c`).
3. **نسخهٔ Python:** محیط محلی ممیزی `Python 3.13.18` است، اما کانتینر تولید `Python 3.12.16` (`python:3.12-slim`) اجرا می‌کند. `target-version = "py312"` در Ruff درست است، اما تست نهایی باید روی همان ایمیج `py3.12` سرور هم اجرا شود.
4. **Build غیرقطعی (Non-reproducible):** `Dockerfile` با `pip install .` بدون Lockfile بیلد می‌شود. نسخه‌های فعلی سرور: `SQLAlchemy 2.1.10`, `asyncpg 0.32.0`, `httpx 0.29.0`, `websockets 15.0.1`, `pandas 2.3.3`, `numpy 2.5.5`, `redis 6.4.0`, `pydantic 2.14.4`. بیلد مجدد در آینده می‌تواند نسخه‌های متفاوتی بگیرد؛ همچنین ایمیج فقط تگ `:latest` دارد و نسخهٔ قبلی برای Rollback فوری نگه داشته نشده است.
5. **بازمانده‌های `floor` در تنظیمات:** موتور `floors` از کد حذف شده، اما `floor_*` در `core/config.py` هنوز وجود دارد و مقدار `TITAN_FLOOR_HISTORY_BARS` (`600`) هنوز به‌عنوان `target_bars` دریافت کندل مشترک استفاده می‌شود (`workers/jobs.py:402`) — بدهی نام‌گذاری که باید بدون تغییر مقدار پیش‌فرض اصلاح شود.

### ۱.۳. وضعیت PostgreSQL 17.12 و رشد داده
- **تنظیمات ۱۰۰٪ پیش‌فرض کارخانه** (مشاهده‌شده با `pg_settings`):
  - `shared_buffers = 128MB` (برای دیتابیس 3.2 GiB بسیار ناچیز → **Cache Hit = 60.86%** و **2.75 TB Block Read** در ~۲ روز).
  - `effective_cache_size = 4GB` (بیش از ۲ برابر RAM واقعی سرور!).
  - `random_page_cost = 4` و `effective_io_concurrency = 1` (مقادیر دیسک چرخان HDD روی VPS با NVMe/SSD).
  - `max_parallel_workers = 8` و `max_parallel_workers_per_gather = 2` روی **۱ هسته** (رقابت تخریبی پردازه‌ها روی یک CPU).
  - `jit = on` (هزینهٔ کامپایل LLVM برای کوئری‌های کوتاه OLTP اغلب بیشتر از خود اجرا است).
  - `idle_in_transaction_session_timeout = 0`, `statement_timeout = 0`؛ افزونهٔ `pg_stat_statements` نصب نیست.
  - `autovacuum_vacuum_scale_factor = 0.2` (برای `market_candles` یعنی تا ~۱٫۱۴ میلیون ردیف مرده صبر می‌کند).
- **اتصالات:** Worker یک Engine (`pool_size=10 + max_overflow=10 = 20`) و Thread تلگرام یک Engine مستقل دیگر (۲۰ اتصال دیگر) می‌سازند → تا **۴۰ اتصال اپلیکیشن** + اتصالات مدیریتی. در لحظهٔ اوج، ۱۰ اتصال به‌مدت ۲۶–۳۷ ثانیه `idle in transaction` بودند چون درخواست HTTP به Toobit داخل Session باز دیتابیس انجام می‌شود.
- **نرخ Rollback:** `383,860 / (501,777 + 383,860) ≈ 43.3%` (Deadlock = 0). نیازمند لاگ‌گیری هدفمند پس از فعال‌سازی `pg_stat_statements`/لاگ خطا برای تفکیک Rollbackهای Savepoint/رقابتی از خطاهای واقعی.
- **Checkpointer (PG17):** `num_timed=815`, `num_requested=3` — checkpointها عمدتاً بر اساس تایمر ۵ دقیقه‌ای هستند، نه پرشدن WAL.

#### حجم و رشد جداول اصلی
| جدول | ردیف زندهٔ تخمینی | حجم کل / ایندکس | رشد ۲۴ ساعتهٔ اندازه‌گیری‌شده | وضعیت Retention / ایندکس |
|---|---:|---:|---:|---|
| `market_candles` | 5,711,294 | 1,463 MB / 508 MB | بوت‌استرپ + پایدار (محاسبه در §۲) | **حذف کندل ممنوع/خاموش**؛ ۹٬۶۱۱ Seq Scan انجام شده |
| `market_tickers` | 1,082,722 | 333 MB / 68 MB | ~300–500k ردیف/روز | نگهداری ۱۴ روزه در کد هست ولی **ایندکس `observed_at` ندارد** (DELETE روز ۱۴ام Seq Scan می‌زند) |
| `floor_levels` + `floor_alerts` + `floor_alert_events` | ~504k | **~555 MB** | متوقف (موتور بازنشسته) | دست‌نخورده؛ فقط با تأیید مالک آرشیو شود |
| `atl_historical_candles` | 433,771 | 211 MB / **141 MB** | فقط هنگام Backfill | ایندکس `ix_atl_history_lookup` **۱۰۰٪ زائد** (پیشوند `uq_atl_history...` است) |
| `data_quality_reports` | 292,690 | 147 MB / 8.8 MB | **48,743 ردیف/روز (~25 MB/روز)** | **بدون Retention** و بدون ایندکس `observed_at` |
| `open_interest_history` | 1,080,913 | 146 MB / 76 MB | تا ~500k ردیف/روز | **بدون Retention**؛ ۵٬۸۳۵ Seq Scan؛ ایندکس `(contract_id)` زائد است؛ ایندکس `observed_at` ندارد |
| `orderbook_snapshots` | 105,800 | 142 MB / 4 MB | Top-200 هر ۵ دقیقه | نگهداری ۳ روزه؛ `ix_orderbook_snapshots_observed_at` موجود است |
| `asset_scores` | 267,048 | 101 MB / 10 MB | **55,330 ردیف/روز (~21 MB/روز)** | **بدون Retention** |
| `asset_rankings` | 267,048 | 42 MB / 10 MB | **55,330 ردیف/روز (~9 MB/روز)** | **بدون Retention** |
| `market_regimes` | 108,204 | 64 MB / 4.2 MB | **8,858 ردیف/روز (~5 MB/روز)** | **بدون Retention** |
| `job_runs` | 18,298 | 49 MB / 1.2 MB | **5,951 ردیف/روز (~16 MB/روز)** | **بدون Retention**؛ JSON حجیم در `details` |
| `telegram_deliveries` | 2,069 | 2 MB / 352 kB | صدها ردیف/روز | **۴٬۵۰۶ Seq Scan** در برابر ۲٬۷۸۵ Index Scan (نبود ایندکس Retry) |

### ۱.۴. سه کوئری تخریب‌گر در هر دقیقه (اثبات‌شده با کد و `EXPLAIN`)
1. **`_missing_timeframes` (`workers/jobs.py:283-308`):** در **هر اجرای `shared-market-data`** (حتی وقتی هیچ تایم‌فریمی Due نیست!) روی کل تاریخچهٔ کندل‌ها `COUNT(DISTINCT contract_id)` + Join با `contracts` + `GROUP BY timeframe` می‌زند. `EXPLAIN` تولید: **Parallel Seq Scan + Sort + HashAggregate (Cost ~602,000)**. با رشد جدول، این کوئری خطی کندتر می‌شود در حالی که خروجی آن فقط ۸ عدد است!
2. **`_overdue_market_timeframes` (`workers/jobs.py:311-376`):** هر دقیقه تا **۵٬۰۰۰ ردیف `JobRun`** را با JSON کامل `details` از دیتابیس می‌خواند و در Python پارس می‌کند تا آخرین موفقیت هر تایم‌فریم را پیدا کند.
3. **`detect_market_anomalies` (`monitoring/anomalies.py:61-85`):** هر دقیقه:
   - `WHERE timeframe='1m' AND is_closed AND open_time >= now-35m` → چون ایندکس موجود `(contract_id, timeframe, open_time)` با `contract_id` شروع می‌شود، کل ۵٫۷ میلیون ردیف **Parallel Seq Scan** می‌شود (Cost ~170,000).
   - `WHERE OpenInterestHistory.observed_at >= now-2h` → بدون ایندکس زمانی، **Seq Scan** روی ۱٫۰۸ میلیون ردیف.
4. **`sync_candles` (`collector.py:385-430`):** در هر Refresh عادی حداقل **دو بار** تا `max(target_bars, 2000)` ردیف ORM از `market_candles` برای تک‌تک ۱٬۵۳۹ جفت `(قرارداد، تایم‌فریم)` می‌خواند (میلیون‌ها آبجکت ORM در دقیقه) و هر بار یک `DataQualityReport` با JSON درج می‌کند.
5. **`capture_market_snapshot` (`market_snapshot.py:94-107`):** ۵ اندپوینت دسته‌ای + **۵۱۳ درخواست جداگانهٔ `openInterest`** در یک Session باز دیتابیس (میانگین ۵۷ ثانیه، تا ۱۲۴ ثانیه). تست زندهٔ ۵ دسامبر ثابت کرد `/quote/v1/openInterest` **بدون `symbol` خطای 400 می‌دهد** و نماد بومی `BTC-SWAP-USDT` را می‌خواهد؛ پس اندپوینت دسته‌ای OI وجود ندارد و راه حل، چرخش زمان‌بندی‌شده/WS یا کاهش فرکانس OI غیرفعال است، نه حذف فرضی پارامتر symbol.

---

## ۲. مدل ظرفیت و پیش‌بینی رشد (Sizing Model)

### ۲.۱. رشد پایدار `market_candles` برای ۵۱۳ قرارداد در ۸ تایم‌فریم
با فرض فعال‌بودن ۵۱۳ قرارداد و دریافت کامل پس از پایان Bootstrap:
| تایم‌فریم | کندل در روز به ازای هر قرارداد | ردیف در روز (×۵۱۳) | سهم |
|---|---:|---:|---:|
| `1m` | 1,440 | **738,720** | 62.4% |
| `3m` | 480 | **246,240** | 20.8% |
| `5m` | 288 | 147,744 | 12.5% |
| `15m` | 96 | 49,248 | 4.2% |
| `30m` | 48 | 24,624 | 2.1% |
| `1h` | 24 | 12,312 | 1.0% |
| `4h` | 6 | 3,078 | 0.3% |
| `1d` | 1 | 513 | 0.04% |
| **جمع** | — | **~1,222,479 ردیف/روز** | 100% |

- میانگین واقعی حجم هر ردیف + ایندکس‌ها در تولید فعلی: `1,463 MB / 5.71M ≈ 269 B/row` (با حذف PK سوروگیت `id` و ایندکس زائد به **~210–230 B/row** می‌رسد).
- **رشد پایدار همهٔ تایم‌فریم‌ها:** `~1.22M × 240B ≈ 280–300 MB/day` → **~9 GB/month** → **~105–110 GB/year**.
- **رشد تایم‌فریم‌های `5m` و بالاتر (`5m,15m,30m,1h,4h,1d`):** فقط `237,519` ردیف/روز → **~55–60 MB/day ≈ 20–22 GB/year**.
- **رشد جداول عملیاتی فعلی (بدون اصلاح):** `DQ(25) + Scores(21) + Rankings(9) + Regimes(5) + JobRuns(16) + Tickers(~110) + OI(~65) ≈ 250 MB/day` → **~7.5 GB/month** دیگر!

**نتیجهٔ قطعی ریاضی:**
1. دیسک **38 GB** فعلی حداکثر ~۲ ماه ظرفیت دارد (با احتساب بکاپ‌های محلی حتی کمتر).
2. نگهداری **تمام تاریخچهٔ 1m/3m به‌صورت Hot در PostgreSQL روی دیسک کوچک** غیرممکن است؛ اما نگهداری **تمام تاریخچهٔ 5m تا 1d به‌صورت Hot** سال‌ها با هزینهٔ بسیار کم ممکن است.
3. CPU تک‌هسته‌ای فعلی نمی‌تواند هم‌زمان WebSocket کل بازار، ساخت کندل، تحلیل سیگنال، مانیتور LAST و Outbox را با تأخیر زیر یک ثانیه اجرا کند؛ بهینه‌سازی نرم‌افزاری بار فعلی را چند برابر سبک می‌کند، اما برای معماری هدف (BEST/ALL/LAST) حداقل **2 vCPU / 4 GB RAM** لازم است.

---

## ۳. معماری هدف داده و منابع (هماهنگ با BEST / ALL / LAST)

```text
                 Toobit WS (trade shards)                Toobit REST (snapshot / repair / OI)
                          │                                           │
                          ▼                                           ▼
┌─────────────────────────────────────────────┐      ┌──────────────────────────────────────────┐
│ Container 1: titan-live                     │      │ Shared Redis 7                           │
│  • WS Feed (ALL eligible crypto perps)      │◄────►│  • Atomic REST Token Bucket (Lua)        │
│  • MonitorRegistry (index per contract)     │      │  • Ephemeral latest-price / wakeups      │
│  • LAST-price TP/SL evaluator (Decimal)     │      └──────────────────────────────────────────┘
│  • 1m candle builder / checkpoint           │                       ▲
│  cpu_weight=800 | mem=512M | DB pool=4+2    │                       │ candle_close / notify
└───────────────────┬─────────────────────────┘                       │
                    │ atomic state + event + outbox intent            │
                    ▼                                                 │
┌─────────────────────────────────────────────────────────────────────┴─────────────────────────┐
│ PostgreSQL 17 (Tuned, pg_stat_statements)                                                       │
│  Hot OLTP/state tables   |   market_candles (monthly partitions)   |   candle_sync_state (4k)  │
│  Outbox + deliveries     |   Hot LTF 30–45d + ALL HTF history      |   Operational rollups     │
└──────────────▲───────────────────────────────────────────────┬────────────────────────────────┘
               │                                               │ monthly DETACH → Parquet+Zstd
┌──────────────┴───────────────────────────┐      ┌────────────▼─────────────────────────────┐
│ Container 2: titan-analytics             │      │ Cold Archive + Off-host Backup (3-2-1)   │
│  • HTF reconcile / derive 3m..1d         │      │  • SHA256 manifest + row/checksum proof  │
│  • Signal Analysis + BEST 5m selection   │      │  • Restore-tested before any detach      │
│  • ATL / Anomalies / Scoring / Research  │      │  • DuckDB read-only for deep research    │
│  cpu_weight=400 | mem=768M | DB pool=5+3 │      └──────────────────────────────────────────┘
└──────────────────┬───────────────────────┘
                   │ outbox rows (FOR UPDATE SKIP LOCKED + lease/fencing)
┌──────────────────▼───────────────────────┐
│ Container 3: titan-notifier              │
│  • Outbox dispatcher (per-chat pacing)   │
│  • Telegram HTTP (pooled AsyncClient)    │
│  • Long-polling Bot + /status health     │
│  cpu_weight=200 | mem=256M | DB pool=2+1 │
└──────────────────────────────────────────┘
```

### چرا سه کانتینر از **یک ایمیج و یک Commit**؟
- تضمین می‌کند GitHub و Production همیشه یک نسخهٔ کد دارند؛ تفاوت فقط `--role={live,analytics,notifier}` است.
- شکست یا کندی تحلیل/بک‌تست هرگز Event Loop دریافت `trade` و ارزیابی TP/SL را متوقف نمی‌کند (اصل استقلال ALL/LAST).
- بودجهٔ CPU (`cpu_weight` + `cpus`)، حافظه (`mem_limit`) و اتصال دیتابیس هر مسیر جداگانه و قابل‌سنجش است.
- Telegram Long Polling از Worker اصلی خارج می‌شود؛ در نتیجه هنگام Deploy یا ارتقای موتور تحلیل، لزوماً ربات کنترلی قطع نمی‌شود.

---

## ۴. تغییرات دیتابیس (Schema، کوئری‌ها و ایندکس‌ها)

> روش مهاجرت در همهٔ موارد **Expand → Backfill → Dual-read/verify → Switch → (Contract فقط پس از اثبات پایداری)** است. هیچ ستون یا جدول موجودی در همان Migration اولیه پاک یا بازنویسی مخرب نمی‌شود.

### ۴.۱. جدول کوچک `candle_sync_state` (حذف دو اسکن سنگین دقیقه‌ای)
به‌جای استنتاج وضعیت همگام‌سازی از اسکن ۵٫۷ میلیون کندل یا ۵٬۰۰۰ JSON در `job_runs`، یک جدول ۴٬۱۰۴ ردیفی (`513 قرارداد × 8 تایم‌فریم`، کمتر از ۱ مگابایت) منبع خلاصهٔ وضعیت ingestion است:

| ستون | نوع | توضیح |
|---|---|---|
| `contract_id` | `BIGINT FK contracts.id` | بخشی از PK مرکب `(contract_id, timeframe)` |
| `timeframe` | `VARCHAR(8)` | بخشی از PK مرکب |
| `last_closed_open_time` | `TIMESTAMPTZ NULL` | آخرین کندل **بسته و معتبر** ذخیره‌شده |
| `last_sync_started_at` / `last_sync_finished_at` | `TIMESTAMPTZ NULL` | مبنای دقیق `_overdue_market_timeframes` بدون خواندن `job_runs` |
| `last_status` / `consecutive_failures` | `VARCHAR(20)` / `INT` | تفکیک خطای موقت از `HISTORY_UNAVAILABLE` |
| `quality_score` / `quality_flags` | `NUMERIC(8,4)` / `JSONB` | جایگزین نیاز به خواندن آخرین `data_quality_reports` |
| `next_sync_after` | `TIMESTAMPTZ` | برای Backoff نمادهای بدون تاریخچه و زمان‌بندی عادلانه |
| `updated_at` | `TIMESTAMPTZ` | زمان آخرین به‌روزرسانی |

- **Backfill بدون Seq Scan:** با ۴٬۱۰۴ کوئری یا Lateral Join روی ایندکس موجود `uq_candle_identity (contract_id, timeframe, open_time DESC)` (هر کدام `LIMIT 1`، هزینهٔ `O(log N)`) — **بدون** `COUNT(DISTINCT)`.
- **پایش سلامت داده:** کوئری تازگی کل بازار فقط روی ۴٬۱۰۴ ردیف اجرا می‌شود (<2ms) و مستقیماً به `/status` تلگرام و Admission Control تحقیقات می‌رود.

### ۴.۲. اصلاح ایندکس‌های `market_candles` و جداول سری زمانی
1. **کوتاه‌مدت (DB-1، آنلاین با `CREATE INDEX CONCURRENTLY`):**
   - افزودن **BRIN روی `open_time`** (`pages_per_range=32`): حجم زیر چند مگابایت حتی برای صدها میلیون ردیف. از آنجا که درج کندل‌ها تقریباً به ترتیب `open_time` در Heap انجام می‌شود، کوئری پنجرهٔ ۳۵ دقیقهٔ اخیر در `anomalies.py` با خواندن ترتیبی چند ده بلاک (به‌جای ۵٫۷ میلیون ردیف) اجرا می‌شود.
   - افزودن کران پایین زمانی در `recent_candles` (`open_time >= cutoff`) بر اساس `limit × interval × safety_margin` (مثلاً حداقل ۷ روز یا ۳ برابر بازهٔ موردنیاز) تا خواندن هر نماد هرگز وارد تاریخچهٔ عمیق/پارتیشن‌های قدیمی نشود.
   - حذف خواندن مضاعف ۲۰۰۰ کندل در مسیر عادی: اعتبارسنجی کامل ۲۰۰۰ کندل فقط در **Bootstrap** و **Gap-Repair دوره‌ای چرخشی**؛ در Refresh عادی فقط بازهٔ هم‌پوشان (مثلاً ۱۰ کندل آخر) اعتبارسنجی و Upsert می‌شود.
   - **Bulk Upsert بومی PostgreSQL:** جایگزینی الگوی `SELECT` سپس `INSERT/UPDATE` تک‌تک در `store_candles` با `INSERT ... ON CONFLICT (contract_id, timeframe, open_time) DO UPDATE` به‌صورت دسته‌ای (مثلاً ۵۰۰ ردیف در هر Execute) — البته **پس از** اجرای `validate_candles` تا دادهٔ معیوب وارد `market_candles` نشود (رفع باگ ذخیرهٔ پیش از اعتبارسنجی).
2. **میان‌مدت (DB-3، جدول سایه و Swap اتمیک):**
   - حذف ستون سوروگیت `id` و تبدیل کلید اصلی به **`PRIMARY KEY (contract_id, timeframe, open_time)`** (هیچ FK خارجی‌ای در `models.py` به `market_candles.id` اشاره نمی‌کند؛ در زمان پیاده‌سازی با کوئری `pg_constraint` دوباره اثبات می‌شود). این کار یک ایندکس کامل ~۱۲۲ مگابایتی فعلی (و ~۵ گیگابایتی در یک سال) را حذف می‌کند.
   - **Native Declarative Partitioning ماهانه بر اساس `RANGE (open_time)`** روی PostgreSQL 17 فعلی (بدون نیاز به افزونهٔ TimescaleDB در این مرحله):
     - کلید یکتا شامل `open_time` است، پس کاملاً با محدودیت پارتیشن‌بندی PG سازگار است.
     - کران زمانی در `recent_candles` (۴.۲.۱) تضمین می‌کند **Partition Pruning** فقط ۱ تا ۲ پارتیشن اخیر را لمس کند.
     - پارتیشن‌ها ۳ ماه جلوتر ساخته می‌شوند + یک `DEFAULT` پارتیشن تحت مانیتورینگ (هر ردیف در `DEFAULT` = آلارم).
     - آرشیو ماهانه با `ALTER TABLE ... DETACH PARTITION CONCURRENTLY` انجام می‌شود: **بدون `DELETE` میلیونی، بدون Bloat و بدون توفان Autovacuum**.

### ۴.۳. جدول معاملات خام (Journal) برای LAST — ذخیرهٔ هدفمند، نه انبار بی‌رویه
طبق سند فنی پیوست (§۷)، برای اثبات برخورد LAST و جلوگیری از `AMBIGUOUS` پس از Crash، ذخیرهٔ هر Trade برای همیشه در PostgreSQL لازم و پرهزینه است:
- **حالت پیش‌فرض پیشنهادی (کم‌مصرف و دقیق):**
  1. **`market_stream_checkpoints`** به ازای `(shard_id, contract_id, topic)`: نگهداری `last_trade_id`, `last_exchange_time`, `last_received_at`, `epoch`, `health`, `gap_started_at` — فقط ۵۱۳ ردیف به‌روزرسانی‌شونده (یا خلاصهٔ هر Shard با Heartbeat چندثانیه‌ای + ثبت فوری روی نمادهای دارای موقعیت فعال).
  2. **Hot Tick Journal فقط برای نمادهای دارای Entity فعالِ قابل‌مانیتورینگ** (سیگنال‌های NEW/ACTIVE/TP1/TP2 و PaperTradeهای OPEN — معمولاً چند ده نماد، نه ۵۱۳) در جدول پارتیشن‌شدهٔ ساعتی/روزانهٔ `active_trade_journal` با نگهداری کوتاه (مثلاً ۷۲ ساعت پس از بسته‌شدن همهٔ موقعیت‌های آن نماد، سپس انتقال خلاصه/رویدادها به جدول lifecycle دائمی).
  3. برای بقیهٔ ۵۱۳ نماد، رویداد `trade` در حافظه مصرف و در کندل 1m تجمیع می‌شود و فقط کندل canonical ذخیره می‌شود؛ در صورت Crash پیش از فعال‌بودن موقعیت، فاصلهٔ بدون شواهد صادقانه `AMBIGUOUS` علامت می‌خورد (نه حدس).
- **حالت جایگزین (فقط با تأیید صریح مالک و ارتقای دیسک/CPU):** ذخیرهٔ تمام `trade`های بازار به‌صورت فشردهٔ Parquet روی دیسک/Object Storage خارجی برای Replay کامل تحقیقاتی (تخمین حجم باید پیش از فعال‌سازی با ۲۴ ساعت نمونه‌گیری Shadow سنجیده شود).

### ۴.۴. جداول عملیاتی: Rollup، ایندکس و سیاست نگهداری بدون از دست رفتن اطلاعات معاملاتی
| جدول | اصلاح کد / ایندکس | سیاست پیشنهادی نگهداری Hot | حفظ تاریخچهٔ بلندمدت |
|---|---|---|---|
| `data_quality_reports` | درج فقط هنگام **تغییر وضعیت/افت امتیاز** یا خلاصهٔ ساعتی؛ وضعیت لحظه‌ای در `candle_sync_state` | 14 روز کامل | خلاصهٔ روزانهٔ `dq_daily_summary` دائمی |
| `open_interest_history` | افزودن ایندکس `(observed_at)`؛ حذف ایندکس زائد `(contract_id)`؛ نمونه‌گیری ۱ دقیقه‌ای فقط Top-100/دارای موقعیت و ۵ دقیقه‌ای برای بقیه | 7 روز با دقت 1m | **تمام تاریخچه با دقت 5m** (فشرده/تجمیع‌شده) |
| `market_tickers` | افزودن BRIN روی `(observed_at)`؛ حذف دسته‌ای در بچ‌های ۵هزارتایی یا پارتیشن ماهانه | 14 روز | Snapshot ساعتی/روزانهٔ بازار برای تحقیق (اختیاری مصوب) |
| `asset_scores` / `asset_rankings` | درج در تاریخچه فقط اگر امتیاز >۰٫۵ تغییر کرد یا رتبه/Tier عوض شد؛ آخرین وضعیت روی خود `contracts` | 30 روز تغییرات | `asset_rotation_history` (تغییرات Tier) دائمی |
| `market_regimes` | درج فقط هنگام **تغییر Regime** یا خلاصهٔ ساعتی (نه تکرار همان Regime هر ۵ دقیقه) | 90 روز | تغییرات Regime دائمی |
| `job_runs` | حذف آرایهٔ حجیم `reports` از JSON ذخیره‌شده (اکنون در بازگشتی حذف شده ولی باید در لاگ هم سقف داشته باشد)؛ ایندکس `(job_name, started_at DESC)` | 30 روز | آمار روزانهٔ موفقیت/تأخیر هر Job دائمی |
| `telegram_deliveries` | ایندکس جزئی `(status, created_at) WHERE status IN ('PENDING','FAILED','RETRYABLE','LEASED')`؛ جدول `telegram_delivery_attempts` | **دائمی (حجم ناچیز)** | هرگز حذف نشود (مرجع Reply و ممیزی) |
| `system_events` | انتقال `UPDATE_OFFSET` ربات به جدول تک‌ردیفی `bot_runtime_state` بدون ایندکس زمانی؛ جلوگیری از شکستن HOT Update هر چند ثانیه | 30 روز INFO / 180 روز WARN+ERROR | رویدادهای GAP/AMBIGUOUS/DEPLOY دائمی |
| `floor_*` (بازنشسته) | بدون تغییر در DB-1 | نگهداری فعلی | Export یک‌جا به `pg_dump` جداگانه + SHA256 و حذف جداول **فقط با تأیید صریح مالک** (~555 MB آزاد می‌شود) |

### ۴.۵. هم‌راستاسازی با نیازهای فازهای ۳ تا ۵ (BEST / ALL / LAST / Outbox)
- ایندکس جزئی وضعیت‌های فعال روی `short_term_signals (contract_id, id) WHERE status IN ('NEW','ACTIVE','TP1_HIT','TP2_HIT')`، `signals` و `paper_trades` برای ساخت سریع `MonitorRegistry` در Startup.
- افزودن ستون‌های nullable مرحله‌ای (`lifecycle_version`, `monitor_epoch`, `trade_id`, `exchange_time`, `received_at`, `observed_price`, `quality`, `ambiguity_reason`) به جداول رویداد موجود (`short_term_lifecycle_events`, `signal_events`) — بدون ساخت موتور رویداد موازی.
- توسعهٔ `telegram_deliveries` (یا جدول Intent واحد پس از Schema Review — نه هر دو) با `lease_until`, `fencing_token`, `next_attempt_at`, `failure_class` و زمان‌های مجزای `queued_at`, `request_started_at`, `response_at`.

---

## ۵. تنظیمات مهندسی‌شدهٔ PostgreSQL 17 و سیستم‌عامل

### ۵.۱. دو پروفایل تنظیمات (فایل نسخه‌بندی‌شده در Git: `deploy/postgres/titan.conf`)
پارامترهای نیازمندمند Restart (`shared_buffers`, `shared_preload_libraries`, `max_connections`, `max_worker_processes`) در **یک پنجرهٔ برنامه‌ریزی‌شدهٔ کوتاه (~۱۰–۲۰ ثانیه)** هم‌زمان اعمال می‌شوند تا بیش از یک Restart لازم نباشد.

| پارامتر | پیش‌فرض فعلی (غلط برای سرور) | پروفایل A: فعلی (1 vCPU / 2 GB) | پروفایل B: هدف (2 vCPU / 4 GB) | دلیل فنی |
|---|---:|---:|---:|---|
| `shared_buffers` | 128MB | **512MB** | **1GB** | جای دادن ایندکس‌های داغ و stateها؛ هدف Cache Hit > 95% |
| `effective_cache_size` | 4GB | **1280MB** | **3GB** | برآورد واقعی از Shared Buffers + OS Page Cache |
| `work_mem` | 4MB | **4MB** | **8MB** | روی 2GB آن را زیاد نمی‌کنیم تا هم‌زمانی Sort/Hash باعث OOM نشود |
| `maintenance_work_mem` | 64MB | **128MB** | **256MB** | سرعت ساخت ایندکس و Autovacuum |
| `max_connections` | 100 | **40** | **60** | با Poolهای کوچک سه‌کانتینری + فضای مدیریتی/سوپریوزر |
| `random_page_cost` | 4.0 | **1.1** | **1.1** | ذخیره‌ساز VPS از نوع SSD/NVMe است، نه HDD |
| `effective_io_concurrency` | 1 | **16** | **32** | خواندن پیش‌فرض موازی مناسب SSD |
| `max_parallel_workers_per_gather` | 2 | **0** | **1** | روی 1 هسته Parallel Gather فقط Context Switch و مصرف مضاعف می‌سازد |
| `max_parallel_workers` / `max_worker_processes` | 8 / 8 | **1 / 4** | **2 / 4** | جلوگیری از بیش‌رزروی (Oversubscription) CPU |
| `jit` | on | **off** | **off** | حذف سربار LLVM در کوئری‌های کوتاه OLTP |
| `wal_buffers` | 4MB | **16MB** | **16MB** | کاهش قفل و I/O WAL در نوشتن دسته‌ای |
| `checkpoint_timeout` / `max_wal_size` | 5min / 1GB | **15min / 2GB** | **15min / 4GB** | صاف‌کردن نوشتن دیسک و جلوگیری از Spikeهای Checkpoint |
| `min_wal_size` | 80MB | **256MB** | **512MB** | بازیافت فایل‌های WAL |
| `idle_in_transaction_session_timeout` | 0 | **180s → سپس 15s** | **15s** | **وابستگی بحرانی:** ابتدا باید HTTP از داخل تراکنش خارج شود؛ در غیر این صورت `market-snapshot` کشته می‌شود! |
| `lock_timeout` (در سشن Migration/DDL) | 0 | **5s** | **5s** | DDL معلق هرگز نباید صف قفل روی جدول داغ ببندد؛ Retry با Backoff |
| `shared_preload_libraries` | خالی | **`pg_stat_statements`** | **`pg_stat_statements`** | دیده‌بانی واقعی Top-Queryها (فضای ~چند مگابایت حافظهٔ مشترک) |
| `log_min_duration_statement` | -1 | **1000ms** | **750ms** | شناسایی کوئری‌های کند بدون لاگ‌سیل |
| `log_lock_waits` / `log_checkpoints` | off / off | **on / on** | **on / on** | تشخیص ریشه‌ای قفل و فشار دیسک |

**تنظیمات Autovacuum به ازای جدول (`ALTER TABLE ... SET (...)`، بدون Restart):**
- `market_candles`, `market_tickers`, `open_interest_history`:
  `autovacuum_vacuum_scale_factor = 0.02`, `autovacuum_vacuum_insert_scale_factor = 0.05`, `autovacuum_analyze_scale_factor = 0.02`
  (به‌روز نگه‌داشتن Visibility Map برای Index-Only Scanها و آمار تازهٔ Planner).
- در پروفایل A (۱ هسته): `autovacuum_max_workers = 2`, `autovacuum_naptime = 30s` تا Vacuum هم‌زمان CPU را اشباع نکند.

### ۵.۲. تنظیمات Docker Compose و سیستم‌عامل (نسخه‌بندی‌شده در Git)
1. **محدودیت و اولویت منابع هر سرویس:**
   - `postgres`: `cpus` و `mem_limit` متناسب با پروفایل (در 2GB: `mem_limit: 900m` با حاشیهٔ امن؛ در 4GB: `1536m`)، `oom_kill_disable: false` (پیش‌فرض امن)، اولویت OOM کمتر نسبت به سرویس‌های بی‌اهمیت (`oom_score_adj: -300` با احتیاط و مستندسازی).
   - `titan-live`: `cpu_weight: 800`, `mem_limit: 512m`, `pids_limit: 256`
   - `titan-analytics`: `cpu_weight: 400`, `mem_limit: 768m`, `pids_limit: 256`
   - `titan-notifier`: `cpu_weight: 200`, `mem_limit: 256m`, `pids_limit: 128`
   - `redis`: `maxmemory 64mb`, `maxmemory-policy noeviction` (چون Rate Limiter و مختصات بحرانی نباید بی‌صدا حذف شوند)، `mem_limit: 96m`.
2. **چرخش لاگ (همهٔ کانتینرهای TITAN):**
   ```yaml
   logging:
     driver: json-file
     options:
       max-size: "20m"
       max-file: "3"
   ```
3. **سیاست Restart و Healthcheck واقعی Worker:**
   - تغییر `on-failure:3` به `unless-stopped` + `stop_grace_period: 30s` (تا Jobهای در حال Commit بتوانند Graceful Shutdown کنند و `JobRun` به `CANCELLED` برود، نه Kill ناگهانی).
   - افزودن Healthcheck داخلی به Worker (`titan-doctor --heartbeat`) که سن آخرین نوشتن موفق دیتابیس و تاخیر Event Loop/WS را چک کند (جایگزین `healthcheck.disable: true`).
4. **Pool دیتابیس مستقل به ازای نقش (در `core/config.py`):**
   - `live`: `pool_size=4, max_overflow=2`
   - `analytics`: `pool_size=5, max_overflow=3`
   - `notifier`: `pool_size=2, max_overflow=1`
   - حداکثر مجموع اتصالات اپلیکیشن = **۱۷** (به‌جای ۴۰ فعلی)، که با `max_connections=40` حاشیهٔ بیش از ۵۰٪ برای Migration، `psql` و بکاپ باقی می‌گذارد. فعلاً پیش از تفکیک کانتینرها (در DB-1): Worker `6+4` و Bot `2+1` (مجموع ≤۱۳).
5. **سیستم‌عامل میزبان (فقط محدود به TITAN و امنیت حافظه/دیسک):**
   - ایجاد **Swapfile اضطراری 2 GB** با `vm.swappiness=10` (صرفاً سپر ضد OOM؛ هرگز برای اجرای دائمی).
   - محدودسازی `journald` با `SystemMaxUse=200M` (آزادسازی ~750 MB).
   - پاک‌سازی **فقط Build Cache بلااستفادهٔ Docker** (`docker builder prune`) → آزادسازی **~10.85 GB** بدون دست زدن به هیچ ایمیج در حال اجرا، Volume یا داده‌ای (با ثبت `docker system df` قبل و بعد). **ایمیج‌های قبلی تگ‌خورده برای Rollback پاک نمی‌شوند.**

---

## ۶. مدیریت نرخ API، بکاپ و قطع‌کنندهٔ اضطراری (Circuit Breakers)

### ۶.۱. Rate Limiter مشترک Toobit روی Redis
- اکنون Worker و Bot هرکدام `AsyncTokenBucket(2400/min)` مستقل دارند → مجموع بالقوه `4800/min` در برابر سقف `3000 weight/min` صرافی.
- با اسکریپت **Lua اتمیک روی Redis فعلی** یک سطل مشترک به ازای IP با وزن دقیق هر اندپوینت (`tickers bulk=40`, `depth limit>=500`, `klines limit>=1000` طبق مستندات/هدر واقعی) پیاده می‌شود.
- سه کلاس اولویت برای درخواست‌های REST:
  - **P0:** ترمیم داده/تازگی قیمت نمادهای دارای موقعیت فعال (Monitor) — سهمیهٔ تضمین‌شده.
  - **P1:** کندل بستهٔ 1m و اسنپ‌شات بازار.
  - **P2:** Backfill تاریخی، Gap-Repair عمیق، تحقیقات و دستورات دستی اسکن از ربات — در زمان شلوغی یا خطای 429 به‌طور خودکار Throttle می‌شوند.
- اگر Redis در دسترس نباشد: Fallback محافظه‌کارانه به Limiter محلی با نصف سقف (`1200/min`) + ثبت هشدار `DEGRADED_RATE_LIMITER`.

### ۶.۲. پشتیبان‌گیری 3-2-1 و بازیابی (بدون توقف مانیتورینگ)
1. **پیش از هر تغییر زیرساختی:** `pg_dump -Fc -Z6` + بررسی `pg_restore --list` (اثبات سلامت آرشیو) + ثبت `SHA256`، حجم، `alembic_version` و `git HEAD` در `DEPLOYMENT_LOG.md`.
2. **بکاپ شبانهٔ خودکار (Cron روی میزبان، مالکیت `root:700`):**
   - اجرا در کم‌بارترین ساعت (`03:00 UTC` / `06:30 به وقت تهران`) با `nice -n 10 ionice -c3` تا هشدارها مختل نشوند.
   - نگهداری محلی: **۷ روزانه + ۴ هفتگی** (مشروط به سقف فضای بکاپ؛ هیچ‌وقت آخرین بکاپ سالم به‌خاطر پرشدن دیسک حذف نمی‌شود).
   - **کپی خارج از سرور (Off-host):** هم‌گام‌سازی رمزنگاری‌شده به Object Storage / Storage Box (نیازمند معرفی مقصد توسط مالک). بدون کپی Off-host، خرابی VPS یا دیسک هم دیتابیس و هم بکاپ محلی را از بین می‌برد.
   - **تست Restore ماهانهٔ خودکار** روی یک کانتینر PostgreSQL موقت و یک‌بارمصرف (روی همان سرور در ساعات کم‌بار یا محیط جدا): بازیابی، اجرای `alembic check` و تطبیق تعداد ردیف جداول حیاتی، سپس حذف کانتینر موقت.
3. **قطع‌کننده‌های حفاظتی (Admission Control & Disk Watermarks):**
   | آستانه | اقدام خودکار سیستم |
   |---|---|
   | دیسک آزاد < 30% (≈70% مصرف) | هشدار تلگرام به ادمین + گزارش بزرگ‌ترین مصرف‌کننده‌ها |
   | دیسک آزاد < 20% | توقف Backfill تاریخی، بک‌تست و تحقیقات؛ محدودسازی چرخش بکاپ‌های قدیمی |
   | دیسک آزاد < 12% | توقف نوشتن لاگ‌های تکراری عملیاتی غیرحیاتی (DQ/Orderbook)؛ **نگارش `market_candles`، State Transition، Outbox و WAL هرگز متوقف نمی‌شود** |
   | Event-loop lag مسیر Live > 250ms یا سن آخرین Trade پردازش‌شده > 5s | تعلیق فوری Jobهای سنگین Analytics/Research و هشدار |
   | اتصالات فعال DB > 75% یا CPU بار میانگین > 0.85×هسته | Admission Control اجازهٔ شروع بک‌تست/Backfill جدید نمی‌دهد |
   | Swap-out پیوسته > 0 | آلارم حافظه + توقف تحقیقات (Swap فقط سپر اضطراری است) |

---

## ۷. تصمیم زیرساخت میزبان: بهینه‌سازی روی 1 vCPU یا ارتقا؟

| سناریو | هزینهٔ تغییر | چه چیزی حل می‌شود | چه محدودیتی باقی می‌ماند |
|---|---|---|---|
| **A) تداوم روی 1 vCPU / 2 GB / 38 GB** (با اصلاحات DB-1) | صفر هزینهٔ ماهانهٔ اضافه | آزادشدن ~11.6 GB دیسک، حذف Seq Scanهای دقیقه‌ای، Cache Hit >95%، کاهش شدید بار `shared-market-data` و `market-snapshot`، محافظت OOM | برای WebSocket تمام ۵۱۳ نماد + Candle Engine + BEST + LAST Monitor + Outbox هم‌زمان، حاشیهٔ CPU کافی برای SLA زیرثانیه در جهش بازار ندارد؛ دیسک برای نگهداری Hot طولانی‌مدت کوچک است. |
| **B) ارتقا به 2 vCPU / 4 GB RAM / 100 GB NVMe** *(پیشنهاد مهندسی حداقلی برای معماری هدف)* | هزینهٔ VPS بیشتر | اجرای واقعی تفکیک ۳ کانتینری بدون گرسنگی CPU، `shared_buffers=1GB`، نگهداری ~۹۰ روز 1m/3m Hot + کل تاریخچهٔ HTF Hot + آرشیو Parquet | تحقیقات سنگین هم‌زمان هنوز باید با Admission Control اجرا شوند. |
| **C) 4 vCPU / 8 GB RAM / 160 GB NVMe** *(حالت راحت چندساله + تحقیقات)* | بالاترین هزینه | اجرای Backtest/Walk-Forward موازی بدون اثر بر Live، نگهداری چندماههٔ کامل Hot | فقط در صورت گسترش تحقیقات سنگین روزانه توجیه دارد. |

**توصیهٔ اجرایی:**
1. **اول DB-1 را روی همین سرور فعلی پیاده و اندازه بگیریم** (تنظیمات PG، حذف دو کوئری سنگین، Bulk Upsert، خارج‌کردن HTTP از تراکنش، آزادسازی Build Cache، بکاپ خودکار). این کار حتی اگر سرور ارتقا یابد هدر نمی‌رود و بار پایه را چند برابر کم می‌کند.
2. برای فازهای ۲ تا ۴ (WebSocket تمام بازار + LAST Monitor زیرثانیه + Candle Engine هم‌زمان)، **پروفایل B (حداقل 2 vCPU / 4 GB / 100 GB)** توصیه می‌شود تا تضمین SLA مبتنی بر امید به خالی‌شدن CPU نباشد.

---

## ۸. نقشهٔ اجرای مرحله‌ای حل مسئلهٔ ۵ و دروازه‌های پذیرش

### DB-0 — تطبیق نسخه‌ها و مستندسازی پایه *(انجام‌شده در فاز اول — بدون تغییر روی تولید)*
- تطبیق `GitHub origin/main == Local == /opt/titan` روی `464300c`.
- ثبت واقعیت‌های منابع، بکاپ‌ها، لاگ‌ها و PG در مستندات مخزن (`IMPLEMENTATION_PROGRESS.md`, `DEPLOYMENT_LOG.md`, `TEST_RESULTS.md`, `ROLLBACK_GUIDE.md`).

### DB-1 — پایدارسازی فوری دیتابیس و منابع روی کد فعلی *(پیش‌نیاز فاز ۲؛ کاملاً برگشت‌پذیر)*
**تغییرات کد و زیرساخت:**
1. Migration افزایشی: ساخت `candle_sync_state` + ایندکس‌های آنلاین (`CREATE INDEX CONCURRENTLY` در Migration با `transaction_per_migration`/autocommit) و حذف ایندکس‌های اثبات‌شدهٔ زائد (`ix_atl_history_lookup`, `ix_open_interest_history_contract_id`) با `DROP INDEX CONCURRENTLY`.
2. جایگزینی `_missing_timeframes` و `_overdue_market_timeframes` با خواندن `candle_sync_state` (حفظ دقیق معنای اولویت تایم‌فریم‌ها و قواعد Catch-up موجود).
3. سبک‌سازی `sync_candles` (اعتبارسنجی پیش از ذخیره، Bulk Upsert، حذف خواندن ۲×۲۰۰۰ کندل ORM در Refresh عادی، ثبت DQ فقط هنگام تغییر وضعیت/خلاصهٔ دوره‌ای).
4. خارج‌کردن فراخوانی‌های HTTP از تراکنش‌های باز دیتابیس در `market_snapshot`, `collector`, `selection/dispatch` و `telegram._deliver`.
5. Pool جداگانهٔ کوچک برای Thread تلگرام + Rate Limiter مشترک Redis بین Worker و Bot.
6. فایل پیکربندی PG در Git (`deploy/postgres/titan.conf`) + چرخش لاگ Docker + `restart: unless-stopped` + Healthcheck Worker + Lockfile وابستگی‌ها و تگ ایمیج بر اساس SHA کامیت.

**ترتیب استقرار امن روی سرور:**
1. ثبت وضعیت سیگنال‌های فعال (در ممیزی: `6 ACTIVE, 8 TP1_HIT, 68 TP2_HIT, 5 NEW`؛ `PaperTrade OPEN = 0`).
2. گرفتن `pg_dump -Fc` تازه + `pg_restore --list` + `SHA256` و ثبت در `DEPLOYMENT_LOG.md`.
3. آزادسازی Build Cache (`docker builder prune`) و سقف Journald + Swap اضطراری 2GB.
4. تست کل مخزن + تست Migration روی Restore یک‌بارمصرف از بکاپ واقعی (نه روی دیتابیس زنده) + اجرای `EXPLAIN (ANALYZE, BUFFERS)` قبل/بعد روی همان Clone.
5. Build ایمیج با تگ `titan-worker:<git-sha>` (نگه‌داشتن ایمیج فعلی برای Rollback فوری)؛ اجرای `alembic upgrade head` با `lock_timeout='5s'`.
6. Restart برنامه‌ریزی‌شدهٔ یک‌بارهٔ Postgres (برای `shared_buffers`/`pg_stat_statements`) و سپس تعویض Worker با `stop_grace_period: 30s`. همهٔ سیگنال‌های فعال و Outbox از جداول پایدار و Checkpointها بازیابی می‌شوند؛ اولین Sync پس از بالا آمدن، کندل‌های بازهٔ توقف کوتاه را Catch-up می‌کند.
7. پایش ۳۰ دقیقه‌ای پس از Deploy.

**دروازهٔ پذیرش DB-1 (همه باید با شواهد ثبت شوند):**
- `shared-market-data`: میانگین اجرا **< 20s** (در برابر 1,080s فعلی) و **صفر** Skip ناشی از `max_instances` در ۳۰ دقیقه.
- تأخیر ذخیرهٔ کندل بستهٔ 1m: **p95 < 15s** از `close_time`.
- پلن `anomalies` و `_missing_timeframes`: **بدون Seq Scan روی کل `market_candles`**.
- Cache Hit دیتابیس: صعود به **> 90%** (و در حالت پایدار > 95%).
- صفر سیگنال گم‌شده/تکراری، صفر `idle in transaction` بلندمدت، مصرف CPU در حالت عادی **< 70%**.

### DB-2 — تفکیک سه‌کانتینری و اتصال Candle Engine / Live Feed *(همراه فازهای ۲ و ۴)*
- جداسازی نقش‌ها (`live`, `analytics`, `notifier`)، صف بیدارشدن Candle-Close، جدول `market_stream_checkpoints` و `active_trade_journal`، ایندکس‌های جزئی موقعیت‌های فعال، سپس سفت‌کردن `idle_in_transaction_session_timeout=15s`.
- **پذیرش:** توقف مصنوعی `analytics` به‌مدت ۲ دقیقه هیچ تأخیری در TP/SL مسیر `live` ایجاد نکند.

### DB-3 — پارتیشن‌بندی ماهانه، کلید طبیعی کندل و آرشیو سرد Parquet *(پیش از رسیدن `market_candles` به ~30M ردیف)*
- ساخت `market_candles_v2` پارتیشن‌شده با `PRIMARY KEY (contract_id, timeframe, open_time)`، Backfill تدریجی با Throttle، تطبیق `COUNT` و Checksum تجمعی به ازای هر `(timeframe, ماه)`، Swap اتمیک در پنجرهٔ زیر ۲ ثانیه.
- پیاده‌سازی Pipeline آرشیو ماهانهٔ LTF (`1m/3m` قدیمی‌تر از ۳۰–۴۵ روز) به Parquet+Zstd + Manifest + تست Restore + کپی Off-host، پیش از هر `DETACH/DROP` محلی.

---

## ۹. تصمیم‌هایی که پیش از اجرای DB-1 و DB-3 نیاز به تأیید مالک دارند

1. **تأیید اجرای DB-1 روی سرور فعلی:** شامل یک Restart کوتاه (~۱۰–۲۰ ثانیه) PostgreSQL برای اعمال `shared_buffers=512MB` و `pg_stat_statements`، ساخت Swapfile 2GB، محدودسازی Journald به 200MB و پاک‌سازی ~10.85GB **Build Cache** داکر (بدون حذف هیچ داده یا ایمیج فعال).
2. **مقصد بکاپ خارج از سرور (Off-host):** آیا Storage Box / S3 / فضای ابری دارید یا فعلاً بکاپ محلی چرخشی + امکان دانلود دستی کافی است؟
3. **سیاست نگهداری Hot برای 1m/3m در DB-3:** پیشنهاد پیش‌فرض **۳۰ روز Hot برای 1m/3m + نگهداری دائمی Hot برای 5m تا 1d** و آرشیو Parquet تست‌شده برای 1m/3m قدیمی‌تر. (اگر دیسک ≥160GB ارتقا یابد، می‌توان بازهٔ Hot را ۹۰ روز کرد.)
4. **جداول بازنشستهٔ `floor_*` (~555 MB):** آیا پس از Export مجزا با `pg_dump` و تأیید سلامت فایل، مجوز حذف این ۳ جدول مرده داده می‌شود یا فعلاً دست‌نخورده بمانند؟
5. **تصمیم ارتقای VPS:** تداوم موقت روی 1 vCPU / 2 GB (پروفایل A) تا پایان سنجش DB-1، یا برنامه‌ریزی ارتقا به 2 vCPU / 4 GB / 100 GB پیش از فاز WebSocket تمام‌بازار.

---

## ۱۰. ثبت اجرای DB-1، فازبندی SMD و جداول دروازهٔ تعاملی (2026-12-05)

### ۱۰.۱. وضعیت اجرای DB-1 و نتیجهٔ اندازه‌گیری روی همان 1 vCPU
DB-1 (`c8f1a2b3d4e5` + Profile A + اصلاحات `be6da420` → `83edabe7`) اجرا شد و Clean Slate در `07:11:21Z` حجم DB را از **3354MB به 1911MB** رساند. در حالت گرم، **Cache Hit دلتای ۶۰ثانیه‌ای = 93.65%** (عبور از گیت >۹۰٪) و خطاهای `idle_in_transaction` / اتصال اضافی ردیس **صفر** شد. با این حال Soak گرم نشان داد SMD به‌جای <۲۰ ثانیه میانگین ۴۹.۶ ثانیه طول می‌کشد؛ سنجش مستقیم نشان داد علت نه قفل PG (`wa=0%`)، بلکه **برخورد فاز همهٔ تریگرهای Interval در ثانیهٔ `:23` بوت** + شروع دیرهنگام SMD نسبت به بسته‌شدن `:00` + **۵۱۳ درخواست HTTP زائد `3m`/`5m`** بود.

### ۱۰.۲. فازبندی قطعی Cron و مشتق‌سازی محلی `3m/5m`
- `shared-market-data` با `CronTrigger(second="2")` دقیقاً ۲ ثانیه پس از بسته‌شدن هر دقیقه آغاز می‌شود و ابتدا **تمام** همگام‌سازی‌های `1m` را کامل می‌کند.
- با `TITAN_MARKET_DATA_DERIVE_FROM_1M=true` (پیش‌فرض)، کندل‌های `3m` و `5m` از کندل‌های بستهٔ `1m` همان چرخه با همان تابع تست‌شدهٔ `derive_candles` ساخته می‌شوند (فقط سطل‌های کامل؛ OHLCV دقیقاً معادل تجمیع معاملات صرافی). در صورت نبود تاریخچهٔ اولیه یا ناقص‌بودن جدیدترین سطل بسته، مسیر به‌طور خودکار به HTTP صرافی (اکنون در لین `PRIORITY_BULK` تا `1m` را گرسنه نکند) برمی‌گردد. در هر چرخهٔ `1m+3m` یا `1m+5m`، **۵۱۳ درخواست HTTP حذف می‌شود** (`http_saved=513`).
- فاز Jobهای سنگین روی ساعت دیواری: `short-term-signals` هر ۲ دقیقه در `:26`، `market-snapshot` در `:18`، `market-anomalies` در `:30`، `atl-monitor` در `:34`، `paper-trading` در `:44`، `asset-scoring` هر ۵ دقیقه در `:48`، `core-intelligence` در دقیقهٔ `3-59/5` ثانیهٔ `:40` و `strategy-signals` در `:24`؛ هیچ Job دورهٔ ≤۵ دقیقه‌ای در `:02` با SMD تداخل ندارد.
- **تصمیم VPS:** مطابق دستور مالک، ارتقای VPS فقط پس از سنجش این تغییرات در پنجرهٔ Soak بدون بار جانبی توصیه می‌شود. هم‌زمانی سوییت کامل PG/Redis روی همان ۱ هسته بار را ~۲ برابر کرد و نباید در پنجرهٔ سنجش تکرار شود.

### ۱۰.۳. جداول دروازهٔ تعاملی (`d9e1f2a3b4c5`)
| جدول | کلید / ایندکس‌ها | نقش و چرخهٔ عمر |
|---|---|---|
| `short_term_signal_subscriptions` | PK `(signal_id, chat_id)`؛ FK `signal_id → short_term_signals.id ON DELETE CASCADE`؛ FK `origin_delivery_id → telegram_deliveries.id ON DELETE SET NULL`؛ جزئی `ix_st_sub_awaiting_deadline(decision_deadline, signal_id) WHERE decision='AWAITING'`؛ `(signal_id, decision, monitor_status)`؛ `(chat_id, decision, monitor_status)` | وضعیت مستقل هر چت: `AWAITING` (حداکثر ۱۵ دقیقه از `first_offered_at`) → `SKIPPED` / `EXPIRED_TIMEOUT` / `TOO_LATE` یا `ENTERED` با `entry_price` واقعی، `bars_cursor`، `highest_tp`، `monitor_status` (`ENTERED`/`TP1_HIT`/`TP2_HIT` → `STOPPED`/`TP3_HIT`/`TIME_STOP` در سقف ۲۴h). |
| `short_term_subscription_events` | PK `id`؛ `UNIQUE(signal_id, chat_id, event_type)`؛ `ix_st_sub_event_dispatch(dispatch_status, id)` | Outbox اتمیک هم‌تراز با ترنزیشن اشتراک؛ `PENDING → DISPATCHING (≤120s) → DISPATCHED/SUPPRESSED` بدون نگه‌داشتن قفل DB هنگام HTTP تلگرام. |

- **Retention:** رویدادهای `DISPATCHED/SUPPRESSED` و اشتراک‌های پایان‌یافته قدیمی‌تر از ۱۴ روز به‌صورت دسته‌ای (با پشتیبانی PK ترکیبی) حذف می‌شوند؛ `protected_candle_since` کندل‌ها را تا `min(data_timestamp) - 2d` هر سیگنال دارای اشتراک `AWAITING` یا `ENTERED` فعال حفاظت می‌کند. پیشنهادهای ارسال‌نشدهٔ یتیم نیز پس از ۱۵ دقیقه توسط `sweep_expired_decisions` به `EXPIRED` می‌روند.
