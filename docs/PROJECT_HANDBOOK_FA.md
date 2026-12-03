# پروندهٔ جامع پروژه TITAN — راهنمای تحویل و ادامهٔ کار

> **این فایل نقطهٔ شروع سشن بعدی است.** قبل از هر تغییر، آن را بخوانید، سپس `git status --short`، `git log -5 --oneline` و فایل‌های مرتبط را بررسی کنید. این سند خلاصهٔ ساختار و تصمیم‌هاست، نه جایگزین کد، migrationها یا گزارش‌های تفصیلی. وضعیت مخزن ممکن است پس از نوشته‌شدن سند تغییر کند.

**کاربرد:** نگه‌داشتن تصویر پروژه برای توسعه‌دهنده/دستیار در سشن‌های بعدی.
**زبان مستند:** فارسی؛ نام فایل‌ها، کلاس‌ها و شناسه‌های کد عیناً حفظ شده‌اند.
**مخزن:** `/home/user/titan` در محیط فعلی.
**تاریخ وضعیت این تحویل:** ۲ دسامبر ۲۰۲۶ (به وقت محلی کاربر، Asia/Tehran). برخی فایل‌های تاریخی پروژه تاریخ ۳ دسامبر دارند؛ برای زمان فعلی به ساعت محیط اجرا رجوع کنید.

---

## ۱) معرفی در یک نگاه

TITAN پلتفرم اطلاعات بازار، پایش، تحقیقات و تولید سناریوی معاملاتی برای **قراردادهای perpetual مارجین‌شده با USDT در Toobit** است. دادهٔ صرافی از endpointهای عمومی می‌آید. پلتفرم برای تحلیل و هشدار طراحی شده، نه اجرای سفارش زنده.

### مرز ایمنی قطعی

- کد فعلی **signal-only** است؛ order router زنده، حساب خصوصی صرافی، برداشت وجه یا اجرای سفارش واقعی ندارد.
- `TITAN_TRADING_ENABLED` در این build عمداً در config به `False` محدود است؛ آن را برای «تست» دور نزنید.
- استراتژی تحقیقاتی جدید باید ابتدا تحقیق/اعتبارسنجی شود، سپس در صورت داشتن شواهد کافی paper-forward؛ هیچ استراتژی تازه‌ای خودکار به معامله زنده route نمی‌شود.
- تا مجوز روشن کاربر، موتورهای سیگنال، floor، اعلان‌ها یا trading را در production روشن/خاموش نکنید و سرویس را restart/deploy نکنید.
- **رابط مورد تأیید کاربر برای ارتباط و سلامت، Telegram با long polling است.** داشبورد وب/API عمومی را نسازید یا منتشر نکنید. کد API و داشبورد از قبل در repository وجود دارد؛ وجودشان به معنای مجوز expose کردن نیست.
- به `/var/www/camaclift`، Nginx یا landing page موجود دست نزنید.
- هیچ credential، token، رمز پایگاه‌داده یا مقدار `.env` را در پاسخ، گزارش، commit، URL یا فایل workspace وارد نکنید. `.env` در gitignore است؛ فقط `.env.example` با مقادیر placeholder را مستند کنید.

## ۲) دامنهٔ محصول و تفکیک موتور‌ها

### الف) دادهٔ بازار و universe

- کشف نماد/قرارداد از `exchangeInfo` عمومی Toobit.
- طبقه‌بندی metadata؛ دارایی غیرکریپتو/RWA برای موتورهای crypto کنار گذاشته می‌شود.
- ذخیرهٔ کندل‌های بسته‌شده و اعتبارسنجی OHLC، gap، ordering، freshness و duplicate.
- ticker، دفتر سفارش top-of-book، funding و open interest به‌عنوان مشاهده‌های snapshot/تاریخی.
- WebSocket در کد پشتیبانی و reconnect می‌شود؛ کندل REST مرجع authoritative برای close/repair است.

### ب) موتور Short-term futures

کد: `src/titan/modules/short_term/`

سناریوهای توضیح‌پذیر LONG/SHORT شامل جهت، setup، timeframe، ورود/stop/TPها، امتیاز، دلیل و lifecycle. setupهای فعلی شامل روند/pullback، breakout و momentum است. خروجی یک **سناریوی تحلیلی** است، نه سیگنال تضمینی یا احتمال کالیبره‌شده.

### ج) موتور Full-market floor

