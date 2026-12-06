# TITAN — ممیزی منابع سرور و کارایی دیتابیس

> **Historical report:** Findings and implementation status refer to the date and revision described below; current behavior may differ. See [current handbook](../PROJECT_HANDBOOK_FA.md).

**تاریخ:** ۳ دسامبر ۲۰۲۶
**دامنهٔ قابل‌دسترسی:** کد workspace در `/home/user/titan` و دیتابیس محلی SQLite آن.
**Production:** ممیزی و تغییر از راه SSH انجام نشد؛ احراز هویت غیرتعاملی برای `root@45.146.241.205` با `Permission denied (publickey,password)` رد شد. بنابراین وضعیت فعلی CPU/RAM/دیسک/I/O/شبکه، PostgreSQL، تعداد اتصال‌ها، workerها، نمادهای فعال و latency تولیدی **نامعلوم** است. هیچ restart، deploy، migration یا تغییر production انجام نشده است.

## خلاصهٔ اجرایی

ممیزی کد نشان داد بعضی سازوکارهای پایه از قبل موجودند: Toobit REST با semaphore و retry/backoff، WebSocket با reconnect و backoff محدود، همگام‌سازی مشترک کندل‌ها، قفل job بین‌پردازشی، `coalesce` و `max_instances=1` برای هر job، batch چرخشی floor monitor و ذخیرهٔ دادهٔ کندل با هویت یکتا. به‌جای بازنویسی این بخش‌ها، دو اصلاح محدود و محافظه‌کارانه در workspace انجام شد:

1. سیاست retention دیگر **هیچ کندلی را حذف نمی‌کند**؛ فقط snapshotهای قابل‌بازتولید ticker و orderbook را طبق TTL قبلی پاک می‌کند.
2. مدل `market_candles` هم UniqueConstraint و هم یک B-tree غیرمنحصربه‌فرد روی دقیقاً همان سه ستون داشت. ایندکس تکراری حذف و migration برگشت‌پذیر افزوده شد؛ قید یکتا و مسیر idempotency دست‌نخورده است.

این تغییرها فقط در مخزن workspace هستند و هنوز روی PostgreSQL تولید اعمال نشده‌اند. آزمون full suite موفق بود: Ruff، mypy روی ۷۹ فایل و **۱۰۰ تست**؛ Alembic یک head مشخص دارد و `git diff --check` موفق است.

## شواهد محلی (نه سرور تولید)

فایل workspace `data/titan.db` یک SQLite محلی است، نه دیتابیس PostgreSQL سرور:

- اندازهٔ فایل: **607,944,704 bytes (~580 MiB)**.
- `market_candles`: **2,179,837 ردیف**؛ در ۸ تایم‌فریم 1m تا 1d، برای **۵۲۸ contract_id**.
- `backtest_runs`: ۱٬۶۶۸؛ `backtest_trades`: ۷٬۵۱۷؛ `funding_history`: ۹٬۸۲۷؛ `open_interest_history`: ۲٬۸۷۵.
- دامنهٔ تاریخی بین تایم‌فریم‌ها متفاوت است: 1d از 25 اکتبر 2022؛ 4h از 27 مارس 2026؛ 1h از 30 سپتامبر 2026؛ 30m از 31 اکتبر؛ 15m از 16 نوامبر؛ 5m از 27 نوامبر؛ 3m از 29 نوامبر؛ 1m از 1 دسامبر تا 2 دسامبر. پس این فایل نمونهٔ کافی برای برآورد نگهداری بلندمدت یا بار واقعی تولید نیست.
- ایندکس اختصاصی `ix_candles_lookup` همان کلید `(contract_id,timeframe,open_time)` قید یکتای `uq_candle_identity` را تکرار می‌کرد. حذف آن باید I/O و فضای ایندکس را کم کند، اما اندازهٔ صرفه‌جویی و زمان query روی PostgreSQL تولید **اندازه‌گیری نشده** است.

**تعداد قراردادهای پوشش‌داده‌شده بدون افت عملکرد:** قابل‌اعلام نیست؛ دادهٔ محلی ۵۲۸ شناسه دارد ولی تست فشار/latency و دسترسی به سرور نداشتیم.

## معماری و یافته‌ها

### دریافت داده و پردازش

