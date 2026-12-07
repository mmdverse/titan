# گزارش وضعیت فعلی پروژه TITAN — ۲۰۲۶-۱۲-۰۷

> **به‌روزرسانی پس از ادغام (همان روز، ~۰۳:۳۰ UTC):** شاخهٔ تحقیق در `main` ادغام و به گیت‌هاب push شد: `main` اکنون **`026a8a2`** = (`31d4f37` research) + (`1e1e26a` fix retention، از بیرون آمده بود) + این گزارش. روی سرور نیز clone توسعه در **`/opt/titan-dev`** (همان `026a8a2`) ساخته شد و گیت کامل **روی PG17+Redis7 ایزولهٔ لوپ‌بک** اجرا شد: **`251 passed, 0 failed, 0 skipped`**، ruff/mypy تمیز، `alembic upgrade head` از دیتابیس خالی → `d9e1f2a3b4c5`، `alembic check` بدون Drift. کانتینرهای تست حذف شدند؛ **تولید دست‌نخورده است** (`titan-worker:5dc06d5` در حال اجرا). یافته‌های نو: **`TRADE_SIGNALS=true` (از ۲۰۲۶-۱۲-۰۷ ۰۲:۲۰ UTC) و `ATL_ALERTS=true` (از ۲۰۲۶-۱۲-۰۷ ۰۰:۲۸ UTC)** روشن شده‌اند؛ job `retention` در ۲۴ ساعت گذشته **۳ بار FAILED** (همگی ریشهٔ `UndefinedTable _ret_candle_cutoffs` — همان باگی که `1e1e26a` رفع می‌کند) و تولید هنوز آن fix را ندارد؛ `paper_trades` همچنان **۰ ردیف**؛ burst تاییدیه‌های ATL در ۲۰۲۶-۱۲-۰۵ (۶۸۰ × `ATL_CONFIRMED`) بازهٔ اولیهٔ backfill بود و تاکنون فقط ۷ پیام `ATL_ALERT` ارسال شده است. فلگ‌ها را کسی به‌جز مالک نباید تغییر دهد؛ این گزارش فقط مشاهده است.

**مبنای کد (پیش از به‌روزرسانی):** GitHub `main` = `e555eec`؛ شاخهٔ `origin/research/strategy-upgrade-20261206` = `31d4f37`.
**بخش راستی‌آزمایی‌شده در همان محیط (همان روز، پیش از به‌روزرسانی):** روی `main`: ruff تمیز، mypy ۸۲ فایل، **220 passed / 11 skipped**، head `d9e1f2a3b4c5`. روی شاخهٔ تحقیق (worktree سپس حذف شد): **239 passed / 12 skipped**.
**بخش راستی‌آزمایی‌نشده در آن زمان:** Production پس از آن با SSH بررسی شد (پایین). وضعیت زندهٔ کنونی همیشه باید دوباره فقط‌خواندنی سنجیده شود.

---

## ۱) معماری و قابلیت‌های موجود

جریان کلی (طبق کد، نه الزاماً تولید):

```text
Toobit public REST/WS → universe (crypto perpetual) → shared collector → PostgreSQL
  → short-term scenarios/selection/lifecycle (+ gate تعاملی)
  → ATL تاریخی (تمام قراردادهای واجد شرایط، نه Core 50)
  → market anomalies / overview
  → intelligence → research/backtest/validation → assignments → strategy signals → paper trading
  → notifications (قالب فارسی، dedup، outbox سه‌فازی، Reply به پیام اصلی) → Telegram Bot (long polling)
```