کد: `src/titan/modules/floors/`

- پایش تمام قراردادهای crypto perpetual واجد شرایط؛ Core/Watchlist یا Top-N تحقیق سقف این موتور نیست.
- گردش batch با cursor ذخیره‌شده؛ batch size فقط میزان یک نوبت را محدود می‌کند.
- pivots فقط پس از right-bar confirmation؛ سطوح/شناسه‌ها علت‌مند و قابل پیگیری‌اند.
- stageهای کلی: `APPROACHING`, `TOUCHED`, `PROBABLE_FLOOR`, `CONFIRMED_REVERSAL`, `BROKEN`.
- شکست کف رویداد ریسک است، نه پیشنهاد خرید.
- ارزیابی تاریخی prefix-based و causal؛ محدودیت‌های replay در `docs/engines.md`.

### د) پایش بازار

کد: `src/titan/modules/monitoring/`

تشخیص جهش قیمت/حجم، spread، funding، OI، حرکت سریع و دادهٔ کهنه؛ overview بازار، breadth و شرایط advance/decline/volatility. اگر tickerها stale باشند، سیستم `NO_DATA` می‌دهد، نه وضعیت ساختگی.

### هـ) استراتژی، اعتبارسنجی و paper

کدهای `src/titan/modules/research/`, `strategies/`, `strategy_engine/`, `paper/`, `risk/`.

مسیر مفهومی:

1. تعریف نسخه/منبع/پارامتر/فرضیهٔ استراتژی.
2. بک‌تست رویدادمحور با کارمزد، slippage، funding و قواعد محافظه‌کارانهٔ اجرا.
3. تقسیم chronological Train/Validation/OOS؛ جلوگیری از leakage و نگاه‌به‌آینده.
4. دروازهٔ validation/promotion؛ فقط strategy assignment تأییدشده وارد تولید سیگنال می‌شود.
5. paper simulation و snapshot ریسک.

نتایج بک‌تست/تعداد کم معامله به‌تنهایی اثبات سودآوری نیست. تحقیقات گسترده باید از مسیر داده/هشدار حیاتی جدا بماند.

### و) اعلان‌ها و کنترل

کد: `src/titan/modules/notifications/` و `bot.py`.

Telegram از long polling استفاده می‌کند (نه webhook). ارسال دارای dedup/attempt/retry و category settings است. تا مجوز کاربر اعلان تولیدی را فعال نکنید؛ در محیط production آخرین وضعیت دانسته‌شده: اعلان‌ها خاموش بودند.

## ۳) معماری و مسیر داده

```text
Toobit REST / Public WebSocket
            │
            ▼
Exchange client + collector + candle validation/reconciliation
            │
            ▼
       PostgreSQL (production) / SQLite (local tests)
            │
  ┌─────────┼──────────┬────────────┬────────────┐
  ▼         ▼          ▼            ▼            ▼
Short-term  Floors   Monitoring  Research/     ATL
                                  Validation
  │         │          │            │
  └─────────┴──────────┴────────────┴────────────┘
                         │
                  Telegram delivery
             (فقط در صورت فعال‌بودن صریح)
```

`market_candles` مخزن مشترک است؛ engineها نباید هرکدام همان کندل‌ها را جداگانه از exchange بگیرند. کندل derived از lower timeframe فقط وقتی ساخته می‌شود که همهٔ constituent bars معتبر، پیوسته و بسته باشند. REST برای bootstrap، gap repair و تأیید close است.

### WebSocket محدودیت مهم

`src/titan/modules/market_data/websocket.py` reconnect/backoff دارد و handler را مستقیماً در مسیر خواندن اجرا می‌کند. در این مسیر صف bounded اولویت‌دار جدا وجود ندارد؛ کندی handler/DB باید با instrumentation و load test بررسی شود. بهبود صف بدون رفتار replay و ثبت drop/lag نباید deploy شود.

## ۴) نقشهٔ فایل‌ها

### هسته

