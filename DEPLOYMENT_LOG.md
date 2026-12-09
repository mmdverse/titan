# DEPLOYMENT_LOG — گزارش استقرار و عملیات روی Production

> **Historical / point-in-time:** This document includes dated observations and plans, not verified current production state or current code behavior. For current code documentation see [project handbook](docs/PROJECT_HANDBOOK_FA.md).

> هیچ رمز، توکن، کلید یا مقدار محرمانه‌ای در این فایل ثبت نمی‌شود. هر ردیف باید بازتاب عملیات واقعی باشد.

## وضعیت تاریخی Production (مبنای اندازه‌گیری: 2026-12-05 ~04:15 UTC)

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

### [2026-12-05 08:44–11:05 UTC] دروازهٔ تعاملی سیگنال + فازبندی SMD + سه موج بهینه‌سازی بر اساس Soak زنده
- **`08:46:58Z` بکاپ کامل:** `/opt/titan-backups/pre_igate_20261205T084658Z.dump` (290MB، ۴۹ جدول، `.list` و `.sha256` تأییدشده: `OK`) + `env.pre_igate_20261205T084658Z` + `docker-compose.pre_igate_20261205T084658Z.yml`. اسنپ‌شات پیش از توقف: `st_ACTIVE=5, st_NEW=4, st_TP1_HIT=2, st_TP2_HIT=1`, `pending_lifecycle_outbox=0`. *(تلاش اول `08:44:52Z` پیش از هر تغییر به‌دلیل نبود `pg_restore` روی هاست متوقف شد؛ با `docker exec -i titan-postgres-1 pg_restore --list` اصلاح شد.)*
- **`08:50:16Z` (`afade98308dc`):** دروازهٔ تعاملی (`d9e1f2a3b4c5`) + فازبندی Cron (`:02` SMD) + مشتق‌سازی محلی `3m/5m` (`http_saved=513/1026`). توقف ورکر ~۱۵s؛ هر ۱۷ Job با تریگر Cron تأیید شد؛ `TITAN_TRADING_ENABLED=false`.
- **یافته‌های Soak زنده و اصلاحات FF متوالی:**
  1. **`09:29:23Z` (`4de720597c08`, توقف ۲.۸s):** `pg_stat_statements` نشان داد کوئری ۲٬۰۰۰ ردیفی `_recent_window_tuples` با ۱۲۱.۶ میلیون ردیف (۶۷۸.۸s PG) رتبهٔ ۱ است → خلاصهٔ SQL تک‌ردیفی `_stored_window_summary_pg` (بیت‌اکزکت)؛ ایزوله‌سازی خطای commit در `sync_one` (رفع `PendingRollbackError` که کل ۵۱۳ نماد را FAIL می‌کرد)؛ حذف آپدیت‌های زیر ۱ امتیاز `Contract.data_quality_score` (۲۵٬۸۳۶ → ۱٬۳۲۹ UPDATE در ۱۳ دقیقه)؛ عدم Dirty کردن فیلدهای ثابت `Contract` در `scoring`.
  2. **`10:05:54Z` (`8228be140935`, توقف ۳.۱s):** Soak نشان داد پس از QueuePool Timeout در `09:22:09Z` روی کانتینر قبلی، ردیف `job_locks` پاک نشده و SMD تا `09:47Z` (۲۵ دقیقه) `SKIPPED` مانده بود → لنگر قفل PG با `pg_try_advisory_lock` سطح‌سشن روی یک اتصال اختصاصی `titan-job-locks` (آزادسازی فوری توسط PG هنگام Crash/SIGKILL + commit پس از هر فراخوانی برای مصونیت از `idle_in_transaction=15s`؛ پاک‌سازی دستی ردیف مُردهٔ تأییدشده `bf7d46d2` در `09:47Z`)؛ محافظت از ثبت وضعیت Job و `release` در برابر خطای Pool؛ کاهش TTL پشتیبان SMD از ۱۸۰۰s به ۱۸۰s.
  3. **`10:48:42Z` (`cbaa9c8d79ab`, توقف ۴.۰s — نسخهٔ جاری):** Soak نشان داد قفل سشن PG روی یک Manager مشترک Re-entrant است و `_bootstrap`+Cron در `10:06:02Z` دو SMD هم‌زمان اجرا کرده بودند → گارد `_held_pg`؛ کوئری `WITH recent AS` به‌دلیل Heap fetch هر ۲٬۰۰۰ ردیف میانگین ۲۰.۱۳ms طول می‌کشید → مسیر سریع `_clean_tail_window_summary_pg` با **Index Only Scan** (بازبینی کامل ساعتی/ناهماهنگی/جهش حجم)؛ حذف Hydration میلیون‌ها شیء ORM در `recent_candles`؛ سمافور بیرونی SMD از ۲۴ به ۱۲.
- **وضعیت اعلان (`11:05Z`):** `notification_settings.TRADE_SIGNALS.enabled=false` است (`updated_at=2026-12-05 08:05:53Z` — خاموش‌شده از سمت ربات تلگرام، پیش از استقرار). سیگنال‌های تعاملی ساخته می‌شوند اما در فاز ارسال `DISABLED` می‌شوند و بدون هیچ سیگنال یتیمِ گیرکرده بسته می‌شوند (`11:04Z`: 982 CLOSED, 25 INVALIDATED, فقط 3 NEW تازه <۱۵ دقیقه). بدون تأیید مالک روشن نشده است. تمام کانتینرها/شبکه‌ها/ایمیج‌های تست یک‌بارمصرف حذف شدند؛ دیسک ۱۸GB آزاد (۵۳٪).

---

### [2026-12-05 23:17:36 UTC] بازفازبندی `core-intelligence` با حفظ دورهٔ ۵ دقیقه (تصمیم مالک) — `00248a633725`
- **تصمیمات مالک:** (۱) `TRADE_SIGNALS` فعلاً خاموش بماند (بدون تغییر در `notification_settings`)؛ (۲) دورهٔ ۵ دقیقه‌ای `core-intelligence` حفظ و فقط فاز آن اصلاح شود.
- **پایداری ۱۲ ساعتهٔ نسخهٔ `cbaa9c8d79ab` (`11:06`–`23:17Z`):** `shared-market-data` = **481 SUCCESS / 0 FAILED / 0 SKIPPED**؛ `core-intelligence` = **146/0/0**؛ `short-term-signals` = **364/0/0**؛ حجم DB به 2361MB رسید؛ `signals=0`, `paper_trades=0`.
- **Cutover `23:17:32Z` → `23:17:36Z` (توقف ۴.۰s، Healthy):** `core-intelligence` از `1-59/5 :16` به **`3-59/5 :40`** منتقل شد. بکاپ env: `/opt/titan-backups/env.pre_cirephase_*`. مایگریشن ثابت: `d9e1f2a3b4c5`. گیت PG17+Redis 7 پیش از Push: **231 passed, 0 failed, 0 skipped**.
- **نتیجهٔ Soak تمیز `23:19`–`23:32Z`:** همهٔ ۱۰ اجرای SMD با `failed=0`؛ `errors_since_boot=0`؛ Warm Cache Hit **94.94%**؛ میانگین SMD **45.56s** (پیش‌تر 64.73s)؛ p95 تأخیر `1m` BTC از 150.8s به **118.0s** رسید. Rollback فوری در صورت نیاز: ایمیج `titan-worker:cbaa9c8d79ab`.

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