- **PostgreSQL 17** دیتابیس تولید است (`d9e1f2a3b4c5`); SQLite فقط توسعه/تست. **Redis 7** برای rate limiter مشترک HTTP/Toobit (Lua، سریال‌شده).
- Worker: APScheduler با `max_instances=1`، قفل بین‌پردازشی با **advisory lock سطحی سشن روی اتصال اختصاصی `titan-job-locks`** (آزادسازی خودکار هنگام crash)، فازبندی Cron روی ساعت دیواری UTC (SMD در `:02`، core-intelligence در `m=3-59/5 :40` و…).
- API + داشبورد در کد هستند ولی **deploy نشده‌اند** (پروفایل `web` در Compose؛ سیاست Telegram-only).
- هیج مسیر سفارش واقعی وجود ندارد؛ `TITAN_TRADING_ENABLED=false` و تنظیم `true` رد می‌شود.
- ماژول‌ها (LOC تقریبی): short_term ~2885، notifications ~2734، market_data ~2267، research ~2060، strategy/strategies ~1214، intelligence ~917، universe ~816، assets ~721، paper ~610، atl ~492، monitoring ~439، risk ~282. کل ~۲۱٬۳۰۰ خط Python + ۴۹ فایل تست (۲۱۶ تابع تست).

## ۲) وضعیت واقعی هر موتور

| موتور / زیرسیستم | وضعیت کد | وضعیت تولید (طبق آخرین snapshot) |
|---|---|---|
| **Short-Term Signals** (سناریو LONG/SHORT، امتیاز، ۱m/۳m/۵m/۱۵m + TF بالاتر برای زمینه) | پیاده و تست‌شده؛ memoization بیت‌اکزکت (۸٫۵× Setups)؛ انتخاب با صف رتبه‌بندی + گیت ورود زنده ±۵۰bps + RR≥۱؛ TTL تصمیم ۱۵ دقیقه؛ TIME_STOP ثابت ۲۴h؛ پایش per-chat هر ۱۵s (SL-first) | **سیگنال‌ها ساخته می‌شوند ولی `TRADE_SIGNALS=false` است** (خاموش‌شده از سمت ربات، `2026-12-05 08:05Z`)؛ تحویل در فاز delivery با `DISABLED` بسته می‌شوند (982 CLOSED / 25 INVALIDATED در لحظهٔ مشاهده). تصمیم مالک لازم است. |
| **ATL تاریخی** (`atl/engine.py`) | پیاده: pagination معکوس کندل 1d (۵۰۰تایی)، fingerprint قرارداد، چرخش ۱۵ قرارداد/دقیقه، تأیید شکست فقط با close بستهٔ 1m زیر کف؛ `READY` نیازمند تاریخ listing + بدون gap | در حال bootstrap؛ آخرین گزارش کامل: ۱۳۰ state همه BOOTSTRAPPING و ۶۴٬۴۳۹ کندل روزانه (۲۰۲۶-۱۲-۰۳). BTC از ۲۰۲۱-۱۲-۰۵ و به‌دلیل نبود `listed_at` در Toobit برای همیشه **PARTIAL** خواهد ماند؛ ۵۱۳ قرارداد واجد شرایط در scope. `ATL_ALERTS=false`. پوشش نهایی و گزارش موجودی هنوز تولید/تأیید نشده. |
| **Market anomalies / overview** | پیاده؛ دادهٔ کهنه حذف/علامت‌گذاری؛ `NO_DATA` صادقانه | job فعال؛ `MARKET_ANOMALIES=false` طبق آخرین بررسی. |
| **Core intelligence / regime / scoring** | پیاده؛ core-intelligence ~۸۵–۹۲s CPU-bound روی ۱ هسته؛ به فاز `:40` منتقل شد | فعال؛ علت اصلی باقی‌ماندهٔ p95 تأخیر 1m. |
| **Research / Strategy Lab / Backtest / Validation** | پیاده؛ causal backtester نسخهٔ `causal-guardrails-v2` (شاخهٔ تحقیق: guard ترتیب زمانی ورودی + حسابداری equity نهایی + fingerprint مدل اجرا)؛ ۱۹ استراتژی/خانواده ثبت شد؛ ۱٬۲۱۶ بک‌تست روی BTC/ETH؛ **هیچ استراتژی‌ای promote نشد** و هیچ‌کدام از شرایط sample اعتبارسنجی را نگذراند؛ DSR/PBO اعمال نشده | assignment سیگنال وجود ندارد؛ فقط شاخهٔ `research/…` این اصلاحات را دارد. |
| **Paper Trading** | پیاده (TP مرحله‌ای، break-even، funding، slippage حجمی، SL-first) | `paper_trades=0` در تمام مشاهدات ثبت‌شده؛ هیچ معامله‌ای باز نیست. |
| **Notifications / Telegram** | قالب‌های فارسی + Reply به پیام اصلی + dedup + outbox سه‌فازی (claim→HTTP بدون DB→finalize) + 429 backoff محدود + TTL/حذف پیام انقضای تصمیم (`78a9fa8`، فقط شاخهٔ تحقیق) + لحن محاوره‌ای (`5dc06d5`، فقط شاخهٔ تحقیق) | ربات long polling فعال؛ تحویل شبکه‌ای تضمین‌شده نیست (at-least-once). |
| **WebSocket market data** | کد reconnect/backoff دارد | **پیاده‌سازی‌شده یا اثبات‌شده در تولید نیست**؛ مسیر live مبتنی بر `trade` همچنان برنامهٔ فاز ۲ است. |
| **Floors (ساختاری)** | بازنشسته (`b998be7`)؛ جدول‌ها/گزارش‌های قدیمی تاریخی‌اند | غیرفعال. |
| **API / Dashboard** | موجود در کد | deploy نشده (تصمیم درست طبق سیاست). |