| مسیر | وظیفه |
|---|---|
| `src/titan/main.py` | ساخت FastAPI app و lifespan؛ در production docs خاموش‌اند؛ API و فایل dashboard در کد هستند اما expose در production طبق دستور کاربر مجاز نیست. |
| `src/titan/cli.py` | CLI یک‌باره برای scan، backfill، research، paper، floor، worker و غیره. |
| `src/titan/core/config.py` | Settings/Pydantic؛ تنظیمات با prefix `TITAN_`. |
| `src/titan/core/logging.py` | structured logging. |
| `src/titan/db/models.py` | مدل‌های SQLAlchemy، indexها و constraintها؛ تغییر schema باید migration داشته باشد. |
| `src/titan/db/session.py` | engine/session factory؛ هم‌اکنون pre-ping فعال، pool size قابل تنظیم هنوز پیاده نشده. |
| `src/titan/exchange/toobit/client.py` | REST عمومی، rate limit، timeout، retry/backoff. |
| `src/titan/exchange/toobit/schemas.py` | schemaهای ورودی exchange. |
| `src/titan/modules/market_data/collector.py` | history paging، sync، derive، validation و ذخیره candle. |
| `src/titan/modules/market_data/websocket.py` | WebSocket public، heartbeat، reconnect و REST reconciliation بعد از اتصال مجدد. |
| `src/titan/modules/market_data/derivatives.py` | funding/OI history sync. |
| `src/titan/modules/atl/engine.py` | bootstrap/history و پایش ATL، alert dedupe و state. |
| `src/titan/modules/intelligence/` | indicators/features/regime و تحلیل چندتایم‌فریمی. |
| `src/titan/modules/short_term/` | سناریوهای کوتاه‌مدت و lifecycle. |
| `src/titan/modules/floors/` | سطوح کف، alert، batch scan و replay. |
| `src/titan/modules/monitoring/` | anomalies/overview بازار. |
| `src/titan/modules/strategies/` | تعریف‌های strategy/family. |
| `src/titan/modules/research/backtest.py` | event-driven backtest، اجرای هزینه/quantity limits. |
| `src/titan/modules/research/validation.py` | split chronological، walk-forward/robustness و شروط promotion. |
| `src/titan/modules/research/lab.py` | registry آزمایش، منابع و اجرای discovery. |
| `src/titan/modules/strategy_engine/` | تولید سیگنال فقط از assignments. |
| `src/titan/modules/paper/` و `risk/` | اجرای شبیه‌سازی و کنترل ریسک. |
| `src/titan/modules/notifications/` | قالب، فیلتر و ارسال/retry تلگرام. |
| `src/titan/workers/runner.py` | APScheduler و job schedule. |
| `src/titan/workers/jobs.py` | business wrappers، worker jobs، retention. |
| `src/titan/workers/locks.py` | job locking/tracking cross-process. |
| `migrations/versions/` | migration chain Alembic؛ هر تغییر مدل نیازمند revision. |
| `tests/unit/` | تست isolated DB با pytest fixtures در `tests/conftest.py`. |

### مستندات مرجع مخزن

- معماری/موتورها/داده/تنظیمات: `docs/architecture.md`, `docs/engines.md`, `docs/data-model.md`, `docs/configuration.md`.
- API/CLI/استقرار/امنیت: `docs/api.md`, `docs/operations.md`, `docs/deployment.md`, `docs/security.md`.
- توسعه/روش تحقیق/ADR: `docs/development.md`, `docs/research-methodology.md`, `docs/adr/`.
- گزارش‌های اجراشده: `docs/reports/`.

## ۵) پایگاه داده و retention

### Engineها و مدل‌های عمده

PostgreSQL مقصد production است؛ SQLite برای توسعه/تست. مدل‌ها شامل:

- بازار: `exchanges`, `contracts`, `market_candles`, `market_tickers`, `orderbook_snapshots`, `funding_history`, `open_interest_history`, `data_quality_reports`.
- تحقیق/asset intelligence: `asset_scores`, `asset_rankings`, `asset_rotation_history`, `market_regimes`, `strategy_definitions`, `backtest_runs`, `backtest_trades`, `validation_results`, `strategy_assignments`.
- خروجی/ریسک: `signals`, `signal_events`, `signal_performance`, `paper_accounts`, `paper_trades`, `portfolio_risk_snapshots`.
- engineها: `short_term_signals`, `floor_levels`, `floor_alerts`, `floor_alert_events`, `floor_evaluation_runs`, `market_anomalies`, `market_overview_snapshots`, `market_conditions`.
- عملیات: `job_runs`, `job_locks`, `system_events`, `api_health_logs`, `notification_settings`, `telegram_deliveries`.

کندل یکتا بر اساس `(contract_id,timeframe,open_time)` است. پیش از تغییر unique key یا partition، محدودیت PostgreSQL برای کلید partition و queryهای موجود را بررسی کنید.