- REST client محدودیت concurrency و درخواست در دقیقه، timeout و retry exponential دارد.
- WebSocket reconnect با backoff و jitter دارد. handler پیام را inline اجرا می‌کند و صف محدود/اولویت‌دار بین دریافت و ذخیره‌سازی ندارد؛ بنابراین اگر handler یا DB کند شود، احتمال فشار روی مسیر خواندن وجود دارد. حذف/افت پیام در این کد آزمایش نشده.
- REST reconciliation برای جبران شکاف وجود دارد، اما رفتار واقعی قطع و وصل، backlog و کامل‌بودن recovery از سرور سنجیده نشد.
- همگام‌سازی candleها در DB از کلید یکتای سه‌ستونی استفاده می‌کند و timeframeهای مشترک را با زمان‌بندی due انتخاب می‌کند. `store_candles` ردیف‌ها را از پیش می‌خواند و ORM را به‌روزرسانی می‌کند؛ برای بارهای بزرگ‌تر، upsert دسته‌ای می‌تواند هزینهٔ round-trip و unit-of-work را کاهش دهد، اما باید اتمیک‌بودن، اصلاح candleهای نهایی و تفاوت PostgreSQL/SQLite با benchmark سنجیده شود.
- `sync_core_candles` برای همهٔ contract/timeframeها coroutine می‌سازد و سپس semaphore تعداد درخواست‌های همزمان را محدود می‌کند. تعداد taskهای منتظر می‌تواند بزرگ باشد؛ bounded producer/worker بهتر است، ولی پیش از تغییر، باید مشخص شود این مسیر در production فعال است و واقعاً گلوگاه محسوب می‌شود.

### زمان‌بند و اولویت منابع

- APScheduler هر job را با `max_instances=1` و `coalesce=True` محدود می‌کند و JobLock برای جلوگیری از اجرای تکراری بین پردازش‌ها استفاده می‌شود.
- محدودیت بالا فقط برای **یک job ID** است؛ jobهای متفاوت می‌توانند هم‌زمان CPU/DB/API مصرف کنند. queue سراسری bounded یا scheduler اولویت‌دار صریح مشاهده نشد. بک‌تست batch نیز در همان process معماری جداگانه/منابع رزروشده ندارد.
- بنابراین حفظ latency هشدار در زمان فشار سنگین هنوز تضمین نشده است. راهکار کم‌خطر بعدی، صف bounded با priority برای ingestion/ATL/alert و capacity جداگانه برای research است؛ نباید قبل از مشاهدهٔ concurrency واقعی و بدون test instrumentation deploy شود.

### PostgreSQL و schema

- مدل‌های اصلی SQLAlchemy وجود دارند و کندل‌ها کلید یکتا و query prefix مناسب دارند. برای سایر جدول‌ها ایندکس‌ها باید بر مبنای queryهای پرتکرار و `EXPLAIN (ANALYZE, BUFFERS)` سرور بررسی شوند؛ این اطلاعات را در اختیار نداریم.
- در `Database` فقط `pool_pre_ping=True` تنظیم شده و اندازه/حد overflow/timeout pool قابل‌تنظیم نیست. مقادیر پیش‌فرض SQLAlchemy/asyncpg در هر process، همراه با چند worker/API، ممکن است اتصال کلی را از ظرفیت PostgreSQL بیشتر کند. Pool را بر اساس RAM، `max_connections` و تعداد processها تنظیم کنید، نه با عدد حدسی.
- Compose محلی شامل PostgreSQL 17 و Redis است، ولی این فایل اثبات نمی‌کند Production از همان Compose یا تنظیمات استفاده می‌کند.
- partitioning برای جداول بسیار بزرگ و time-series ارزش بررسی دارد؛ migration partition روی جدول حاوی UniqueConstraint چندستونی به طراحی دقیق کلید partition نیاز دارد و روی production بدون backup/restore rehearsal قابل اعمال نیست.
- Bulk insert/upsert، vacuum/autovacuum، bloat، buffer/cache hit، slow queryها و contention تولیدی اندازه‌گیری نشده‌اند.

### سیاست داده

- پیش از اصلاح، `apply_retention` داده‌های `MarketCandle` قدیمی‌تر از ۱۲۰ روز را بی‌قید حذف می‌کرد؛ این با نیاز نگهداری قیمت برای ATL/تحقیق سازگار نیست. در نسخهٔ workspace این حذف حذف شد.
- اکنون retention فقط ticker تا ۱۴ روز و orderbook تا ۳ روز را پاک می‌کند. اعداد فعلی سیاست کد هستند، نه تأیید نیاز واقعی production؛ TTL باید براساس بازتولیدپذیری و policy مصوب تنظیم شود.
- هیچ کندل یا نتیجهٔ معاملات Paper/سیگنال در این اصلاح حذف نمی‌شود. فشرده‌سازی/آرشیو هنوز طراحی/آزمایش نشده؛ پیش از انتقال باید آرشیو قابل‌بازیابی، checksums، manifest و restore test وجود داشته باشد.

## موارد انجام‌شده در workspace

- `src/titan/workers/jobs.py`: retention کندل را به‌طور کامل متوقف می‌کند و در `SystemEvent` صریح ثبت می‌کند که candle history حفظ شده است.
- `tests/unit/test_retention.py`: آزمون قدیمی‌بودن کندل و باقی‌ماندن آن پس از retention.
- `src/titan/db/models.py`: حذف ایندکس تکراری فقط از metadata مدل؛ UniqueConstraint حفظ شده است.
- `migrations/versions/f4a2c7d91e30_drop_duplicate_candle_index.py`: migration reversible برای drop/recreate ایندکس تکراری. قبل از اجرای آن در production باید backup، فضای آزاد، version فعلی Alembic، زمان lock و plan خروجی روی PostgreSQL بررسی شود.
- آزمون‌ها: `ruff check src/titan tests migrations/...` موفق؛ `mypy src/titan` موفق؛ `pytest -q` برابر **100 passed**؛ `alembic heads` برابر `f4a2c7d91e30 (head)`.