## ۳) کارهای انجام‌شده و ناقص

**انجام‌شده (در `main` یا شاخهٔ تحقیق، تست‌شده محلی/گیت PG):**
- DB-1 کامل: `candle_sync_state` O(1)، حذف Parallel Seq Scan با `LATERAL`/`DISTINCT ON` + مسیر Index-Only برای clean tail، Summary تک‌ردیفی در PG، Retention دسته‌ای ۲۵٬۰۰۰ ردیفی با lookback-safe و کف ۲٬۲۰۰ کندل بسته و حفاظت سیگنال/معامله فعال، bulk upsert شرطی (`IS DISTINCT FROM`)، ایزوله‌سازی خطای commit هر قرارداد، گیت قفل Advisory سشن + `_held_pg` (رفع قفل re-entrant).
- گیت تعاملی سیگنال کوتاه‌مدت (`afade98` + `d9e1f2a3b4c5`) با تست رقابت دو کلیک هم‌زمان.
- مشتق‌سازی بیت‌اکزکت 3m/5m از 1m (`http_saved=513` هر چرخه).
- فازبندی Cron و رفع برخورد jobها؛ Warm Cache Hit ≈ ۹۳–۹۵٪؛ SMD میانگین 45.56s (از 64.73s).
- Memoization اندیکاتورها (بیت‌اکزکت) → 8.5× سریع‌تر.
- مستندات جامع (HANDBOOK_FA، architecture، engines، data-model، operations، ADRها و گزارش‌ها).
- شاخهٔ تحقیق (deploy شده روی تولید طبق snapshot، **ادغام‌نشده در `main`**): fix حذف پیام انقضای تصمیم + retry (`78a9fa8`)، لحن فارسی محاوره‌ای تلگرام (`5dc06d5`)، causal backtest guardrails v2 + combined signal selection (`8366362`، `3c1ebbc`)، brooks experimental، گیت کامل روی PG/Redis ایزوله (`67d3dd1` → `231+ passed` طبق snapshot `af21ff5`).