## ۲۰۲۶-۱۲-۰۶ — بررسی مرحلهٔ بعد
در زمان بررسی، ایمیج فعال `titan-worker:strategy-fc00c9c`، سورس ساخت `fc00c9c`، checkout سرور `192dbd9` و GitHub main `e555eec` بود. تغییر `3c1ebbc` در بک‌تست در این مرحله به Production مستقر نشده است. سرویس‌ها در snapshot healthy بودند. هیچ backup یا حذف داده/ایمیج جدید انجام نشد.

## ۲۰۲۶-۱۲-۰۶ ۱۷:۱۰ UTC — استقرار guardrails تحقیق
- source commit منتشرشده: `67d3dd16a93b7dc056b601276977d461fb0786c2`؛ ایمیج `titan-worker:67d3dd1`، بر پایهٔ `titan-worker:strategy-fc00c9c`، با label شناسهٔ source. هش تک‌تک ۸۴ فایل Python داخل worker با آرشیو همان commit تطبیق یافت و اختلاف صفر بود؛ این تطبیق دربارهٔ سورس است، نه تکرار bit-for-bit کل ایمیج.
- PostgreSQL/Redis راه‌اندازی مجدد یا migrate نشدند؛ worker قبلی قبل از اجرای worker جدید متوقف شد. tag در env امن تغییر کرد؛ هیچ بکاپ تازه‌ای برای این تغییر معمولی ساخته نشد. برای rollback ایمیج `strategy-fc00c9c` و tag قبلی را استفاده کنید.
- در بررسی اولیه worker با صفر restart و PostgreSQL/Redis healthy؛ در حدود یک دقیقه پس از شروع، shared-market-data، short-term-selection، ATL و lifecycle موفق دیده شدند. لغو چند job مربوط به محدودهٔ زمانی شامل توقف نسخهٔ قبلی بود؛ یک اجرای shared-market-data نیز skipped دیده شد. حدود ۵۱۳ state برای 1m در بازهٔ پنج دقیقهٔ بررسی تازه بودند. این داده‌ها proof برای تأخیر تلگرام، TP/SL، WS، soak یا تأیید استراتژی نیستند.

## ۲۰۲۶-۱۲-۰۶ ۱۷:۵۷ UTC — حذف پیام منقضی
- worker به `titan-worker:78a9fa8`، سورس `78a9fa810c889ba1d684afd49492cf6e8c64944d`، تغییر کرد؛ PostgreSQL و Redis ری‌استارت نشدند و migration یا بکاپ جدید لازم نبود. rollback image `titan-worker:67d3dd1` حفظ شده است. همهٔ ۸۴ فایل Python ایمیج با سورس همان commit مقایسه شدند؛ اختلاف صفر.
- پس از استقرار worker و PostgreSQL/Redis healthy و worker بدون restart بود. ساعت ۱۸:۰۱:۱۲ UTC، sweep عملیاتی برای دو اشتراک منقضی، `telegram_deleted=2` و `retry=0` ثبت کرد و نتیجهٔ هر دو `DELETED` بود. این پاسخ موفق Telegram است؛ رویه بدون ارسال پیام آزمایشی به کاربر بررسی شد.
- رفع خطای طبقه‌بندی حذف و ماندگاری retry؛ نه اثبات تشخیص علت همهٔ پیام‌های گزارش‌شده، و نه حذف خودکار پیام‌هایی که قبل از نصب نسخهٔ جدید منقضی شده‌اند و وضعیت pending ندارند.

## ۲۰۲۶-۱۲-۰۶ ۱۸:۲۴ UTC — لحن محاوره‌ای تلگرام
- ایمیج `titan-worker:5dc06d5` با سورس `5dc06d5b4b3e8d2174f0f1622a4b5e943db4d03d`، از پایهٔ `78a9fa8`، مستقر شد؛ هش هر ۸۴ فایل Python با سورس برچسب‌شده یکسان است. نمونهٔ شورت و SL در خود ایمیج بدون ارسال تلگرام بررسی شد.
- 251 تست با PG/Redis ایزوله موفق و بدون skip؛ تغییر AST منطق نداشت. PostgreSQL/Redis ری‌استارت نشدند، migration و بکاپ جدید نداشت؛ ایمیج `78a9fa8` برای rollback حفظ شد.
- در بررسی حدود یک دقیقه بعد worker و DB/Redis healthy، restart صفر؛ ATL، انتخاب، lifecycle، retry تلگرام و دریافت مشترک موفق بودند؛ یک نوبت shared-market-data نیز skipped بود. پیام آزمایشی به کاربران ارسال نشد. نتیجهٔ تست، تضمین عملکرد همهٔ پیام‌های بعدی یا تمام حالت‌های زنده نیست.

---

### [2026-12-07 03:19–03:31 UTC] استقرار `323c6a6` روی Production + ریست «حالت اجرایی» با اجازهٔ صریح مالک
- **نوع عملیات:** Deploy نسخهٔ اصلی + پاک‌سازی حالت اجرایی (Fresh State) + حذف مصنوعات نسخهٔ قدیمی. بدون Restart در Postgres/Redis؛ بدون Migration (دیتابیس از قبل روی `d9e1f2a3b4c5`). بکاپ **با اجازهٔ صریح مالک گرفته نشد** و بکاپ‌های قدیمی با اجازهٔ مالک حذف شدند.
- **مبدأ → مقصد کد:** `/opt/titan` از `192dbd9` → `323c6a6` (fast-forward از `origin/main` شامل ادغام `31d4f37` شاخهٔ تحقیق `strategy-upgrade-20261206` و `1e1e26a` اصلاح reindex retention و گزارش وضعیت).
- **ایمیج:** `titan-worker:323c6a6` و `titan-worker:latest` روی همان میزبان از Dockerfile مخزن بیلد شد (Python 3.12.16؛ legacy builder). `.env` سرور فقط در خط `TITAN_IMAGE_TAG` به `323c6a6` تغییر کرد؛ هیچ مقدار محرمانه‌ای خوانده یا ثبت نشد؛ `TITAN_TRADING_ENABLED` دست‌نخورده ماند.
- **ریست حالت اجرایی (پس از توقف worker، یک تراکنش، `RESTART IDENTITY`):** ۳۰ جدول شامل `short_term_signals` (۱۳٬۳۹۱)، `short_term_signal_subscriptions/events`، `short_term_selection_*`، `short_term_lifecycle_events`، `telegram_deliveries` (۳۵۲)، `backtest_*`، `paper_*`، `portfolio_risk_snapshots`، `strategy_assignments`، `validation_results`، `asset_scores/rankings/rotation_history`، `market_anomalies/conditions/regimes/overview_snapshots`، `job_runs` (۴۶٬۳۴۸)، `job_locks`، `system_events`، `api_health_logs` و `signals/signal_*` صفر شدند. **عمداً حفظ شد:** `market_candles` (۸٬۰۹۰٬۴۹۹)، `market_tickers`، `open_interest_history`، ATL کامل (`atl_contract_states` ۵۱۳/۵۱۳ baseline، `atl_historical_candles` ۴۳۳٬۷۷۱، `atl_alerts` ۱٬۵۲۷ برای جلوگیری از ارسال دوبارهٔ هشدارهای تکراری)، `notification_settings` (فلگ‌های مالک: `TRADE_SIGNALS=true`، `ATL_ALERTS=true`)، `runtime_state` (آفست تلگرام)، `contracts`، `candle_sync_state` و جدول‌های sync.
- **سلامت پس از استارت (~۴ دقیقه):** `titan-worker-1` سالم (healthy)؛ heartbeat تازه؛ همهٔ Jobs موفق: SMD ۳ اجرا، `short-term-signals` ۲، `short-term-selection` ۷، `atl-monitor` ۴، `paper-trading` ۴، `core-intelligence` ۱؛ **صفر** خطا/traceback در لاگ؛ کندل ۱m تازه تا `03:26`؛ دیتابیس ۲٬۸۲۸MB.
- **حذف مصنوعات نسخهٔ قدیمی (با اجازهٔ مالک):** ۱۹ ایمیج `titan-worker:*` قدیمی (شامل `5dc06d5`، `rollback-464300c` و تگ‌های بیلد) حذف شدند؛ ~۷۱۹MB dangling prune شد؛ **کل پوشهٔ `/opt/titan-backups` (شامل dumpهای قبلی و فایل‌های env/compose قدیمی) حذف شد** — هیچ نقطهٔ بازگشت به دادهٔ پیش از ریست وجود ندارد. حجم دیسک: ۵۹٪ → **۴۵٪**. کانتینرهای تست یک‌بارمصرف قبلی (`titan-test-pg-20261207`/`titan-test-redis-20261207`) قبلاً حذف شده بودند؛ تولید دست‌نخورده ماند.
- **گاردریل‌های باقی‌مانده:** `TITAN_TRADING_ENABLED` بررسی/تغییر نشد (فقط‌خواندنی). فلگ‌های اعلان دقیقاً همان چیزی ماند که مالک تنظیم کرده بود. اگر نیاز به بازگشت باشد، تنها مسیر: بازبیلد از `31d4f37`/`1e1e26a` (کد در گیت‌هاب موجود است) ولی **دادهٔ پیش از ریست غیرقابل‌بازیابی است** (به درخواست مالک بکاپ گرفته نشد).