### Retention — وضعیت جاری workspace

**سیاست پیش‌فرض قدیمی/قبلی:** `apply_retention` حذف کندل‌های بیش از ۱۲۰ روز، tickerهای بیش از ۱۴ روز و orderbookهای بیش از ۳ روز را انجام می‌داد. این برای ATL و قابلیت بازسازی تاریخچه امن تلقی نشد.

**تغییر تازه در workspace:** کندل‌ها دیگر به‌طور خودکار حذف نمی‌شوند؛ ticker ۱۴روزه و orderbook ۳روزه همچنان حذف می‌شوند. این تغییر در `src/titan/workers/jobs.py` و `tests/unit/test_retention.py` است. `docs/data-model.md` هنوز ممکن است متن قدیمی retention را داشته باشد؛ هنگام ادامه با این فایل و کد تطبیق دهید.

### ایندکس تکراری — تغییر تازه workspace

`market_candles` هم UniqueConstraint و هم non-unique B-tree دقیقاً یکسان داشت. ایندکس دوم از metadata مدل حذف شده. Migration برگشت‌پذیر `migrations/versions/f4a2c7d91e30_drop_duplicate_candle_index.py` اضافه شده. **در production اجرا نشده.** قبل از اجرای آن: backup، `alembic current`, نسخهٔ server، staging، lock duration، plan query و rollback آماده باشد.

### retention/archive لازم برای مقیاس

دادهٔ حیاتی را برای صرفه‌جویی خاموش/حذف نکنید. آرشیو فشرده فقط پس از طرح retrieval، manifest/checksum و restore test. Partition ماهانه/سالانه، bulk upsert و index maintenance ابتدا با benchmark/EXPLAIN روی staging بررسی شوند.

## ۶) زمان‌بندی و منابع

`TitanWorker` از APScheduler استفاده می‌کند؛ هر job دارای `max_instances=1`, `coalesce=True` و DB lock است. این محدودیت برای jobهای **هم‌نام** است، نه quota کلی CPU/DB بین تمام jobهای متفاوت. کار heavy/research هنوز process isolation و صف priority تضمین‌شده ندارد.

زمان‌بندی پیش‌فرض در `src/titan/workers/runner.py`:

- universe discovery: ۶ ساعت.
- snapshot: ۶۰ ثانیه.
- shared candle sync: ۶۰ ثانیه.
- ATL monitor: ۶۰ ثانیه، batch ۱۵ در runner کنونی.
- floor monitor: ۶۰ ثانیه، batch از config.
- anomalies: ۶۰ ثانیه؛ overview: ۵ دقیقه.
- short-term: ۱۲۰ ثانیه.
- floor evaluation: ۶ ساعت.
- asset scoring/core intelligence/strategy signals: ۵ دقیقه.
- paper cycle: ۶۰ ثانیه.
- funding sync: ۸ ساعت.
- retention: روزانه.
- Telegram notification retry: ۶۰ ثانیه.

**منبع حقیقت cadence:** کد `runner.py` و `Settings` هستند؛ `.env.example` ممکن است کامل یا همگام با وضعیت deployment نباشد.

## ۷) پیکربندی، اجرا و تست

### فایل‌های مجاز برای مشاهده

- `.env.example`: نام متغیرها و placeholder امن.
- `.env`: اگر وجود دارد، هرگز محتوایش را نمایش/کپی/commit نکنید.
- Compose: `docker-compose.yml`; worker/Postgres/Redis reference local stack. API profile اختیاری web است و نباید در production expose شود بدون درخواست روشن.

تنظیمات کلیدی در `src/titan/core/config.py`: `database_url`, `redis_url`, Toobit timeout/concurrency/RPM/retries، universe limits، scan intervals، history bars، Telegram flags، paper/risk limits و invariant trading.

### نصب محلی مرجع

```bash
cd /home/user/titan
python3.12 -m venv .venv
source .venv/bin/activate
pip install -e '.[dev]'
cp .env.example .env  # فقط برای اولین بار؛ مقادیر secret واقعی را وارد گزارش نکنید
alembic upgrade head
pytest -q
```

در محیط فعلی `.venv` از قبل هست؛ قبل از نصب مجدد dependencyها بررسی کنید. SQLite local برای tests پذیرفته است؛ production PostgreSQL است.