**ناقص / باز (نباید انجام‌شده فرض شوند):**
1. **ناهماهنگی Git/تولید:** تولید روی ایمیج `5dc06d5` (شاخهٔ تحقیق) است؛ `/opt/titan` روی `192dbd9`؛ `main` روی `e555eec`. هیچ‌کدام یکی نیستند. ادغام شاخهٔ تحقیق در `main` و tag/release رسمی انجام نشده.
2. نتیجهٔ نهایی **ATL bootstrap** (پوشش ۵۱۳ قرارداد، گزارش موجودی، earliest/exhausted/gaps هر قرارداد) ثبت نشده؛ `ATL_ALERTS` خاموش است.
3. **`TRADE_SIGNALS` خاموش** از ۲۰۲۶-۱۲-۰۵؛ هیچ تصمیم مالک ثبت نشده. سیگنال‌ها ساخته و بی‌صدا بسته می‌شوند.
4. تلگرام **at-least-once** است؛ وضعیت UNKNOWN پس از قطعی پاسخ Telegram به ازای هر پیام ممکن است نامعلوم بماند (فاز ۵ Outbox کامل نشده).
5. WebSocket live، Live Trade Monitor (بیت‌اکزکت Decimal tick-by-tick)، BEST (۳ برتر هر جهت) و تفکیک نقش‌های live/analytics/notifier — **شروع‌نشده** (فازهای ۲–۵).
6. بکاپ خودکار زمان‌بندی‌شده + restore rehearsal + کپی off-host وجود ندارد (فقط dumpهای دستی؛ آخرین restore کامل تست‌شده روی PG یک‌بارمصرف در ۲۰۲۶-۱۲-۰۵ 05:07Z).
7. ارتقای منابع / کاهش فراوانی core-intelligence (تصمیم مالک برای گیت p95<15s؛ روی ۱ vCPU از نظر فیزیکی ممکن نیست).
8. اعتبارسنجی research: هیچ استراتژی‌ای promote نشده؛ DSR/PBO و OOS چندگانه‌جهتی اعمال نشده؛ شواهد کافی برای Paper/Shadow نیست.
9. Partitioning ماهانه `market_candles` + آرشیو (DB-3) طراحی‌شده، شروع‌نشده (حجم ~۲.۳۶GB در ۲۰۲۶-۱۲-۰۵ و در حال رشد).
10. `ruff format` و lint migrations همچنان بدهی تاریخی (101 خطا روی migrations؛ بازنویسی migrations اعمال‌شده مجاز نیست).
11. چرخش اسرار لو رفته در گفتگوهای قبلی (رمز سرور/توکن گیت‌هاب/توکن ربات) — طبق گزارش ۲۰۲۶-۱۲-۰۳؛ وضعیت انجام آن نامعلوم است.

## ۴) باگ‌ها و ریسک‌های مهم