---

### [2026-12-07 03:38–03:45 UTC] حذف متن خوشامدگویی بات (درخواست صریح مالک) — `463595a`
- **تغییر:** فقط متن خوشامدگویی حذف شد؛ هیچ‌یک از قالب‌های سیگنال/اوتکام/منو تغییر نکرد. `/start`، `/help`، `/menu` و ویرایش پیام منو اکنون با متن سادهٔ «منوی تایتان» نمایش داده می‌شوند؛ خط اول `HELP_TEXT` حذف شد.
- **چرا:** لحن محاوره‌ای در `5dc06d5` (۶ دسامبر) توسط نشست توسعهٔ قبلی وارد شده بود و بدون تأیید مالک روی production رفته بود؛ مالک فقط حذف همین خوشامدگویی را خواست.
- **Gate محلی:** ruff تمیز، mypy ۸۴ فایل بدون خطا، **239 passed / 12 skipped**.
- **استقرار:** `/opt/titan` → `463595a`؛ بیلد `titan-worker:463595a` (+`latest`)؛ `.env` فقط خط `TITAN_IMAGE_TAG`؛ worker ری‌استارت شد؛ **healthy**؛ سلام‌رفیق در ایمیج در حال اجرا یافت نشد؛ Jobs پس از استارت SUCCESS؛ ایمیج قبلی `323c6a6` حذف شد (کد در گیت‌هاب محفوظ است).
- **هشدار مشاهده‌شده:** یک `Toobit HTTP 400 Too many requests` روی `/quote/v1/markPrice` (`market_endpoint_unavailable`، ۰۳:۳۹) ثبت شد؛ خطای شبکه‌ای بالادستی، بدون اثر روی Jobs. پایش شود.

---

### [2026-12-07 16:49–16:56 UTC (~20:19–20:26 To)] استقرار سایه‌ای موتور Sniper — `82fb3e6` (تصمیم صریح مالک)
- **نوع عملیات:** استقرار Production (سرویس worker فقط؛ Postgres/Redis بدون تغییر، ۲ روز uptime حفظ شد؛ profile `web` همچنان غیرفعال؛ `TITAN_TRADING_ENABLED=false`؛ `notification_settings.TRADE_SIGNALS.enabled=false` بدون تغییر تأیید شد).
- **هشدار صریح (الزامی به ثبت):** دروازه‌های اعتبارسنجی Backtest **عبور نکرده‌اند**؛ نتیجهٔ بایاس رژیمی است (`docs/reports/2026-12-07-sniper-backtest_FA.md`؛ بدون خانوادهٔ مورد تأیید). استقرار صرفاً با **دستور صریح مالک** انجام شد. موتور جدید **سایه‌ای و خاموش** است: کاندید می‌سازد، لاگ می‌کند (`sniper_candidate_suppressed` / `sniper_scan_suppressed`) و هرگز به تلگرام ارسال نمی‌کند؛ هیچ نمونه‌گیری/صف‌بندی برای ارسال ندارد و محدودیت قدیمی «۳ سیگنال در ۵ دقیقه» کاملاً حذف شده است. همهٔ خانواده‌ها در `sniper/validation.py` اکنون `REJECTED` ثبت شده‌اند؛ تا زمان تغییر این رجیستری توسط مالک، هیچ سیگنالی نهایی/ارسال/ذخیره نمی‌شود.
- **کد مستقر:** `82fb3e6` روی شاخهٔ `research/sniper-v2-20261207` و `main`. **توجه مهم:** `origin/main` در GitHub هنوز شامل `82fb3e6` **نیست** — محیط اجرای ایجنت هیچ credential برای push ندارد (`git ls-remote` فقط خواندن anonymous موفق بود). انتقال به Production با **git bundle از طریق SSH** (`/tmp/titan-sniper-deploy.bundle`, sha1, نیازمند `02dfdba` = HEAD قبلی؛ `git bundle verify` روی سرور OK) و `git merge --ff-only` در `/opt/titan` انجام شد؛ `/opt/titan` روی `main @ 82fb3e6` است و شاخهٔ محلی `research/sniper-v2-20261207` روی سرور نیز به 82fb3e6 به‌روزرسانی شد. **پوش GitHub تا زمان در اختیار قرار گرفتن credential انجام نشده است.**
- **تصاویر:** قبل `titan-worker:463595a` (اجرا) → بعد `titan-worker:82fb3e6` (build روی سرور با cache، بدون تغییر dependency، توقف worker ≈ چند ثانیه؛ پروفایل web/ATL/Postgres/Redis دست‌نخورده).
- **حذف کد قدیمی (طبق دستور مالک):** `short_term/engine.py`, `short_term/selection.py`, `short_term/delivery_guard.py` (موتور قدیمی + صف انتخاب ۵ دقیقه‌ای + گارد ارسال)، `dispatch_short_term_signals`, کرون selection در runner، گاردهای صف در delivery تلگرام و متغیرهای مردهٔ `skip_delivery_guard`/`guard_already_verified`/`skip_guard_in_deliver`، بلاک‌های `ShortTermSelectionCandidate` در interactive؛ ۵ فایل تست selection/delivery-guard/cpu-memoization حذف؛ جدول‌های `short_term_selection_*` در DB حفظ اما در `models.py` به **Deprecated** علامت خوردند (مهاجرت‌ها و دادهٔ قدیمی دست‌نخورده).
- **تغییرات رفتاری:** `scan_short_term_market` دیگر هیچ ارسالی ندارد (رفتار «بلافاصله پس از ساخت ارسال کن» حذف شد)؛ سیگنال‌های سایه NEW/undelivered مثل سیگنال‌های تحویلی از `data_timestamp` پیگیری چرخهٔ عمر می‌شوند (برای سنجش بعدی لازم است)؛ سیگنال‌های سایه هرگز `interactive_gate_v1` نمی‌گیرند؛ ردییر چرخهٔ عمر `selection_queue_v1` حذف شد؛ دایداپ تازه `sniper:` است.
- **تست‌ها:** لوکال `211 passed, 9 skipped` (postgres-gated)، Ruff روی فایل‌های تغییرکرده: All checks passed؛ `import titan.main`/`runner`/`jobs` OK.
- **وضعیت پیش از Restart (read-only):** by_status: CLOSED 5844, NEW 19, INVALIDATED 73, EXPIRED 2, STOPPED 1؛ pending short-term outbox = 0؛ آخرین کندل 1m: 2026-12-07 16:50:00Z.
- **بلافاصله پس از Restart (16:52:18Z):** image=82fb3e6، `worker_started` با ۱۶ Job و **بدون کرون selection**؛ همهٔ Jobهای اجراشده `executed successfully`؛ جریان لاگ‌های `sniper_candidate_suppressed`/`sniper_scan_suppressed` تأیید شد؛ **۰ ردیف** با `dedupe_key LIKE 'sniper:%'`؛ **۰ ردیف** ساخته/به‌روز شده پس از 16:52Z؛ **۰ delivery تلگرام** پس از 16:52Z؛ آخرین کندل 1m تا 16:53Z پیش رفت؛ `TRADE_SIGNALS=false`.
- **نکتهٔ انتقالی:** سیگنال‌های `NEW` قدیمی (19→27 در فاصلهٔ pre-restart تا cutover؛ همگی `interactive_gate_v1=true` و متعلق به موتور قدیمی، بدون ارسال) توسط sweepهای موجود پس از پایان مهلت ۱۵ دقیقه‌ای بسته می‌شوند؛ رفتاری مطابق نسخهٔ قبل.
- **Rollback فوری:** `TITAN_IMAGE_TAG=463595a docker compose up -d worker` در `/opt/titan` (یا `git merge --ff-only 02dfdba` تنها برای کد)؛ هیچ Migration جدیدی اعمال نشد؛ داده‌ای حذف نشد؛ پس rollback کد/ایمیج است، نه داده.
- **کارهای پسااستقرار:** (۱) پوش `main`/`research/...` به GitHub نیازمند credential معتبر؛ (۲) اعتبارسنجی واقعی ادامه دارد — هیچ نتیجه‌ای تا پاس‌شدن gateها برای ارسال live معتبر نیست؛ (۳) مانیتورینگ ۳۰ دقیقه‌ای اولیه OK بود؛ خطایی مشاهده نشد.