### Quality gates

```bash
.venv/bin/ruff check src tests migrations
.venv/bin/ruff format --check src tests migrations
.venv/bin/mypy src
.venv/bin/pytest -q
.venv/bin/alembic heads
.venv/bin/alembic current
```

پیش از migration/deploy: test suite کامل، `git diff --check`, backup و maintenance plan. از اجرای آزمون‌های سنگین یا research روی مسیر هشدار زنده اجتناب کنید.

## ۸) Production و وضعیت دسترسی

آخرین دانستهٔ تحویلی دربارهٔ production:

- نصب: `/opt/titan` روی `root@45.146.241.205`.
- آخرین commit ثبت‌شده در context قبلی: `5442f3b` (fix bounded ATL batches for timely commits).
- Telegram باید long polling باشد، نه webhook.
- اعلان‌ها و موتورهای floor/short-term قبلاً خاموش تأیید شده‌اند؛ هیچ‌یک را فعال نکنید.
- backfill مربوط به ATL ناقص گزارش شده بود.
- در ممیزی منابع همین گفتگو، SSH با روش غیرتعاملی شکست خورد (`Permission denied (publickey,password)`). این صرفاً ثابت می‌کند از این محیط احراز هویت انجام نشد؛ نه اینکه سرور خاموش است.
- تغییرات workspace در این سند، retention و migration ایندکس production deploy نشده‌اند.

هرگونه اختلاف میان این حافظه و سرور باید با مشاهدهٔ read-only حل شود. هیچ‌وقت صرفاً به خاطر متن مستند رویهٔ production را حدس نزنید.

## ۹) وضعیت کارهای جاری در مخزن (بسیار مهم)

در زمان ساخت این سند، مخزن تغییرات محلی/uncommitted و فایل‌های untracked دارد. پیش از اصلاح/commit باید `git status --short` را بخوانید؛ تغییرات را پاک، reset، checkout یا جابه‌جا نکنید.

### Strategy Discovery Lab

گزارش و artifacts:

- `docs/reports/2026-12-02-strategy-discovery-lab.md`
- `docs/reports/2026-12-02-strategy-discovery-screen.json`
- `scripts/run_discovery_screen.py`
- `src/titan/modules/research/lab.py`

گزارش آخر: ۱۹ family، ۳۰۴ configuration، ۱٬۲۱۶ run و ۸۳۲ run تکراری fingerprint پیشتر ثبت شده؛ ۱۰۰ تست پس از تغییرات resource این workspace موفق شد. هیچ strategy به promotion نرسیده. دادهٔ ارزیابی کوتاه و OOS در فرایند تحقیق چندبار دیده شده؛ نتایج مثبت معدود را edge ندانید. وضعیت Toobit contract quantity unit در برابر `contractMultiplier` unresolved است.

### بهینه‌سازی منابع/DB

- `docs/reports/2026-12-03-resource-database-audit.md`: ممیزی محدود به code + local SQLite؛ production قابل دسترس نبود.
- retention candle deletion غیرفعال شده؛ تست در `tests/unit/test_retention.py`.
- migration حذف duplicate index اضافه شده، روی DB اجرا نشده.
- `Database` هنوز pool tuning configurable ندارد؛ `runner` هنوز bounded global priority queue ندارد؛ memory/load/DB query production benchmark انجام نشده.
- local `data/titan.db` در زمان ممیزی 580 MiB و حدود 2.18M candle row داشت؛ این SQLite workspace است، نه server PostgreSQL.

### ATL/Telegram کارهای پیشین

- `docs/reports/2026-12-03-telegram-atl-implementation.md` در `git status` تغییرکرده بود؛ قبل از ویرایش آن را بخوانید.
- ATL history gap گزارش شده بود؛ قبل از هر backfill جدید، وضعیت actual table/latest rows و API limits را بررسی کنید.

### فایل‌های تغییرکرده‌ای که در status ثبت شده بودند

زمان ساخت handbook: `docs/reports/2026-12-03-telegram-atl-implementation.md`, `src/titan/db/models.py`, `src/titan/modules/research/backtest.py`, `src/titan/modules/strategies/families.py`, `src/titan/workers/jobs.py`, `tests/unit/test_backtest.py`; untracked: discovery reports/scripts/lab/tests, migration duplicate-index, retention test, resource audit. این فهرست ممکن است پس از ساخت خود handbook تغییر کند؛ `git status` منبع حقیقت است.

