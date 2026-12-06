# TITAN — گزارش اجرای موتورهای مستقل و ممیزی توسعه

> **Historical report:** Findings and implementation status refer to the date and revision described below; current behavior may differ. See [current handbook](../PROJECT_HANDBOOK_FA.md).

تاریخ اجرا: 2026-12-02 (UTC)

## نتیجه

سه موتور مستقل روی زیرساخت مشترک TITAN پیاده و آزمایش شدند:

1. سیگنال‌های تکنیکال کوتاه‌مدت فیوچرز، مستقل از چرخه research/promotion.
2. کشف کف و هشدار در سراسر بازار ارزهای دیجیتال، بدون وابستگی به Core/Watchlist/Top-50.
3. پایش عمومی بازار: ناهنجاری هر قرارداد، breadth و شرایط market-wide.

این خروجی‌ها سیگنال خرید قطعی، احتمال کالیبره‌شده یا دستور معامله نیستند. هیچ مسیر order-routing/withdrawal اضافه نشده است.

## ممیزی زنده Toobit

روی پایگاه داده موقت و جدا از داده توسعه، migration کامل اجرا و ارتباط عمومی با Toobit بررسی شد:

- زمان سرور Toobit دریافت شد.
- `exchangeInfo`: ‏797 قرارداد خام.
- قراردادهای crypto perpetual واجد شرایط پایش کف: ‏514.
- موارد غیرکریپتو/RWA و خارج از scope: ‏283 قرارداد مستثنا.
- snapshot زنده: ‏514 قرارداد؛ 9 ticker در لحظه بررسی stale علامت خورد.
- برای BTC-SWAP-USDT هشت تایم‌فریم 1m تا 1d با 600 کندل backfill شد؛ اعتبارسنجی هر هشت مورد PASS و quality score برابر 100 بود.

آزمایش عملیاتی محدود و واقعی انجام شد، نه soak test تمام‌بازار:

- اسکن کوتاه‌مدت روی 100 قرارداد منتخب: 2 سناریوی BTC (3m و 5m، هر دو MOMENTUM/SHORT) ساخته شد.
- اسکن کف روی یک batch پنج‌قراردادی: 122 FloorLevel و 25 هشدار فعال ثبت شد. فقط BTC در این آزمایش کندل backfill داشت.
- anomaly scan روی 514 قرارداد: 30 ناهنجاری ثبت شد.
- market overview: ‏505 ticker تازه، 160 صعودی، 344 نزولی، 1 بدون تغییر و 9 stale.
- ارزیابی علیّیBTC روی 1h با 600 کندل و افق 12 کندل: 414 نمونه؛ نتیجه در جدول `floor_evaluation_runs` ذخیره شد. این ارزیابی برای کالیبره کردن احتمال یا ادعای سودآوری استفاده نشده است.

ارسال Telegram در این اجرا غیرفعال بود؛ بنابراین پیام واقعی ارسال نشد و وضعیت تحویل‌ها DISABLED ثبت شد.

## معماری و مسیرهای اصلی

### داده مشترک

- `src/titan/modules/market_data/collector.py`: دریافت/derive کندل، اعتبارسنجی و ذخیره مشترک.
- `src/titan/modules/floors/service.py::sync_shared_market_candles`: یک مسیر دریافت برای هر سه موتور.
- `src/titan/workers/jobs.py::sync_shared_market_data`: زمان‌بندی بازه‌های due، تعمیر missing timeframeها و rotation.
- `market_candles` منبع مشترک است؛ موتورها نسخه خصوصی دانلود نمی‌کنند.

### موتور ۱: کوتاه‌مدت

- `src/titan/modules/short_term/engine.py`: تشخیص علیّی روی کندل بسته.
- `src/titan/modules/short_term/service.py`: انتخاب universe، فیلتر نقدشوندگی/spread، ذخیره، cooldown و lifecycle.
- تایم‌فریم‌ها: 1m، 3m، 5m، 15m، 30m، 1h، 4h.
- setupها: TREND_PULLBACK، BREAKOUT، MOMENTUM.
- خروجی: جهت، score، entry zone، stop، سه تارگت، R:R، دلایل و indicatorها.
- lifecycle: NEW → ACTIVE → TP1_HIT/TP2_HIT/TP3_HIT، یا STOPPED/EXPIRED.
- در برخورد هم‌زمان stop و target، stop محافظه‌کارانه اول پردازش می‌شود. کندلی که کاملاً از entry zone گپ می‌کند، fill محسوب نمی‌شود.

### موتور ۲: کف تمام‌بازار