#### [2026-12-07 16:55 UTC] پیوست deploy — پین `TITAN_IMAGE_TAG` و `:latest`
- `titan-worker:latest` به `811b1b64fd67` (همان 82fb3e6) retag شد تا ری‌استارت‌های بعدی بدون env صریح هم نسخهٔ جدید را اجرا کنند.
- `/opt/titan/.env` مقدار `TITAN_IMAGE_TAG=463595a` داشت که با ری‌استارت آیندهٔ `docker compose up` **تصویر قدیمی را برمی‌گرداند**؛ با بکاپ اولیه روی سرور (`/opt/titan-backups/env.pre_sniper_<ts>`, mode 600؛ دایرکتوری `/opt/titan-backups` به دلیل پاکسازی قبلی روی دیسک وجود نداشت و با mode 700 دوباره ساخته شد) به `TITAN_IMAGE_TAG=82fb3e6` اصلاح شد. `docker compose config` هر دو سرویس worker و migrate را `titan-worker:82fb3e6` رندر می‌کند. هیچ کانتینری در این مرحله recreate نشد.

---

### [2026-12-07 17:05–17:30 UTC (~20:35–21:00 To)] پایان حالت سایه — ارسال زندهٔ فقط-VALIDATED: `5e26936` (دستور صریح مالک)
- **دستور مالک:** «سایه بودن رو غیرفعال کن، سیگنال‌ها به تلگرام ارسال شود… نمی‌خوام اعتبارسنجی رو ضعیف کنی که فقط بفرسته. می‌خوام درست تشخیص بده.»
- **اعتبارسنجی تضعیف نشد — شواهد جدید اضافه شد:** شکست تقویمی رژیم‌ها (بخش دوم گزارش) و گیت Always-In هفتگی (قاعدهٔ production) تازه محاسبه شد؛ فقط `(BREAKOUT_RETEST, LONG, 1d)` گیت‌ها را رد کرد:
  - تقویمی (بدون گیت): Era A (2022-10→2023-12) n=674 PF 1.72 expR +0.59؛ Era B (2024-01→2025-06) n=1109 PF 1.52 expR +0.43؛ Era C (2025-07→اکنون؛ فلاش Oct-2025 و روند نزولی ۲۰۲۶) n=1418 PF 1.40 expR +0.34.
  - قاعدهٔ production (دیتکشن 1d + گیت هفتگی causal؛ هفتهٔ ناقص حذف؛ نگه‌داشت ۵۱٪): fold1 n=622 PF 1.83 expR +0.65؛ **fold2 n=607 PF 1.33 expR +0.28 (مارجینال)**؛ fold3 n=400 PF 1.46 expR +0.39؛ Eraهای A/B/C: PF 1.33/1.57/1.65 — همه‌مثبت.
  - funding (stress ۰٫۰۱٪/8h): PF ≥ 1.26 / expR ≥ +0.23 در همهٔ fold/era. برتر از baseline در هر fold (+۰٫۱۵…+۰٫۳۳ PF). per-contract: ۲۷/۴۵ سودده.
  - **هشدارها:** fold2 فقط کمی بالای آستانه؛ پراکندگی per-contract بالا؛ نمونهٔ ۲۰۲۲-۱۰ تاکنون = یک چرخهٔ کامل نیست؛ بقای Top-50 (survivorship)؛ میانگین نگه‌داری ۱۱–۱۵ روز (پوزیشن 1d، نه اسکالپ).
