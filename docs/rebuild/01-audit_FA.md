# فاز ۱ — ممیزی کامل پیش از بازطراحی (۲۰۲۶-۱۲-۱۰)

مبنای این ممیزی: بررسی مستقیم کد `main`، سرور Production و دیتابیس زنده، و مستندات رسمی API توبیت.

## ۱) وضعیت GitHub و Production

| مورد | مقدار |
|---|---|
| HEAD شاخهٔ `main` | `52fd389` |
| checkout سرور `/opt/titan` | `52fd389` (clean، همگام با origin) |
| image در حال اجرا | `titan-worker:52fd389` |
| سرویس‌ها | worker / postgres / redis — همگی healthy |
| Telegram | ۲۶۲ delivery، همه SENT |

ناسازگاری جزئی یافت‌شده: `TITAN_IMAGE_TAG=f9ba68a` در `.env` سرور با image اجراشده (`52fd389`) یکی نبود — در چرخهٔ استقرار همین نوبت اصلاح شد.

## ۲) نقشهٔ موتور فعلی و احکام

طبق دستور مالک، مبنای کار موتور فعلی نیست. تنها قابلیت معاملاتی حفظ‌شده ATL است.

### DISCARD — حذف کامل در فاز ۳ (منطق معاملاتی مردود)

| مسیر | دلیل |
|---|---|
| `modules/sniper/` (setups, structure, live, validation) | معماری تولید سیگنال فعلی؛ جایگزینی از پایه |
| `modules/short_term/` (service, interactive) | سیگنال‌دهی روزانهٔ فعلی + گیت تعاملی |
| `modules/strategies/` (camac, families, implementations) + `modules/strategy_engine/` | CAMAC و کل منطق استراتژی‌های فعلی |
| `modules/research/` (backtest/validation/lab/experimental) | بک‌تستر فعلی مبنای موتور جدید نیست؛ بک‌تستر جدید event-driven نوشته می‌شود |
| `modules/dayhunt/` | در باتری رد شده؛ فقط اسکن بی‌صدا بود |
| `modules/premove/` (c1_shadow, events, asof) | shadow قدیمی؛ موتور premove جدید جایگزین می‌شود |
| `modules/assets/scoring.py` و رتبه‌بندی BEST/rotation | منطق BEST و Confidence فعلی مردود |
| `modules/paper/engine.py`, `modules/risk/manager.py` | بازنویسی بر اساس قوانین جدید ریسک/کیفیت ورود |

### KEEP — حفظ مستقل

| مسیر | شرط |
|---|---|
| `modules/atl/` (engine + جریان هشدار) | مستقل از موتور جدید بماند؛ در بازطراحی دست‌نخورد؛ نباید از کار بیفتد |

### REUSE-IF-PROVEN — زیرساخت غیرمعاملاتی (پس از بررسی فنی سالم شناخته شد)

| مسیر | وضعیت بررسی |
|---|---|
| `exchange/toobit/` (client + rate-limit وزن‌دار ۲۴۰۰/min) | ✅ سالم — با افزودن استریم‌های `trade`/`depth` توسعه می‌یابد |
| `modules/market_data/` (collector, validation, derivatives, queries, websocket) | ✅ سالم — چرخش OI/funding/DQ و upsert کندل‌ها پایدار |
| `workers/` (runner, locks, retention) | ✅ سالم — زمان‌بندی cron فازدار، قفل PG |
| `modules/notifications/` (delivery, lifecycle, retry, bot) | ✅ زیرساخت سالم — **قالب‌ها بازنویسی می‌شوند** (لحن فارسی طبیعی جدید) |
| `db/` + `migrations/` | ✅ پایهٔ سالم — مدل‌های سیگنال/کیفیت جدید اضافه می‌شوند |
| `api/`, `dashboard/` | پوسته — بعد از موتور سازگار می‌شود |

## ۳) موجودی دادهٔ Production (برای تحقیق و بک‌تست)

قراردادها: **۸۰۳ مجموع / ۵۱۳ Perpetual کریپتوی فعال** (پویا، بدون سقف ثابت)