1. **تولید ≠ GitHub `main`.** رول‌بک/بازاستقرار از `main` باعث از دست رفتن fix حذف پیام انقضا و لحن جدید تلگرام می‌شود؛ هر Deploy باید از شاخهٔ مشخص و tag‌شده انجام شود.
2. **خاموشی بی‌صدای تحویل:** با `TRADE_SIGNALS=false`، سیگنال‌ها ساخته و با `DISABLED` بسته می‌شوند؛ نبود پیام در تلگرام به معنی «نبود سیگنال» نیست.
3. **p95 تأخیر 1m = 118s** (پس از بازفازبندی)؛ هدف p95<15s روی ۱ vCPU محقق نمی‌شود؛ core-intelligence هر ۵ دقیقه هسته را ~۹۲s اشغال می‌کند.
4. **ATL `READY` عملاً دست‌نیافتنی** چون Toobit `listed_at` نمی‌دهد → همهٔ قراردادها `PARTIAL` می‌مانند؛ هر گزارش بیرونی باید «پایین‌ترین در داده‌های موجود» بگوید، نه «کف تاریخی قرارداد».
5. **ATL آلودگی داده:** شکست با سایه provisional است؛ تأیید فقط با close بستهٔ 1m؛ gap در 1m وضعیت READY→PARTIAL را پایین می‌آورد؛ نبود کندل = عدم قطعیت، نه سالم بودن.
6. **قفل jobها رقابت بین jobهای متفاوت را حل نمی‌کند** (فقط همان job)؛ روی ۱ vCPU همگرایی CPU همچنان ریسک است.
7. **Telegram:** dedupe/retry هست ولی exactly-once نیست؛ پاسخ به پیام اصلی برای همهٔ مسیرها تضمینی نیست؛ حذف پیام‌های انقضا وابسته به دسترسی ربات (ادمین/حذف خودکار) است.
8. **Retention فعال:** کندل‌های 1m–4h طبق سیاست پاک می‌شوند؛ تاریخچهٔ ATL در `ATLHistoricalCandle` جدا نگه داشته می‌شود ولی هر تغییر سیاست نیازمند بکاپ است.
9. **Research:** نتایج اکتشافی‌اند؛ چندآزمایشی اصلاح‌نشده؛ spread/funding/latency/mark-price liquidation در `causal-guardrails-v2` کامل حل نشده؛ promote ممنوع تا شواهد Paper/Shadow.
10. **اسرار:** `.env` سرور هرگز خوانده/چاپ نشده (خوب)، ولی مواردی قبلاً در گفتگو لو رفته‌اند؛ rotate نشده‌اند (نامعلوم).
11. **دادهٔ محلی `data/titan.db`** (SQLite قدیمی، ~580MB) فقط توسعه است؛ به‌عنوان منبع حقیقت استفاده نشود.
12. **تست‌های PG/Redis** (۱۱ عدد) امروز محلی اجرا نشدند؛ آخرین گیت ثبت‌شده 231 passed روی PG17+Redis7 (commit `cbaa9c8`)؛ روی شاخهٔ تحقیق `67d3dd1` روی سرویس‌های ایزولهٔ هاست تولید تکرار شد.

## ۵) دیتابیس و مدیریت منابع

- **PG 17.12** با Profile A (`shared_buffers=512MB`، `effective_cache_size=1.28GB`، `random_page_cost=1.1`، `jit=off`، `max_parallel_workers=1`، `idle_in_transaction_session_timeout=15s`، `pg_stat_statements` فعال). Cache hit گرم ≈ **92.8–94.9%**. حجم DB: 3354MB → 1911MB پس از Clean Slate (۲۰۲۶-۱۲-۰۵) → **~2361MB** (همان روز). Growth driver اصلی: `market_candles`.
- **امروز تأیید شد:** `alembic heads` = `d9e1f2a3b4c5`؛ Round-trip migration در گذشته (upgrade/check/downgrade/upgrade) موفق؛ `DRIFT_COUNT=0`.
- **Redis 7:** فقط باکت‌های ephemeral وزن Toobit؛ maxmemory 64mb، `allkeys-lru`، بدون AOF/RDB. سقف مشترک 2400 req/min (زیر سقف 3000 صرافی) + زیر-بودجهٔ 900 برای P2 + OI batch چرخشی 171/min با carry-forward.
- **Poolها:** Worker DB 6+4؛ Bot DB 2+1 (قابل تنظیم)؛ HTTP concurrency 12؛ سمافور بیرونی SMD 12.
- **دیسک:** ۳۸GB، ~۵۳–۵۸٪ مصرف؛ ۱۰.۸۵GB build cache حذف شد؛ Journald ≤200MB؛ Swap 2GB (swappiness=10). بکاپ‌ها دستی در `/opt/titan-backups`؛ **بدون زمان‌بندی/بدون restore rehearsal منظم/بدون off-host**.
- **ظرفیت نظری 1m:** ۵۱۳ قرارداد × 1440 کندل × 365 روز ≈ ۲۷۰M ردیف/سال → partitioning ماهانه (DB-3) ضروری در میان‌مدت؛ فعلاً Retention حداقلی عملیاتی است (نه آرشیو).
- **۱ vCPU / ~۱.۹GiB RAM** گلوگاه اصلی؛ هیچ بنچمارک ظرفیت روی سخت‌افزار بزرگ‌تر انجام نشده؛ اعلام «حداقل سخت‌افزار قابل‌اتکا» بدون تست مجاز نیست.