## معیارهایی که هنوز پاسخ قطعی ندارند

| درخواست | وضعیت |
|---|---|
| CPU/RAM عادی و اوج، طولانی‌مدت | نامعلوم؛ SSH رد شد و تست load اجرا نشد |
| فضای دیسک/I/O/رشد PostgreSQL | نامعلوم؛ فقط SQLite محلی اندازه‌گیری شد |
| اتصال‌ها، pool و query پرتکرار | نامعلوم؛ دسترسی DB تولید/pg_stat_statements/EXPLAIN نداریم |
| WebSocket قطع و بازیابی در production | فقط قابلیت reconnect/reconcile در کد دیده شد؛ failure injection انجام نشد |
| queue growth، memory leak، افت بی‌صدای داده | تست end-to-end اجرا نشده؛ صف bounded فعلی برای handler دیده نشد |
| ATL و هشدار در زمان بک‌تست سنگین | اندازه‌گیری نشده؛ benchmark/سرور دسترس‌پذیر نبود |
| قراردادهای بدون افت عملکرد | نامعلوم |
| حداقل سخت‌افزار قابل‌اتکا | قابل تعیین نیست بدون RPS/نماد واقعی/latency/SLO و benchmark |

از دادهٔ محلی نمی‌توان مصرف واقعی سرور یا حجم PostgreSQL را با اطمینان extrapolate کرد. برای برآورد اندازهٔ کار: ۵۰۰ قرارداد × ۳۶۵ روز × ۱٬۴۴۰ کندل روزانهٔ 1m = **۲۶۲٫۸ میلیون ردیف**؛ این فقط شمار ردیف نظری است، نه برآورد GiB. برای تخمین فضا باید اندازهٔ واقعی tuple/index/TOAST و compression با نمونهٔ PostgreSQL اندازه‌گیری شود.

## برنامهٔ پیشنهادی برای تکمیل امن

۱. ابتدا دسترسی فقط‌خواندنی سرور را فراهم کنید: خروجی `free`, `df`, `iostat`, `pidstat`, `docker/systemd`, PostgreSQL `pg_stat_activity`, `pg_stat_database`, اندازهٔ relationها و `EXPLAIN (ANALYZE, BUFFERS)`؛ هرگز خروجی شامل secret یا URL با credential را ثبت نکنید.
۲. ۲۴–۷۲ ساعت metrics پایه (CPU/RAM/IO/DB connections/queue depth/ingest lag/alert latency/REST+WS retry) جمع کنید؛ آستانه‌ها قابل‌تنظیم و health summary از **تلگرام** باشد، نه داشبورد وب.
۳. PostgreSQL pool را در config قابل‌تنظیم کنید، پس از محاسبهٔ سقف اتصال مجموع تمام processها؛ migration ایندکس را در staging با snapshot و rollback rehearsal اجرا کنید.
۴. bounded producer/priority worker برای کارهای research بسازید و capacity رزروشدهٔ ingestion/ATL/alerts را تست کنید؛ هر enqueue ردشده باید metric/event و مسیر replay داشته باشد، نه drop پنهان.
۵. load/failure tests با تعداد واقعی contractهای فعال، قطعی WS، reconciliation REST، DB slowdowns و بک‌تست همزمان اجرا کنید. معیار pass باید ingest gap=0 پس از replay، هشدارهای حیاتی در SLO، pool زیر سقف، صف محدود، و RAM بدون روند رشد پایدار باشد.
۶. برای حجم بلندمدت: monthly partition/archive فقط پس از backup+restore test و حفظ query ATL/research؛ retention خودکار روی کندل خام خاموش بماند.

## توصیهٔ منابع

**حداقل سخت‌افزار تأییدشده: هنوز تعیین نشده است.** هیچ مقدار CPU/RAM/SSD را به‌عنوان ظرفیت آزموده‌شده اعلام نمی‌کنم. برای آینده، ابتدا benchmark روی قراردادهای واقعی و history هدف، سپس انتخاب instance با حداقل ۳۰٪ headroom CPU/RAM، دیسک NVMe با فضای رشد و ظرفیت backup مستقل انجام شود. PostgreSQL و workerهای ingestion/alert نباید با research سنگین در یک pool/process بدون quota مشترک رقابت کنند.

## وضعیت production و ایمنی

- اتصال SSH در این نشست موفق نبود؛ هیچ فایل یا سرویس روی `/opt/titan` تغییر نکرد.
- migration ایندکس روی پایگاه داده اجرا نشد.
- engine، Telegram notifications و trading به‌هیچ‌وجه فعال/غیرفعال یا restart نشدند.
- داشبورد وب ایجاد یا منتشر نشد؛ انتخاب شما برای سلامت سیستم، رابط تلگرام است.