| داده | ردیف‌ها | از تاریخ | عمق |
|---|---|---|---|
| کندل 1d | ۲۳۲K | 2022-10-25 | ~۴ سال ✅ |
| کندل 4h | ۲۸۳K | 2026-03-27 | ~۸.۵ ماه |
| کندل 1h | ۴۵۲K | 2026-09-30 | ~۲.۳ ماه |
| کندل 30m | ۴۵۷K | 2026-10-31 | ~۱.۴ ماه |
| کندل 15m | ۶۵۰K | 2026-11-16 | ~۳.۵ هفته |
| کندل 5m | ۱.۳۹M | 2026-11-27 | ~۲ هفته |
| کندل 3m | ۱.۸۶M | 2026-11-29 | ~۱۱ روز |
| کندل 1m | ۳.۷۷M | 2026-12-01 | ~۹ روز |
| funding | ۹۷K | 2026-01-03 | ~۱۱ ماه (قابل backfill عمیق‌تر) |
| open interest | ۱.۰۸M | 2026-12-03 | فقط ~۷ روز |
| ticker | ۹۶۰K | 2026-12-08 | ~۲ روز (retention) |
| orderbook snapshot | ۱۹۹K | 2026-12-06 | ~۴ روز |

کندل‌ها ستون‌های `taker_buy_base/quote_volume` دارند → جریان سفارش درشت (taker buy vs sell) در سطح کندل از تاریخ موجود است.

## ۴) قابلیت‌های واقعی API توبیت (مستندات رسمی، ۲۰۲۶-۱۲-۱۰)

- **WebSocket بازار** (`wss://stream.toobit.com/quote/ws/v1`) توپیک‌ها: `realtimes`, **`trade`**, `kline_$interval`, **`depth`** → جریان معاملات لحظه‌ای و به‌روزرسانی دفتر سفارش (BBO با نسخه) **در دسترس است** — کلاینت فعلی فقط `kline` و `realtimes` دارد.
- بازه‌های kline شامل **12h** (نیاز بخش ۳ مأموریت) ✅
- REST: `klines`, `depth`, tickerها, `bookTicker`, `markPrice`, `fundingRate` + `historyFundingRate`, `openInterest`, `globalLongShortAccountRatio`, `index`
- **نبود تاریخچهٔ tick/trade/depth**: میکروتاریخچهٔ ورود (اسکالپ ثانیه‌ای) از منبع تاریخی در دسترس نیست.

## ۵) ظرفیت سرور Production

`1 vCPU / 1.9GB RAM (≈۷۹۰MB آزاد) / 23GB disk` — بار فعلی: worker ~48% + postgres ~25% CPU.
→ موتور جدید **باید** event-driven با state افزایشی و صف‌های bounded طراحی شود؛ بار تحقیقاتی/backfill با `nice` و خارج از اوج جاب‌ها اجرا شود.

## ۶) محدودیت‌های واقعی (صادقانه)

1. **تاریخچهٔ tick/depth نداریم** → معیارهای کیفیت ورود (قیمت ۵s..۵m پس از سیگنال، §۱۱) از لحظهٔ استقرار shadow **به‌صورت زنده** اندازه‌گیری می‌شوند؛ ارزیابی تاریخی آن‌ها با دادهٔ 1m تقریبی است و به‌عنوان اثبات قطعی گزارش نمی‌شود.
2. **عمق تاریخ 1m فقط ~۹ روز** → backfill عمقی 1m/5m از REST (وزن‌دار) در برنامهٔ P0/P1 انجام می‌شود.
3. تاریخچهٔ OI کوتاه (~۷ روز)؛ funding تا ۱۱ ماه و قابل backfill عمیق‌تر.
4. **سرور تک‌هسته** — سقف پردازش هم‌زمان واقعی؛ گسترش پوشش باید با بودجهٔ CPU همراه باشد.
5. دادهٔ صرافی‌های Binance/Bybit/OKX (هوش متقاطع) هنوز جمع‌آوری نمی‌شود → افزونهٔ اختیاری بعدی.

## ۷) تصمیمات عملیاتی

- **موتور معاملاتی فعلی تا لحظهٔ جایگزینی کامل روشن می‌ماند**؛ جریان سیگنال کاربرپسند فعلی بدون تأیید کتبی مالک تغییر نمی‌کند. در فاز ۳، موتور جدید جایگزین و مسیرهای قدیمی حذف می‌شوند.
- ATL دست‌نخورده و مستقل می‌ماند.
- هر واحد تست‌شده بلافاصله روی `main` و Production مستقر می‌شود (چرخهٔ اجباری).