## ۶) وضعیت تلگرام و موتور ATL

**تلگرام:**
- قالب‌های فارسی ثابت (ورود/TP1–3/SL/نسبت/امتیاز/زمان صدور/انقضا)؛ فقط مقادیر موجود نمایش داده می‌شوند؛ قیمت با گام واقعی تیک قرارداد.
- پیام نتیجه با `reply_to_message_id` به پیام اصلی پاسخ داده می‌شود؛ dedup با `event_key` یکتا؛ ثبت تحویل (`message_id`, chat, dedupe, type).
- Outbox سه‌فازی با بازیابی claim کهنه >۱۲۰s؛ بک‌آف 429 محدود (۵s/۳s + قفل ارسال).
- گیت تعاملی: دکمه‌های «✅ وارد میشم / ❌ وارد نمیشم»؛ رد یا ۱۵ دقیقه بی‌پاسخی → حذف دوطرفهٔ پیام + توقف پایش؛ ورود با گیت زنده (کندل بستهٔ 1m + تیکر زنده با گارد تازگی ۹۰s، خارج از تراکنش DB)؛ RR مؤثر ≥۱ و عدم تماس SL/TP1؛ ثبت `entry_price` واقعی لحظهٔ کلیک؛ نامعتبر → پاپ‌آپ و حذف پیام؛ خطای صرافی → DEFER.
- لحن محاوره‌ای و fix حذف پیام انقضا **فقط روی شاخهٔ تحقیق** است، نه `main`.
- وضعیت فلگ‌ها (آخرین بررسی ثبت‌شده): `TRADE_SIGNALS=false`، `ATL_ALERTS=false`، `MARKET_ANOMALIES=false`، `telegram_enabled=true`، polling فعال. **باید پیش از هر اقدام دوباره فقط‌خواندنی بررسی شود.**

**ATL:**
- دامنه: همهٔ پرپچوال کریپتو فعال/در حال معامله روی Toobit (۵۱۳ قرارداد در snapshot زندهٔ ۲۰۲۶-۱۲-۰۳؛ ۲۸۶ RWA کنار گذاشته شدند) — Core 50 سقف نیست.
- روش: بک‌فیل روزانهٔ 1d با pagination معکوس؛ fingerprint (نماد/سایز/تیک/metadata) جداسازی تاریخچه؛ شروع مجدد خودکار در تغییر metadata؛ چرخش ۱۵ قرارداد/دقیقه (progress commit هر پاس).
- کف = پایین‌ترین `low` معتبر در تاریخچهٔ موجود؛ شکست قطعی فقط با close بستهٔ 1m زیر کف قبلی + حداقل ۰٫۲۵٪؛ سایه → provisional؛ NEAR در فاصلهٔ ≤۱٪.
- وضعیت: bootstrap ناقص؛ BTC از ۲۰۲۱-۱۲-۰۵ (`listed_at` موجود نیست → `PARTIAL` دائمی)؛ هیچ قراردادی نباید `READY` اعلام شود تا listing تأیید و gap صفر نشود؛ `HISTORY_UNAVAILABLE` عند خطای API/pagination stalled.
- `ATL_ALERTS` خاموش است؛ بدون روشن‌کردن صریح مالک نباید هشدار ارسال شود.

## ۷) اولویت‌بندی منطقی مراحل بعدی (پیشنهادی — منتظر تصمیم مالک)

**گام ۰ — هم‌ترازی و فریز (پیش‌نیاز هر کار دیگر):**
- تصمیم مالک دربارهٔ ادغام `research/strategy-upgrade-20261206` → `main` (توصیه: merge + tag `v0.2.0` + استقرار فقط از `main`؛ یا حداقل ثبت صریح «تولید = شاخهٔ تحقیق» در مستندات).
- بررسی فقط‌خواندنی تولید: فلگ‌ها، jobهای اخیر، خطاها، حجم DB، بکاپ‌ها (نیازمند دسترسی SSH/مجوز).
- چرخش اسرار لو رفته.