## ۱۰) یافته‌ها/ریسک‌های شناخته‌شده

1. **سرور مشاهده نشده:** CPU/RAM/IO/disk/network, DB connections, workers, query plans، delays و actual feature flags نامعلوم‌اند.
2. **PostgreSQL pool:** `src/titan/db/session.py` فقط `pool_pre_ping` تنظیم دارد؛ با تعداد process و `max_connections` باید pool budget تعریف شود.
3. **اولویت jobها:** اجرای همزمان jobهای مختلف محدودیت global ندارد؛ بک‌تست می‌تواند منابع را با ingestion/alerts شریک شود.
4. **WebSocket handler inline:** bounded queue/backpressure/replay metrics کامل نداریم؛ end-to-end failover لازم است.
5. **Retention:** کندل خام دیگر حذف نمی‌شود، پس disk growth باید مانیتور شود؛ archive محافظت‌شده نیازمند design/restore test.
6. **History gaps:** ATL historical backfill قبلاً ناقص گزارش شده؛ گزارش جدیدتر را قبل از اقدام بررسی کنید.
7. **Toobit quantity units:** contract quantity/metadata conversion هنوز اثبات نشده؛ نتیجهٔ بک‌تست را sizing-safe لایو تلقی نکنید.
8. **Discovery evidence:** sample window کوتاه، نتایج exploratory، multiple-testing correction و long OOS آینده هنوز لازم است.
9. **Tests ≠ production test:** ۱۰۰ تست واحد/یکپارچه محلی، load/soak, Postgres, WebSocket outage و alert latency تولید را اثبات نمی‌کند.
10. فایل `docs/data-model.md` ممکن است migration تازه و تغییر retention را هنوز منعکس نکند؛ همگام‌سازی documentation یکی از کارهای بعدی است.

## ۱۱) پیشنهاد مسیر ادامهٔ کار (بدون deploy خودکار)

1. این فایل، گزارش منابع و reports جاری را بخوانید؛ `git status`, `git log`, migration head را ثبت کنید.
2. برای هر task، ابتدا scope و safety impact را روشن کنید. مسیر /opt/titan و secretها را بدون دسترسی روشن و مجوز صریح دستکاری نکنید.
3. برای ممیزی production از کاربر read-only access یا خروجی redacted metrics بخواهید؛ secretها را دریافت/ثبت نکنید.
4. مرحلهٔ اول performance: اندازه‌گیری baseline (CPU/RSS/IO/DB pool/queue/ingest lag/alert latency) و `EXPLAIN ANALYZE`; هیچ حذف داده.
5. migration duplicate index را فقط پس از staging/backup/rollback و تأیید lock انجام دهید.
6. صف اولویت‌دار و pool tuning را جداگانه، با bounded concurrency و replay/observability، طراحی و تست کنید؛ ingestion/ATL/alerts اولویت بالا، analysis میانه، research پایین.
7. Full suite و failure/load tests؛ سپس درخواست مجوز مستقل برای deployment. تغییر در config flags هرگز نباید بی‌سروصدا engine/notifications را فعال کند.
8. در پایان، همین handbook و docs index را با وضعیت واقعی sync کنید؛ ادعاهای اندازه‌گیری‌نشده را صریحاً نامعلوم نگه دارید.

## ۱۲) مرجع سریع دستورات

```bash
# تصویر مخزن و تغییرات
cd /home/user/titan
git status --short
git log -5 --oneline

# تست و lint
.venv/bin/ruff check src tests migrations
.venv/bin/mypy src
.venv/bin/pytest -q

# migration state، بدون اجرای migration
.venv/bin/alembic heads
.venv/bin/alembic current
.venv/bin/alembic history --verbose

# migration واقعی فقط با backup، تأیید، staging و مجوز deploy
.venv/bin/alembic upgrade head
```

**هشدار:** دستور آخر تغییر schema انجام می‌دهد؛ در سشن عادی، production یا دیتابیس واقعی آن را اجرا نکنید مگر درخواست deploy روشن باشد و شروط ایمنی بالا برقرار باشند.

---

## تغییرات همین مستندسازی

این فایل handbook جدید است. هدفش ثبت context پایدار است، نه اعمال کد یا تنظیمات production. لینک آن باید در `docs/index.md` و README بماند تا در سشن بعدی به‌آسانی پیدا شود.