- **هر برش دیگر REJECTED می‌ماند** (۵m/15m/1h/4h LONG/SHORT، FAILED_BREAKOUT، H2/L2) — خاموش‌اند. رجیستری `validation.py` اکنون **timeframe-aware** است.
- **کد:** dispatch در `scan_short_term_market` بازگردانده شد (فقط idهای ساخته‌شده توسط برش‌های VALIDATED؛ commit پیش از ارسال؛ بدون بودجهٔ ارسال؛ بدون پنجره؛ خطای تلگرام کل اسکن را متوقف نمی‌کند؛ `notifications` خلاصه در نتیجهٔ job). `SHORT_TERM_TIMEFRAMES` شامل `1d` شد؛ HTF برای 1d = **فریم هفتگیِ causal** از روزانهٔ بسته (هفتهٔ جاریِ ناقص حذف؛ `_resample_weekly`)؛ انقضای سیگنال 1d = ۱۵ روز.
- **تنظیمات Production (short_term_settings):** `timeframes` از `['1m','3m','5m','15m','30m','1h','4h']` به `...,'1d']` (همچنین `1d` اضافه) با ثبت مقدار قبلی برای rollback؛ `enabled=true` بدون تغییر؛ `min_score=68`, `min_risk_reward=1.5` بدون تغییر. (متن نسخهٔ قبلی در این لاگ.)
- **استقرار:** bundle SSH → `/opt/titan` main `bee98ad → 5e26936` (ff)؛ ایمیج `titan-worker:5e26936`؛ `.env` پین به همان tag؛ `TITAN_TRADING_ENABLED=false`؛ `TRADE_SIGNALS=true` (دستور مالک، از قبل)؛ ATL/Web/Postgres/Redis دست‌نخورده (۲ روز uptime حفظ شد). تست محلی: **215 passed, 9 skipped**؛ Ruff OK.
- **شواهد پس از Restart:** `worker_started` سالم؛ همهٔ Jobها `executed successfully`؛ صفر خطا؛ اسکن 1d فعال (dry-run فقط-خواندنی روی BTC/ETH/SOL: فریم‌های ۴۰۰ باری ساخته شد، هیچ کاندیدایی امروز (سکوت طبیعی)؛ TON با ۱۵۸ بار 1d → `HTF_FRAME_UNAVAILABLE` طبق طراحی)؛ `short_term_signals` پس از deploy = ۰ ردیف جدید؛ تلگرام: **۰ ارسال** (هیچ راه‌اندازی BREAKOUT_RETEST LONG 1d هنوز بسته نشده).
- **انتظار واقعی:** چند سیگنال در ماه — نه روزانه؛ روزهای ساکتِ طولانی رفتار صحیح است.
- **Rollback:** `TITAN_IMAGE_TAG` در `.env` به `82fb3e6` (سایهٔ خاموش قبلی) یا `463595a` (pre-deploy) بازنشانی + `docker compose up -d worker`؛ برش 1d را می‌توان فقط با بازگرداندن `timeframes` (حذف `'1d'`) یا flip رجیستری به REJECTED هم غیرفعال کرد — هر سه مسیر در این لاگ مستند شده‌اند؛ داده‌ای حذف نشد.
- **GitHub:** همچنان **پوش نشده** (credential در محیط در دسترس نیست)؛ `origin/main` = `02dfdba`. انتقال فقط از طریق bundle SSH انجام می‌شود.

## 2026-12-07 — گسترش universe اسکن به همهٔ قراردادهای فیوچرز کریپتو (به دستور مالک) + گزارش‌های اعتبارسنجی تازه

- تغییر: فقط `TITAN_SHORT_TERM_MAX_CONTRACTS=514` به `.env` پروده اضافه شد (بکاپ: `.env.bak-2026120717*`). **بدون تغییر کد، بدون rebuild**؛ ری‌استارت worker (Up, healthy, restartcount=0, OOM=false, 0 خطا).
- راستی‌آزمایی زنده: probe داخل کانتینر ⇒ `universe size = 513` (همهٔ پرپچوال‌های کریپتوی فعال؛ BTC … ANIME بر اساس حجم).
- rollback: حذف خط `TITAN_SHORT_TERM_MAX_CONTRACTS=514` (بازگشت به پیش‌فرض ۱۰۰) یا مقدار `100` + `docker compose up -d worker`.
- چرا: مالک صریح گفت «همه قرار داد های فیوچرز کریپتو». گیت‌ها، خانوادهٔ VALIDATED و مسیر ارسال تغییری نکردند — فقط دامنهٔ اسکن.
- اعداد مهم (جزئیات در گزارش sniper-backtest_FA، تازه‌سازی ۳ تا ۵):
  - اعتبارسنجی causal (بازسازی قاعدهٔ top-K با حجم روزانه): K=100 edge کامل نمونهٔ سنجیده‌شده را حفظ می‌کند (era C 1.60، PF کل 1.54). K=200 ⇒ C 1.40. «همه ۵۲۸» ⇒ PF کل 1.34 / era C 1.29 / مدیانهٔ per-contract −2.02 (رقیق ولی هنوز مثبت؛ eraهای A/B دست‌نخورده).
  - دنبالهٔ ۵۱–۱۰۰ (استاتیک، با انتخاب امروز): غیرقابل اعتبارسنجی (fold3=1.17، n نازک، selection bias) — تصمیم استفاده فقط با مالک بود؛ causal نشان داد K=100 مشکلی ندارد.
  - گسترش استاتیک کل ۵۲۸ لزوماً توصیه نمی‌شد ولی aggregatاً مثبت می‌ماند؛ خطر اصلی روی نوزادان کم‌حجم است.
  - گیت هفتگی همچنان binding است: در رژیم bear سکوت صحیح است؛ universe بزرگ‌تر فقط در رژیم UP سیگنال بیشتر می‌دهد (میانگین تاریخی ~۱۸/هفته برای all در مقابل ~۷٫۶ برای top-50).
- گزارش‌ها (commit‌های `43ff022`, `882e0a8`, `e618668`, `3a3972f`, `96611bf`): تصحیح ادعای funding در §C (مجموعهٔ گیت‌شده ~1.24–1.29 PF، fold2 حاشیه‌ای، نه ≥1.26)؛ فرکانس خانوادهٔ VALIDATED ~۷٫۶/هفته؛ همهٔ کاندیدهای فرکانس v3 رد شدند (MOMENTUM_V2، COMPRESSION_V2، 4h BREAKOUT_RETEST flip)؛ PULLBACK_V2 مثبت ولی n=9–13/fold ⇒ فقط پژوهش.
- prod main اکنون `882e0a8` (فقط docs/scripts؛ image همچنان `titan-worker:5e26936`).

## 2026-12-07 — موتور شکار روز (DAYHUNT_IGNITION v1) راه‌اندازی شد؛ ارسال خاموش (اعتبارسنجی رد شد)

