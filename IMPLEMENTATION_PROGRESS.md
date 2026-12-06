# IMPLEMENTATION_PROGRESS — وضعیت پیشرفت پیاده‌سازی TITAN

> **Historical / point-in-time:** This document includes dated observations and plans, not verified current production state or current code behavior. For current code documentation see [project handbook](docs/PROJECT_HANDBOOK_FA.md).

> این سند فقط وضعیت واقعی و اثبات‌شده را ثبت می‌کند. هر مرحله تا زمانی که تست‌های مربوطه در محیط هدف اجرا و نتیجه‌اش ثبت نشده باشد، «کامل» محسوب نمی‌شود.
> بخش آغازین زیر مربوط به 2026-12-05 است؛ به‌روزرسانی‌های بعدی در انتهای سند و وضعیت مشاهده‌شده در [CURRENT_STATUS_FA.md](docs/CURRENT_STATUS_FA.md) آمده‌اند.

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

---

## به‌روزرسانی اجرایی ۲۰۲۶-۱۲-۰۵ — اجرای کامل DB-1، Clean-Slate و دروازهٔ تعاملی سیگنال

### ۱) اجرای DB-1 روی Production (تأییدشده توسط مالک)
- **مهاجرت `c8f1a2b3d4e5` و تنظیمات PG Profile A** (`05:49:58Z`): جدول‌های `candle_sync_state`/`timeframe_sync_state`/`runtime_state`، حذف Parallel Seq Scan با `LATERAL`/`DISTINCT ON`، Rate Limiter اتمیک Redis (Lua)، OI با سقف ۱۷۱/دقیقه + Carry-forward، Retention دسته‌ای ۲۵هزار ردیفی با کف ۲٬۲۰۰ کندل بسته و پنجرهٔ حفاظت‌شده، `shared_buffers=512MB` و `idle_in_transaction_session_timeout=15000`.
- **رفع گلوگاه‌های Soak:**
  - `be6da4207e9f`: حذف HTTP از تراکنش باز در `PriorityHttpLimiter`، `dispatch_selected` سه‌فازی، Backoff کوتاه تلگرام (۵s/۳s + `_send_lock`) و HTTP پیش از session در `api/market.py` → **۰ FATAL**.
  - `61177ae2e74e`: استفادهٔ مجدد از پنجرهٔ Gap-Scan (حذف خواندن مضاعف ۲٬۰۰۰ ردیف)، Upsert مشروط `IS DISTINCT FROM`، Pool ردیس ۱۶ با تایم‌اوت ۳s/۲s و Cooldown ۱۵s → ۰ Fallback ردیس.
  - `322463c8c6f4`: Memoization فریم‌های پانداس و `true_range` با NumPy در موتور کوتاه‌مدت (۷۸→۱۵ پک اندیکاتور، بیت‌اکزکت؛ تسریع Setups **8.49×** و MTF **4.58×**).
  - `83edabe7fc9f`: قفل `_eval_lock` برای جلوگیری از اتصال اضافی کلاینت ردیس (`Too many connections`)، `toobit_max_concurrency=12`، اولویت `1m`-first.
- **Clean Slate (`07:11:21Z`):** پس از بکاپ `pre_cleanslate_20261205T070903Z.dump` (172MB، بدون کندل)، ۲۸ جدول داده/صف/کش قدیمی TRUNCATE شد (`signals=0`, `paper_trades=0` تأیید شد؛ هیچ رکورد حسابرسی محافظت‌شده‌ای حذف نشد؛ `telegram_update_offset` حفظ شد). حجم دیتابیس **3354MB → 1911MB**؛ Cache Hit گرم (دلتای ۶۰ ثانیه) **93.65%**.
- **یافتهٔ Soak گرم (`07:14–07:55Z`) روی `83edabe7`:** اجرای `1m`-only بدون رقابت **18.24s** بود، اما میانگین ۳۴ اجرای SMD به **49.59s (p95=83.04s)** رسیده بود. ریشه: (الف) همهٔ تریگرهای Interval از لحظهٔ بوت (`:23.50`) لنگر خورده بودند و Jobهای سنگین در یک ثانیه برخورد می‌کردند؛ (ب) SMD از `:23` شروع می‌شد (تأخیر ذاتی ≥۲۳s برای کندل `:00`)؛ (ج) `3m`/`5m` با وجود `1m` تازه، ۵۱۳ درخواست HTTP اضافه در لین `PRIORITY_NORMAL` می‌زدند.