**گام ۱ — قابلیت بازیابی (قبل از هر تغییر پرریسک):**
- بکاپ خودکار زمان‌بندی‌شده + تست Restore دوره‌ای + کپی off-host؛ ثبت در `DEPLOYMENT_LOG.md`.

**گام ۲ — تصمیم محصول دربارهٔ خروجی‌ها (مالک):**
- `TRADE_SIGNALS`: روشن با پایش دقیق، یا ادامهٔ خاموش (ثبت تصمیم).
- `ATL_ALERTS`: فقط پس از گزارش موجودی کامل bootstrap و تأیید فرمول‌بندی «کف در داده‌های موجود».
- `MARKET_ANOMALIES`: اختیاری.

**گام ۳ — ظرفیت:**
- تصمیم مالک: کاهش فراوانی/حذف `core-intelligence` تا زمان فعال‌بودن trading، یا ارتقای VPS به ۲ vCPU؛ سپس سنجش دوبارهٔ p95 با گیت مشخص.

**گام ۴ — تکمیل موتورها (فازهای ۲–۵) فقط پس از گام‌های ۰–۳ و تصمیمات باز سند فنی (§۹ طراحی DB و §۱۱ بازطراحی):**
- فاز ۲: WebSocket `trade` + reconciliation + نقش‌های live/analytics/notifier (Shadow mode).
- فاز ۳: صف تحلیل idempotent + BEST (۳ برتر/جهت) + کاهش lock انتخاب.
- فاز ۴: Live Trade Monitor با Decimal روی tick.
- فاز ۵: تکمیل Outbox (UNKNOWN/RETRYABLE/PERMANENT_FAILURE، fencing) → پیش‌نیاز فاز ۴.

**گام ۵ — Research:** فقط با DSR/PBO و OOS پاک؛ promote به Paper/Shadow؛ سپس Assignment. در حال حاضر **هیچ استراتژی قابل‌معامله نیست**.

**گام ۶ — DB-3 (موازی/پس از پایداری):** پارتیشن ماهانهٔ `market_candles` + آرشیو Parquet با manifest و restore test.

**بدهی فنی:** `ruff format`؛ lint migrations؛ پاکسازی جدول‌های legacy `floor_*` فقط با مجوز مالک؛ حذف/آرشیو SQLite محلی قدیمی.

---

## راستی‌آزمایی انجام‌شده امروز (این محیط)
- `ruff check src tests` → **All checks passed** (هر دو شاخه).
- `mypy src` → **۰ خطا** (۸۲ فایل main / ۸۴ فایل research).
- `pytest -q` → **main: 220 passed, 11 skipped**؛ **research: 239 passed, 12 skipped** (skipها = تست‌های نیازمند PG/Redis یک‌بارمصرف؛ در این محیط Docker نیست).
- `alembic heads` → **`d9e1f2a3b4c5 (head)`**.
- Git: `main` تمیز و هماهنگ با `origin/main`؛ شاخهٔ تحقیق تست شد و worktree حذف شد.

## تصمیم‌های فوری که از مالک لازم است
1. مسیر هم‌ترازی Git/تولید (merge به `main` + tag، یا مستندسازی تولید = شاخهٔ تحقیق)؟
2. اجازهٔ بررسی فقط‌خواندنی Production (SSH) برای به‌روزرسانی این گزارش با وضعیت زنده؟
3. وضعیت `TRADE_SIGNALS` / `ATL_ALERTS` / `MARKET_ANOMALIES` چه باشد؟
4. منابع: ارتقای VPS یا کاهش فراوانی core-intelligence؟
5. مقصد بکاپ off-host چیست؟