- دستور مالک: «پروژهٔ شکار ۱۰–۲۰ درصدی‌ها را شروع کن؛ روی همین ربات باشد؛ در ⚙️ تنظیمات دکمهٔ «🏹 موتور شکار روز» که آن موتور را روشن می‌کند.»
- تغییر کد (`dbe67df`، main): ماژول `titan/modules/dayhunt/` (detector + service)؛ جدول تک‌ردیفی `day_hunt_settings` (migration `b3c4d5e6f7a8`، **enabled=false**)؛ job ساعتی `day-hunt-signals` (:19:41)؛ دکمهٔ admin-only در تنظیمات تلگرام (`cb:toggle:dayhunt`)؛ انتهای API: `/day-hunt/settings` GET/PUT؛ گیت اعتبارسنجی بدون تغییر: ارسال فقط برای برش‌های VALIDATED — هیچ برش DAYHUNT_IGNITION اعتبار ندارد ⇒ **روشن‌کردن دکمه یعنی اسکن فعال و صفر پیام تلگرام** تا اعتبارسنجی روبه‌جلو + تأیید مالک.
- بکاپ قبل از migration: `/opt/titan/backups/pre-dayhunt-202612071758.dump` (pg_dump -Fc، 468MB، sha256 `ae6e7f78...`)؛ `alembic upgrade head`: `d9e1f2a3b4c5 → b3c4d5e6f7a8`؛ image `titan-worker:dbe67df`؛ worker healthy (restartcount=0، OOM=false)؛ جاب در `worker_started` دیده شد.
- راستی‌آزمایی زنده: DISABLED path ⇒ `{status: DISABLED}`؛ enabled موقت (~۲ دقیقه، برگشت به false): اسکن کامل ۵۱۳ قرارداد در ~۸ ثانیه، ۰ خطا، ۰ سیگنال، ۰ ارسال؛ state نهایی `enabled=false` (تأیید شد).
- اعتبارسنجی v1 (`scripts/dayhunt_research_v1.py`، دادهٔ ۵۲۸ قرارداد 1d، گیت هفتگی causal، برش‌های time-based A/B/C): LONG gated A 2.95(n=5)/B 3.16(n=12)/**C 0.65(n=80)**؛ LONG ungated C **1.03**(n=485)؛ SHORT gated C 0.59؛ SHORT ungated C 0.67؛ per-contract مدیانه −1.0. **رد کامل.** تشخیص: v1 خرید-پس-از-اشتعال است (خریدِ حرکت پس از وقوع) — برای حرکات ۱۰–۲۰٪ روزانه دیر است؛ دادهٔ intraday ناکافی است (1h از 2026-09-30).
- فقط با پک «داکاندید جدید + باتری کامل + تأیید کتبی مالک» هر برش DAYAUNT به VALIDATED می‌رسد؛ گیت‌ها را برای این منظور ضعیف نکنید.
- rollback: image قبلی `5e26936` (یا حذف دکمه با revert `dbe67df`)؛ حذف جدول با `alembic downgrade -1` (بعد از بکاپ)؛ حذف `TITAN_SHORT_TERM_MAX_CONTRACTS` نامربوط.
- گزارش‌ها: `docs/engines.md` (بخش Day Hunt)، `docs/reports/2026-12-07-sniper-backtest_FA.md` (تازه‌سازی ششم)، research v1 ثبت شد.

## 2026-12-07 — ATL deep-debug + READY ترکیبی + replay suppression (به دستور مالک)

- **دو استک دیپلوی (کد فقط، بدون migration):** `afad4c1` (اصلاحات موتور ATL + `listed_at` از `launchTime` + replay suppression + READY ترکیبی + provisional expiry + ۱m-gap isolation + re-eval PARTIAL→READY خودکار) و `775a10c` (برداشتن override هاردکدی `batch_size=15` در `workers/runner.py` — مقدار مؤثر ۱۵ → ۶۰؛ throughput واقعی ≈ ۲× ≈ ۳۰ قرارداد/دقیقه با back-pressure سالم).
- **ایمیج‌ها:** `titan-worker:afad4c1` و `titan-worker:775a10c` build شدند؛ `.env` → `TITAN_IMAGE_TAG=775a10c`؛ worker healthy (restartcount=0) بعد از هر دو recreate؛ جاب `atl-monitor` در `worker_started` دیده شد.
- **بکاپ‌ها:** `/opt/backups/pre-atlfix-20261207T221529Z.dump` (۴۷۴MB، sha256 `7d6a1161…`، `pg_restore --list`=۴۶۷ entries)؛ `/opt/titan-backups/env.pre-atlfix-20261207T222029Z` و `env.pre-atlfix2-20261207T223723Z` (mode 600/700).
- **`ATL_ALERTS`:** قبل از دیپلوی خاموش (تأیید `enabled=false` با query)؛ بعد از تأیید سالم‌بودن `enabled=true` (تأیید با RETURNING). هیچ هشدار replay ارسال نشد؛ deliveries از recreate: ۰.
- **تأیید موتور ATL:** READY=۲۷۹ (بود ۰) — ۲۴۴ EXCHANGE_HISTORY_EXHAUSTED + ۳۵ COMPLETE_FROM_LISTING؛ replay suppression اثبات شد (۰ ارسال)؛ fingerprint adopt-forward بدون ریست تاریخچه (fp_migrated ۱۰۵+)؛ ingest سالم بود (۱m تازه تا ۲۲:۳۳).
- **تست محلی:** ۱۵/۱۵ تست ATL؛ ۲۳۰ passed/۹ skipped کل suite (baseline ۲۲۲/۹)؛ ruff صرفاً روی فایل‌های تغییرکرده سبز.
- **بدون anti-spam طبق تصمیم مالک:** زنجیرهٔ تأیید ۰.۲۵٪ باقی است (تا ~۱۴ پیام/قرارداد/ساعت در ریزش‌ها ممکن است).
- **بازگشت سریع:** `TITAN_IMAGE_TAG=dbe67df` + `docker compose up -d worker` (rollback کد/ایمیج است؛ migration اجرا نشده)؛ بازگردانی env از بکاپ‌های بالا.

## 2026-12-08 — خلاصهٔ روزانهٔ ناهنجاری‌های بازار + پاکسازی ردیف‌های ارسال‌نشده (به تصمیم مالک)

- **دستور مالک (۲۰۲۶-۱۲-۰۷):** جایگزینی هشدارهای لحظه‌ای `MARKET_ANOMALIES` با **یک digest روزانه** (گزینه C) و **حذف ردیف‌های هرگز-اعلان‌نشده** از `market_anomalies`.
- **وضعیت قبل:** ۱۸ ارسال لحظه‌ای `MARKET_ANOMALY` طی ~۲۴ ساعت («رویداد بازار … شدت: بحرانی» — بدون هیچ گیت اعتبارسنجی؛ «بحرانی» فقط یعنی score≥85)؛ ~۱٬۱۵۰ ردیف/ساعت نوشته می‌شد؛ مالک toggle را در 2026-12-07 23:06:57Z خاموش کرد.
- **تغییر کد (`29f440b`، main):** job روزانهٔ `market-anomalies-digest` (**05:30 UTC**، قلاب cron `hour=5,minute=0,second=30`)؛ تشخیص همچنان هر دقیقه اجرا می‌شود ولی **telemetry-only** (`notifications: {mode: "digest_only"}`)؛ digest فارسی، فقط وقتی چیزی قابل‌توجه است: پنجرهٔ ۲۴h؛ شمارش breadth برای ۸ نوع؛ تا ۶ مورد ⭐ (score≥۸۰، بهترین per contract+type)؛ یادداشت عملیاتی STALE در صورت ≥۲۵؛ سلب مسئولیت «صرفاً اطلاعاتی است؛ توصیهٔ معاملاتی نیست»؛ سکوت در روزهای ساکت. تحویل با `_deliver` و `dedupe_key=market-anomaly-digest:{date}`.
- **گیت تحویل = همان toggle `MARKET_ANOMALIES`** — فعلاً **OFF** (تصمیم مالک): تا وقتی از داخل ربات روشنش نکند، **هیچ digest ارسال نمی‌شود**. این تعمدی است؛ realtime فعلاً خاموش می‌ماند. دکمهٔ ربات به «📋 خلاصهٔ روزانهٔ ناهنجاری‌ها» تغییر کرد.
- **پاکسازی DB:** pg_dump تازه `/opt/backups/pre-digest-purge-20261208T000425Z.dump` (~۴۷۶MB؛ `pg_restore --list` معتبر و شامل `market_anomalies`)؛ هیچ FK به `market_anomalies` ارجاع نمی‌دهد؛ `DELETE … WHERE notified_at IS NULL` ⇒ **۲۴٬۶۷۴ ردیف حذف شد**؛ باقیمانده: **۱۸ ردیف notified** + deliveries مربوطه حفظ شدند.
- **استقرار:** bundle SSH → `/opt/titan` main `dabc673 → 29f440b` (ff)؛ ایمیج `titan-worker:29f440b` (build موفق)؛ `.env` پین به همان tag (بکاپ `.env.bak-digest-*` در `/opt/titan`)؛ worker **healthy** (restartcount=0)؛ `market-anomalies-digest` در `worker_started` ثبت شد (junto با بقیهٔ jobها)؛ ATL / short-term / day-hunt بدون تغییر.
- **تست محلی:** 248 passed / 9 skipped (شامل ۵ تست تازهٔ `test_anomaly_digest.py`)؛ ruff سبز روی همهٔ فایل‌های تغییرکرده.
- **Rollback:** `TITAN_IMAGE_TAG=775a10c` + `docker compose up -d worker` (کد/ایمیج)؛ حذف داده با بکاپ کامل بالا قابل restore است (`pg_restore`)؛ migration اجرا نشده.
- **GitHub:** همچنان **پوش نشده** (credential در محیط نیست)؛ `origin/main` = `02dfdba`. انتقال فقط bundle SSH.

## 2026-12-08 — Pre-Move Hunter: C-1 «Crash-Liquid SHORT» Shadow-log (فقط ثبت؛ بدون هیچ ارسال) — دستور صریح مالک

- **دستور مالک (۲۰۲۶-۱۲-۰۸، ask_user):** گزینهٔ `shadow_c1` — سیگنال‌های C-1 (فقط tier $10–50M، SHORT) به‌صورت shadow-log مستقل پیاده شوند؛ **هیچ پیامی به کانال عمومی نمی‌رود**؛ ۸–۱۲ هفته دادهٔ forward جمع شود؛ تصمیم نهایی پروموشن فقط با شواهد واقعی + تأیید کتبی. C-2 همچنان رد است.
- **تغییر کد:** `b4f564b` (main). ماژول `titan/modules/premove/c1_shadow.py`: ویژگی‌های causal (ATR10/ATR60 `atr_ratio`، `vol_ratio` vs SMA20 (شامل کندل فعلی، مطابق تعریف باتری)، `qv_sma20`)؛ breadth_up روی همهٔ قراردادهای فعال PERPETUAL کریپتو؛ thresholdهای فریزشده از کوانتیل‌های full-sample که در این session دوباره از `1d-export-20261208.csv` محاسبه شدند: `atr_ratio < 0.6852791878172587` (Q25)، `breadth_up < 0.189453125` (Q20)، `vol_ratio > 1.5`، `qv_sma20 ∈ [$10M, $50M)`. ورود فرضی در open کندل بعدی، خروج در close همان (افق 1 روزه)؛ ret_1d..5d + mfe/mae مخصوص SHORT در `backfill_c1_outcomes`.
- **جدول:** `premove_shadow_signals` — migration `a5b6c7d8e9f0` (head؛ `alembic_version` روی prod = `a5b6c7d8e9f0`).
- **جاب worker:** `premove-c1-shadow` (daily **00:40:20 UTC**، بعد از بسته‌شدن 1d). گیت: `TITAN_PREMOVE_SHADOW_ENABLED` (پیش‌فرض false). **هیچ تماس با sniper pipeline / outbox / Telegram ندارد.**
- **بکاپ:** `/opt/backups/pre-premove-shadow-20261208T022136Z.dump` (pg_dump -Fc -Z6, ۵۲۴MB، `pg_restore --list`=۴۶۵ entries، sha256 `50c5d377…`). `.env` بکاپ: `/opt/backups/env.pre-preshadow-*` (mode 600).
- **استقرار:** bundle SSH → `/opt/titan` main `cafc8a1 → b4f564b` (ff)؛ image `titan-worker:b4f564b`؛ `.env` → `TITAN_IMAGE_TAG=b4f564b` و **`TITAN_PREMOVE_SHADOW_ENABLED=true`** (صریحاً طبق دستور مالک برای شروع جمع‌آوری ۸–۱۲ هفته شواهد forward؛ برای توقف: مقدار را `false` کنید و worker را recreate کنید)؛ alembic upgrade قبل از restart اجرا شد؛ worker healthy (restartcount=0)؛ `premove-c1-shadow` در `worker_started` دیده شد (جاب ۲۰ عددی).
- **راستی‌آزمایی زنده (کانتینر یک‌باره، application_name=titan-shadow-verify):** `{"signals": {"status": "OK", "signal_time": "2026-12-07T00:00:00+00:00", "universe": 513, "breadth_up": 0.6218, "candidates": 0, "inserted": 0}, "outcomes": {"filled": 0, "pending": 0}}` — مسیر کامل خوانش→ویژگی→انتخاب→flush سالم؛ ۰ ردیف (breadth امروز 0.62 ≫ آستانهٔ 0.189 ⇒ سکوت صحیح)؛ ۰ خطا در ۱۵ دقیقهٔ بعدی؛ ATL/short-term/day-hunt بدون تغییر.
- **تست محلی:** 256 passed / 9 skipped (پایه 248 + ۸ تست تازه)؛ ruff سبز روی فایل‌های تغییرکرده؛ `alembic heads` = `a5b6c7d8e9f0` (single head).
- **Rollback:** `TITAN_PREMOVE_SHADOW_ENABLED=false` + `docker compose up -d worker` (دادهٔ ثبت‌شده دست‌نخورده می‌ماند)؛ image قبلی `titan-worker:29f440b`؛ schema rollback فقط با `alembic downgrade a5b6c7d8e9f0` بعد از بکاپ (وارونگی: DROP TABLE). هیچ داده‌ای حذف نشد.
- **GitHub:** همچنان **پوش نشده** (credential در محیط نیست)؛ انتقال فقط bundle SSH.
- **قرارداد سنجش forward (binding):** تصمیم پروموشن C-1 فقط بعد از ۸–۱۲ هفته (یا n ≥ ~۶۰ کاندید) با ret_1d..5d/mfe/mae تجمیعی؛ اگر PF forward < 1.1 یا پیوستگی تاریخی نداشت ⇒ رد قطعی. هیچ پروکشنی بدون تأیید کتبی مالک.

### [2026-12-09 20:25 UTC] استقرار ابزار پژوهشی و اصلاح outcome سایه — `7dc0b72`
- با درخواست صریح مالک، `main` گیت‌هاب از `02dfdba` با fast-forward به `7dc0b72` رسید؛ شامل تاریخچهٔ موجود production (`bbee716`) و دو commit پژوهشی. Checkout سرور نیز fast-forward شد.
- ایمیج `titan-worker:7dc0b72` از پایهٔ دقیق ایمیج عملیاتی `titan-worker:b4f564b` با overlay سه فایل Python ساخته شد تا وابستگی‌ها تغییر نکنند. پیش از build، هش همهٔ ۹۳ فایل Python ایمیج عملیاتی با checkout `bbee716` یکسان بود؛ پس از build هش همهٔ ۹۵ فایل پکیج جدید با checkout `7dc0b72` یکسان بود. label نسخهٔ source افزوده شد. ایمیج `b4f564b` برای بازگشت حفظ شد؛ `latest` تغییر نکرد.
- فقط `TITAN_IMAGE_TAG` تنظیم شد و فقط worker به‌صورت `--no-deps --no-build` جایگزین شد؛ PostgreSQL و Redis ری‌استارت، migration یا حذف داده انجام نشد. ATL و تنظیمات اعلان تغییر نکردند. صرفاً برای این تغییر برگشت‌پذیر، بکاپ جدید گرفته نشد.
- گیت قبل از استقرار روی PostgreSQL 17 و Redis 7 یک‌بارمصرف: ۲۸۳ passed / صفر skipped، با ۱۴ هشدار deprecation؛ ۲ تست سابقاً دچار NameError پس از اصلاح import در شاخه مجدداً موفق شدند. Ruff تغییرات و mypy ماژول premove موفق.
- مشاهدهٔ کوتاه ۲۰:۲۵:۴۱–۲۰:۲۵:۵۳ UTC: worker healthy با restart=0؛ PostgreSQL/Redis healthy؛ jobهای ATL، universe، market-snapshot، paper و lifecycle/outcomes موفق مشاهده شدند؛ SMD و asset-scoring در زمان snapshot در حال اجرا بودند. چند job در توقف worker قبلی CANCELLED شدند؛ پس از راه‌اندازی ATL موفق شد. در خروجی لاگ تا آن لحظه traceback و نشانگر ERROR دیده نشد. این بررسی کوتاه، soak یا اثبات تحویل پیام نیست.
- جدول Shadow در snapshot صفر ردیف داشت؛ job روزانه در این بازه اجرا نشده است. تغییر outcome امکان پر کردن تدریجی ۲/۳/۵ روز را فراهم می‌کند ولی فرض ورود به open روز جدید همچنان **پیش از زمان واقعی اجرای job** است؛ بازده‌های legacy شواهد قابل‌معامله یا عملکرد forward نیستند. ماژول as-of و event فقط تحقیقاتی‌اند و برای صدور هشدار وصل نشده‌اند.

### [2026-12-09 20:40 UTC] پاک‌سازی ایمیج‌های قدیمی و build cache — درخواست مالک
- ایمیج/تگ‌های قدیمی `b4f564b`, `29f440b`, `775a10c`, `afad4c1`, `dbe67df`, `5e26936`, `82fb3e6`, `463595a` حذف شدند و build cache بلااستفاده با `docker builder prune -f` پاک شد. **تگ rollback `b4f564b` دیگر وجود ندارد**؛ لایه‌های لازم ایمیج فعلی حفظ‌اند و بازگشت به نسخهٔ قبلی مستلزم ساخت مجدد از commit و راستی‌آزمایی وابستگی‌ها است. تگ قدیمی `latest` دست‌نخورده ماند و نباید با نسخهٔ جاری اشتباه گرفته شود.
- دیسک `/` طبق `df -h`: حدود ۲۴G/۳۸G (۶۲٪) → ۲۲G/۳۸G (۵۸٪)؛ build cache حدود ۱٫۰۹GB را گزارش کرد. worker `7dc0b72` و PostgreSQL/Redis بعد از عملیات healthy بودند؛ کانتینرها ری‌استارت نشدند.
- دیتابیس، volumeها، فایل‌های تاریخی و بکاپ‌های DB حذف نشدند. یک volume ناشناس PostgreSQL بلااستفاده حدود ۵GiB و چند dump تاریخی در `/opt/backups` شناسایی شدند؛ ارزش بازیابی و مالکیت آنها تأیید نشده است. پاک‌سازی داده‌های تاریخی/این volumeها فقط پس از تعیین صریح مالک. حذف ایمیج و build cache عمدتاً دیسک را آزاد می‌کند، نه الزاماً RAM را.

### [2026-12-09 20:47 UTC] حذف صریح بکاپ‌ها و volume بلااستفاده با تأیید مالک
- پس از نمایش جزئیات و انتخاب صریح مالک، **همهٔ محتویات** `/opt/backups` شامل چهار dump پایگاه‌داده، خروجی‌های تحقیقاتی CSV و bundleها حذف شد؛ خود پوشه خالی باقی ماند. این داده‌ها از این محل دیگر قابل بازیابی نیستند.
- volume ناشناس PostgreSQL با شناسهٔ `657ad950fbfa47f4b38c0e6e73078782ba3a5981265bad022ac50c32cb2569bb`، ساخته‌شده در ۲۰۲۶-۱۲-۰۵ و حدود ۵GiB، پس از بررسی مجدد عدم اتصال به هر کانتینر، حذف شد. volume فعال `titan_postgres_data` دست‌نخورده است. محتویات volume حذف‌شده دیگر از این محل قابل بازیابی نیستند.
- قبل/بعد مصرف دیسک ریشه `23145869312` → `15774167040` بایت؛ `df -h` از ۵۸٪ به ۴۰٪. PostgreSQL، Redis و worker بلافاصله پس از عملیات healthy بودند؛ هیچ restart، migration یا حذف داده در volume عملیاتی انجام نشد. وجود/قابلیت restore سایر نقاط بازیابی مستقلاً بررسی نشده است.

### [2026-12-09 21:07 UTC] اصلاح مسیر ارسال Sniper و زمان پیام — `f9ba68a`
- با درخواست مالک، ناسازگاری `score=RR` در Sniper با آستانهٔ قدیمی `min_score=55` در مسیر ارسال برطرف شد. برای Sniper registry/verdict و RR اولیه کنترل و سپس RR برآوردی با quote تازه، اسپرد، کارمزد و لغزش ثابت و بودجهٔ funding برای ۲۴ ساعت محاسبه می‌شود؛ دادهٔ ناقص/کهنه، ورود پشت‌سرگذاشته، RR برآوردی کمتر از ۴ و کندل مبنای قدیمی‌تر از ۱۵ دقیقه ارسال نمی‌شوند. دو ردیف قدیمی NEW در بررسی فقط‌خواندنی با شرط قدمت رد شدند و بازپخش نشدند. فرض ۲۴ ساعت الزام بستن معامله بعد از ۲۴ ساعت نیست و RR/اجرای واقعی ضمانت نمی‌شود.
- در پیام Sniper امتیاز ظاهری حذف و «زمان آماده‌سازی پیام» از «زمان بسته‌شدن کندل مبنا» جدا شد. زمان آماده‌سازی، زمان پذیرش Telegram نیست. retryهای Sniper قبل از ارسال مجدداً همین گیت‌ها را می‌گذرانند. صرفاً مسیر Sniper تغییر کرد؛ ATL و تنظیمات اعلان تغییر نکردند.
- قبل از استقرار: PostgreSQL17/Redis7 مجزا، migration از DB خالی و کل suite: **۲۹۰ passed، صفر skipped**، ۱۴ هشدار قبلی. تست ارسال با HTTP mock و بدون پیام واقعی. Ruff و mypy ماژول notifications تمیز؛ Ruff کل مخزن ۶ خطای تست قدیمی و mypy کل مخزن ۸ خطای ATL موجود گزارش داد؛ ATL تغییر نکرد. شرح کامل: `docs/reports/2026-12-09-sniper-delivery-fix_FA.md`.
- `main` به `f9ba68a` fast-forward شد؛ ایمیج از پایهٔ `7dc0b72` overlay شد تا dependency ثابت بماند. ۹۵ فایل Python ایمیج پایه با سورس قبل و ۹۶ فایل ایمیج جدید با commit مقصد تطبیق داشتند. فقط worker `--no-deps --no-build` تعویض شد؛ DB/Redis restart و migration نداشتند. ایمیج `7dc0b72` فعلاً برای rollback حفظ شد.
- بررسی اولیه ۲۱:۰۷:۴۱ UTC: worker healthy با restart صفر؛ PostgreSQL/Redis healthy؛ jobهای ATL، market، lifecycle و paper موفق؛ SMD در حال اجرا، یک polling تلگرام فعال، بدون traceback یا نشانگر ERROR در بررسی کوتاه. **هیچ پیام آزمایشی به کاربران فرستاده نشد؛ تحویل واقعی سیگنال جدید هنوز مشاهده نشده و ممکن است به‌علت گیت داده/نقدشوندگی یا نبود setup اتفاق نیفتد.**