- `src/titan/modules/floors/engine.py`: SWING_LOW، STRUCTURAL_FLOOR، RANGE_FLOOR، ROLLING_FLOOR، NEW_LOW، POTENTIAL_REVERSAL.
- pivotها فقط پس از right-confirmation ظاهر می‌شوند؛ ارزیابی تاریخی با truncated prefix انجام می‌شود.
- `src/titan/modules/floors/service.py`: شناسایی، clustering چندتایم‌فریمی، score، stage و هشدار.
- stageها: APPROACHING، TOUCHED، PROBABLE_FLOOR، CONFIRMED_REVERSAL، BROKEN.
- `scan_market_floors` تمام crypto perpetualهای واجد شرایط را با cursor چرخشی می‌خواند؛ هیچ فیلتر Core/Watchlist یا سقف کلی universe ندارد. عدد 514 فقط حداکثر اندازه یک batch در config است، نه سقف بازار.
- شکست کف حتی اگر score از فیلتر فعلی پایین‌تر آمده باشد، هشدار موجود را به‌روز می‌کند. هشدار BROKEN سیگنال خرید نیست.
- هشدار ساکت و بدون تغییر معنادار تمدید اعتبار می‌شود تا چرخه expire/re-notify ساخته نشود.
- `src/titan/modules/floors/evaluation.py`: replay علیّی و ذخیره متریک؛ future فقط برای outcome.

### موتور ۳: پایش بازار

- `src/titan/modules/monitoring/anomalies.py`: حرکت غیرعادی 24h، spread، funding، open interest، volume spike، حرکت سریع 5m/15m و داده stale.
- `src/titan/modules/monitoring/overview.py`: advancer/decliner، median/average change، volume، BTC/ETH، strongest/weakest و conditionهای MARKET_BROAD_DECLINE/ADVANCE/HIGH_VOLATILITY/DATA_STALE.
- کندل قدیمی و ticker stale/old از محاسبات اصلی حذف می‌شوند؛ tickerهای stale جداگانه گزارش می‌شوند.

## API

- Short-term: `GET/PUT /api/v1/short-term/settings`، `GET /api/v1/short-term/signals`، `GET /api/v1/short-term/signals/{id}`، `POST /api/v1/short-term/scan`، `GET /api/v1/short-term/summary`.
- Floors: presets/settings، levels، alerts، close alert، scan، shared-sync، evaluations و evaluate symbol زیر `/api/v1/floors`.
- Monitoring: `/api/v1/market/monitor`، `/market/monitor/summary`، `/market/anomalies`، `/market/overview`، `/market/overview/history`، `/market/conditions` و capture دستی overview.
- Notification settings مستقل برای TRADE_SIGNALS، FLOOR_ALERTS و MARKET_ANOMALIES.

## Migration

زنجیره روی SQLite تازه با موفقیت اجرا شد:

`b084507cd456` → `c5990975b931` → `d7e8f9a0b1c2` → `919792e09556`.

جدول‌های جدید شامل floor levels/alerts/events/settings/evaluation، short-term signals/settings، market anomalies/overview/conditions و notification delivery است. برای production باید `alembic upgrade head` روی PostgreSQL اجرا شود.

## کیفیت و اصلاح‌های ناشی از ممیزی

- اصلاح KeyError در اسکن کوتاه‌مدت وقتی ticker به‌دلیل stale/spread/liquidity skip می‌شود.
- اصلاح activation در گپ کامل از ناحیه ورود.
- رفع expire/re-notify هشدار کف بدون تغییر معنادار.
- رفع unique-key crash هنگام شناسایی مجدد کف broken/expired؛ تاریخچه همان سطح حفظ و reactivate می‌شود.
- جلوگیری از confluence خوشه‌ایِ زنجیره‌ای؛ اعضا باید overlap مشترک داشته باشند.
- جداسازی خطای هر قرارداد با savepoint تا یک قرارداد معیوب batch یا اسکن کوتاه‌مدت را متوقف نکند.
- حذف کندل‌های قدیمی از anomaly detection و tickerهای stale از breadth.
- تست path مستقل موتورها، full-market batch، lifecycle، causal replay و API.

نتیجه بررسی خودکار:

- `pytest`: ‏75 passed.
- `ruff check src tests`: passed.
- `ruff format --check src tests`: ‏97 files already formatted.
- `mypy src`: no issues in 74 source files.

## محدودیت‌های صریح

- اسکن/backfill زنده تمام 514 قرارداد و اجرای طولانی worker در این مرحله انجام نشده است؛ مسیر batch و rotation با تست و یک batch واقعی اثبات شده است.
- تعداد هشدار اولیه می‌تواند زیاد باشد؛ قبل از فعال‌سازی Telegram باید min_score، timeframeها، stageها و rate/دسته‌بندی اعلان تنظیم شود.
- scoreها uncalibrated هستند و نباید به‌صورت احتمال بازگشت از کف تفسیر شوند.
- ترتیب داخل کندل از OHLC مشخص نیست؛ lifecycle و evaluation محافظه‌کارانه‌اند.
- clustering چندتایم‌فریمی در replay تاریخی بازسازی نمی‌شود.
- نتایج تاریخی یا paper trading تضمین سود آینده نیست.