### ۲) دروازهٔ تعاملی سیگنال کوتاه‌مدت (`d9e1f2a3b4c5`) + فازبندی SMD و مشتق‌سازی `3m/5m`
- **طبق تصمیمات مالک (`live_guard`, `edit_and_reply`, `per_chat`, `fixed_24h`):**
  - هر پیام سیگنال دارای «✅ وارد میشم» / «❌ وارد نمیشم` است؛ رد کردن یا سپری‌شدن ۱۵ دقیقه از اولین عرضه (`first_offered_at` ثابت) پیام تلگرام را دوطرفه حذف و پایش را متوقف می‌کند؛ پیشنهادهای تأییدنشده **صفر** فراخوانی HTTP پایش مصرف می‌کنند.
  - ورود: بررسی ترکیبی کندل‌های بستهٔ `1m` دیتابیس از `data_timestamp` + کندل جاری/تیکر زندهٔ توبیت (`c`/`lastPrice` با گارد تازگی ۹۰s) **خارج از تراکنش DB**؛ مجاز در ناحیهٔ ورود ±۰.۵٪ (`50bps` با `Decimal`)، عدم تماس قبلی SL/TP1 و RR مؤثر ≥ ۱.۰ تا TP1؛ ثبت قیمت واقعی لحظهٔ کلیک (`entry_price`). نامعتبر/دیررس → پاپ‌آپ `show_alert` + حذف پیام؛ ناقص/خطای صرافی → `DEFER` بدون تغییر وضعیت.
  - پایش مستقل هر چت (`per_chat`): یک fetch به ازای هر نماد یکتا (`O(symbols)`؛ حداکثر ۲۴ نماد در هر تیک ۱۵ ثانیه‌ای)، قاعدهٔ محافظه‌کارانهٔ **SL-first** در کندل دوبیتی، ارزیابی کندل در حال تشکیل با نگه‌داشتن `bars_cursor` روی `open_time` برای گسترش سایه بدون اعلان تکراری، و `TIME_STOP` ثابت ۲۴ ساعته.
  - خروجی: ویرایش همان پیام اصلی (حذف دکمه‌ها) + **Reply** صوتی کوتاه برای هر TP/SL/`TIME_STOP` از طریق Outbox سه‌فازی (claim+commit → HTTP بدون اتصال DB → finalize+commit) با بازیابی claim کهنه >۱۲۰s.
  - جدول‌های جدید: `short_term_signal_subscriptions` (PK ترکیبی `(signal_id, chat_id)` + ایندکس جزئی `AWAITING`) و `short_term_subscription_events` (`UNIQUE(signal_id, chat_id, event_type)`). Retention: حذف رویدادها و اشتراک‌های پایان‌یافته پس از ۱۴ روز با پشتیبانی PK ترکیبی؛ پنجرهٔ حفاظت کندل شامل `data_timestamp - 2d` سیگنال‌های دارای اشتراک `AWAITING`/فعال.
- **فازبندی قطعی روی ساعت دیواری UTC (CronTrigger):** `shared-market-data` در `:02` هر دقیقه (بلافاصله پس از بسته‌شدن `1m`)؛ تکمیل `1m` برای همهٔ ۵۱۳ نماد پیش از سایر TFها؛ مشتق‌سازی محلی بیت‌اکزکت `3m`/`5m` از `1m` بسته‌شده (`market_data_derive_from_1m=True`؛ صرفه‌جویی ۵۱۳ درخواست HTTP در هر چرخهٔ چند TF با fallback خودکار به HTTP در صورت gap)؛ پراکندگی `short-term-signals` (`*/2:26`)، `asset-scoring` (`*/5:48`)، `core-intelligence` (`3-59/5:40`; ابتدا `1-59/5:16` بود و پس از Soak با تصمیم مالک بازفازبندی شد) و سایر Jobها در ثانیه‌های غیرمتداخل. در صورت تغییر دورهٔ پیش‌فرض در env، تریگر به Interval برمی‌گردد.
- **وضعیت آزمون پیش از استقرار:** روی PG17 + Redis 7 یک‌بارمصرف (Python 3.12): **226 passed, 0 failed, 0 skipped**؛ `DRIFT_COUNT=0`؛ Downgrade/Upgrade `d9e1f2a3b4c5 ↔ c8f1a2b3d4e5` موفق؛ `ruff` و `mypy` (۸۲ فایل) تمیز. `TITAN_TRADING_ENABLED=false` و تغییر Break-even مربوط به `PaperTrade` (فاز ۴) همچنان اعمال‌نشده است.

## ۲۰۲۶-۱۲-۰۶ — شروع بازطراحی استراتژی در محیط محلی (در جریان، بدون Deploy)

- نسخهٔ مبنا `e555eec`، پشتیبان Git قابل‌تأیید `/home/user/titan-pre-strategy-upgrade.bundle`؛ سرور و دیتابیس تولید بازدید یا تغییر نشدند.
- باگ drawdown صفر و lookahead حجم در مدل نقدشوندگی/impact بک‌تست اصلاح شد؛ مدل و fingerprint نسخه‌گذاری شدند. این کار سایر نواقص execution/funding/liquidation را حل نمی‌کند.
- BEST طبق تصمیم مالک به حداکثر سه نامزد در مجموع دو جهت تغییر یافت؛ سقف لغزان محافظه‌کارانه سه تلاش برای همهٔ جهت‌هاست. PostgreSQL concurrency در این محیط به دلیل نبود سرویس یک‌بارمصرف هنوز اجرا نشده است.
- نسخهٔ آزمایشیِ جدا از عملیاتی برای Context، H2/L2 و breakout اضافه شد. هیچ موردی promote یا به Telegram/Paper متصل نشده است. سایر خانواده‌ها و bottom محلی/ساختاری پیاده نشده‌اند.
- بک‌تست نمونهٔ بسیار محدود و اکتشافی روی کندل‌های عمومی Toobit انجام شد؛ [BACKTEST_RESULTS.md](BACKTEST_RESULTS.md). شواهد برای ارزیابی آماری یا promotion کافی نیست.
- Full suite نهایی محلی: 229 passed، 11 skipped (PG/Redis)، بدون هشدار؛ `ruff check src tests` و `mypy src` موفق، Alembic head `d9e1f2a3b4c5`. هیچ Push یا Deploy انجام نشده است.

## ۲۰۲۶-۱۲-۰۶ — تست سرویس‌های یک‌بارمصرف روی میزبان

- کلید SSH با fingerprint مستقلاً اعلام‌شدهٔ مالک پیش از احراز هویت تأیید شد. PostgreSQL 17 و Redis 7 موقت در کانتینرهای جداگانه، با سقف منابع و دسترسی فقط loopback، ساخته شدند؛ تست‌ها از طریق تونل SSH و به هیچ وجه روی دیتابیس تولید اجرا نشدند.
- روی schema تازه migrate شده تا `d9e1f2a3b4c5`: کل مجموعه **240 passed, 0 failed, 0 skipped**؛ Python محلی 3.13. Ruff و Mypy موفق. آزمون رقابت جهت‌های مختلف در PostgreSQL اجرا شد. پیش از اجرای نهایی، یک آزمون به علت محدودیت ۳ ثانیه‌ای اتصال تونلی شکست خورد؛ timeout آزمون به ۲۰ ثانیه افزایش یافت، بدون تغییر assertion. اجرای دیگری بر اثر دادهٔ مانده در DB آزمایشی بازاستفاده‌شده ناموفق شد؛ اجرای نهایی پس از بازسازی کامل schema موقت انجام شد.
- کانتینرهای موقت و تونل پس از آزمون حذف/متوقف شدند. مشاهدهٔ مقطعی پس از آزمون: worker، PostgreSQL و Redis عملیاتی healthy بودند؛ تضمین سلامت آتی نیست.
- آزمایش تاریخی معتبر و promotion استراتژی‌ها هنوز انجام نشده است؛ این نتیجه صرفاً صحت تست‌های نرم‌افزاری را در شرایط فوق نشان می‌دهد.

### استقرار کنترل‌شدهٔ همان نسخه — ۲۰۲۶-۱۲-۰۶

- به درخواست مالک پس از تست‌ها worker به `titan-worker:strategy-fc00c9c` تغییر کرد؛ نسخهٔ source در `fc00c9c` است و image مبتنی بر `titan-worker:00248a633725` است. مخزن `/opt/titan` عمداً روی `192dbd9` باقی است؛ بنابراین برای build مجدد نباید آن را به‌جای source ایمیج فعلی فرض کرد. سورس build در `/opt/titan-verify/strategy-fc00c9c` نگهداری شده است.
- پیش از cutover، بکاپ کامل فشردهٔ `/opt/titan-backups/pre_strategy_20261206T163448Z.dump` (~478MB) با دسترسی محدود و sha256 ساخته و catalog آن با `pg_restore -l` خوانده شد؛ **restore کامل آزمایش نشده است**. بکاپ env قبل از تغییر tag در مسیر محافظت‌شدهٔ `/opt/titan-backups/env.pre_strategy_fc00c9c` است؛ محتوا محرمانه است.
- worker قبلی قبل از ساخت نمونهٔ جدید متوقف شد تا دو نسخه با advisory lock متفاوت هم‌زمان اجرا نشوند. PostgreSQL و Redis ری‌استارت نشدند؛ migration وجود نداشت. tag جدید در env امن سرور ثبت شد. rollback اجرایی: جایگزینی worker با image `titan-worker:00248a633725` و بازگردانی tag به همان مقدار؛ داده‌های تولید نباید برای rollback کد بی‌دلیل restore شوند.
- حدود یک دقیقه پس از استقرار: worker، PG و Redis healthy؛ worker صفر restart؛ `short-term-selection` دو موفق، `atl-monitor` یک موفق و سایر jobهای نشان‌داده‌شده موفق یا در حال اجرا بودند؛ یک نوبت `shared-market-data` به علت هم‌پوشانی SKIPPED شد. این فقط بررسی اولیه است نه soak بلندمدت یا تضمین ارسال صحیح تلگرام.
- هیچ strategy prototype فعال یا promote نشده است؛ اعتبارسنجی تاریخی مستقل Context/H2-L2/Breakout و مدل execution همچنان ناقص است.

## ۲۰۲۶-۱۲-۰۶ — مرحلهٔ A و آغاز B / بررسی تأخیر

- GitHub در بررسی مستقیم: `main=e555eec` و شاخهٔ تحقیق در زمان بررسی `471b8a7`. Production: worker ایمیج `strategy-fc00c9c`، سورس build `fc00c9c`، سورس `/opt/titan` برابر `192dbd9`. این‌ها یک commit واحد نیستند. PostgreSQL و Redis و worker healthy؛ بدون Restart جدید، مهاجرت یا بکاپ جدید در این مرحله.
- منابع نمونه‌ای: ۱ vCPU، RAM ۱.۹GiB با ۷۸۸MiB available، دیسک ۵۸٪، DB ۲۷۶۶MB، Redis حدود ۱.۲۷MiB، ۱۴ اتصال PG و صفر انتظار قفل در لحظهٔ مشاهده. ۵۱۳ قرارداد فعال crypto perpetual. این snapshot ظرفیت تضمینی نیست.
- ساعتی پیش از بررسی: `short-term-signals` ۲۹ موفق، میانگین ۴۸.۹s و بیشینه ۱۳۱s؛ `shared-market-data` ۴۶ موفق و ۲ skipped، میانگین موفق‌ها ۴۸.۷s و بیشینه ۱۵۵.۷s. snapshot سرور زمان‌مند است.
- commit کد `3c1ebbc`: کنترل ترتیب، گپ، OHLCV و پرچم کندل بسته در صورت وجود؛ محدودکردن ردیف‌های قابل‌مشاهدهٔ generate؛ درج context در fingerprint؛ ثبت equity نهایی بعد از بستن اجباری. تست هدفمند ۱۹ موفق، کل local ۲۳۳ موفق / ۱۱ skipped به علت نبود PG/Redis موقت. Ruff/Mypy موفق. تغییرات تحقیقاتی در این مرحله به Production deploy نشده‌اند.
- خطر باقی‌مانده: `prepare` همچنان کل frame را می‌بیند؛ عدم lookahead در ویژگی‌ها اثبات نشده. نواقص funding، liquidation، spread، latency، partial fill و ترتیب رویدادها هنوز مانع اعتبار یا promotion هستند. تکمیل مدل نیازمند دادهٔ timestamped دقیق و آزمون مستقل است.
- ارسال بلادرنگ هنوز اصلاح نشده و SLO هنوز اثبات نشده. `discovered_at → dispatch_at` برای ۸ نامزد پس از استقرار قبلی p50=205.2s، p95=321.9s، p99=329.5s؛ این فاصله پایان ارسال/Telegram ACK نیست، نمونه بسیار کوچک است. کل ۲۴ ساعت ۱۲۷۴ نمونه، p50=207.1s و p95=371.3s، شامل نسخه‌های مختلف.

### اجرای تست یکپارچهٔ مجدد — ۲۰۲۶-۱۲-۰۶
روی کد `3c1ebbc` و شاخهٔ `6438564`، PostgreSQL 17 و Redis 7 موقت با منابع محدود و schema تازه ایجاد شد؛ **244 passed, 0 failed, 0 skipped**. کانتینرهای آزمایشی و تونل پس از پایان حذف شدند. نسخهٔ تولید تغییری نکرد (`strategy-fc00c9c`)؛ این تست‌ها پایان مأموریت یا رفع تأخیر ارسال نیستند.

اندازه‌گیری تکمیلی `closed_at` پنجره تا `sent_at` تأییدشدهٔ Telegram برای ۱۱ پیام پس از cutover قبلی: p50=4.95s، p95=90.21s، p99=113.73s. این صرفاً timestampهای ثبت‌شدهٔ موجودند و انتخاب‌شدن تک‌تک نامزدها یا زمان شروع HTTP را ندارند؛ نمونه کوچک و با اثر صف/retry است و معیارهای ۲/۵ ثانیه تأیید نشده‌اند.

### استقرار `67d3dd1` — ۲۰۲۶-۱۲-۰۶
پس از 244 تست موفق، اصلاحات تحقیقاتی `3c1ebbc` در ایمیج `titan-worker:67d3dd1` مستقر شد. revision کامل image `67d3dd16a93b7dc056b601276977d461fb0786c2` است؛ ۸۴ فایل Python تصویر با سورس commit برابر تأیید شدند. کار عملیاتی هنوز تمام نشده: این استقرار صرفاً guardrails بک‌تست است و تأخیر تلگرام، WS و اعتبارسنجی استراتژی‌ها را تکمیل نکرده است. جزئیات در `DEPLOYMENT_LOG.md`.

### اصلاح حذف پیام پس از مهلت تصمیم — ۲۰۲۶-۱۲-۰۶
پس از رسیدن مهلت، تصمیم انقضا زیر قفل ثبت و درخواست حذف پیام اصلی در context اشتراک پایدار می‌شود. در خطای Telegram، خاموش بودن آن یا نبود شناسه، درخواست حذف باقی می‌ماند و در sweep بعدی دوباره بررسی می‌شود؛ نتیجهٔ «پیام پیدا نشد» فقط برای خطای مشخص Telegram پذیرفته می‌شود. پیام اشتراک ENTERED در sweep انقضا حذف نمی‌شود. این تغییر migration ندارد. نمونه‌های قبلاً منقضی‌شده فاقد نشانگر جدید، به‌صورت خودکار برای حذف مجدد انتخاب نمی‌شوند.

### لحن محاوره‌ای Telegram — ۲۰۲۶-۱۲-۰۶
قالب‌های سیگنال، نتیجه، ATL و بازار؛ متن گیت تعاملی، خطاها؛ منو، دکمه و گزارش‌های bot به لحن محاوره‌ای بازنویسی شدند. برچسب `حد بگایی (SL)` معادل حد ضرر است؛ مقدار، precision، برچسب TP/SL، عدم قطعیت و callback شناسه‌ها حفظ شدند. مقایسهٔ AST پس از نرمال‌سازی رشته‌های فارسی نشان داد ساختار منطقی چهار فایل تغییر نکرده است. پیام‌های قدیمی ذخیره‌شده در payload صف retry یا پیام‌های قبلاً تحویل‌شده الزاماً بازنویسی نمی‌شوند.
