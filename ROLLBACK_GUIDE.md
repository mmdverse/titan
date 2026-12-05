# ROLLBACK_GUIDE — راهنمای اجرایی بازگشت امن (Rollback) TITAN

> هدف: بازگرداندن سرویس سالم با **صفر از دست رفتن دادهٔ کندل، سیگنال، چرخهٔ عمر و Outbox** و بدون ایجاد «دو Writer هم‌زمان».
> هشدار امنیتی: در هیچ دستوری رمز/توکن مستقیم نوشته نمی‌شود؛ اتصال‌ها از متغیرهای محیطی امن خارج از Git تأمین می‌شوند.

---

## ۱. شرایط توقف فوری استقرار (Stop-the-line triggers)
در صورت مشاهدهٔ هرکدام از موارد زیر پس از Deploy، افزایش دامنه متوقف و بازگشت اجرا می‌شود:
1. خطای Migration، ناسازگاری `alembic_version` با Head موردانتظار کد، یا خطای قفل بیش از Retry مجاز.
2. توقف نوشتن کندل 1m بیش از **۳ دقیقه** بدون دلیل صرافی، یا توقف ارزیابی موقعیت‌های فعال بیش از **۱۰ ثانیه** در مسیر Live.
3. ثبت اشتباه TP/SL (مثلاً Long با `last < target` یا Short با `last > stop`)، یا رویداد تکراری برای یک `(entity, level, epoch)`.
4. ارسال تکراری یا بی‌ارتباط (بدون Reply به Origin در صورت وجود) در تلگرام، یا جهش ناگهانی `PERMANENT_FAILURE`/`UNKNOWN`.
5. مصرف CPU پایدار > 90% بدون پیشرفت صف، مصرف حافظه نزدیک `mem_limit` + Swap-out مداوم، OOM Kill، یا Crash Loop کانتینرها.
6. دیسک آزاد < 12% یا رشد غیرعادی WAL/لاگ.

---

## ۲. پیش‌شرط هر تغییر مهم (نقطهٔ بازگشت مشخص)
پیش از شروع هر استقرار زیرساختی (مثل DB-1 به بعد)، موارد زیر در یک پوشهٔ مورخ با مجوز `700` ثبت می‌شوند:

```bash
TS=$(date -u +%Y%m%dT%H%M%SZ)
PREV_SHA=$(git -C /opt/titan rev-parse HEAD)
PREV_IMAGE=$(docker inspect titan-worker-1 --format '{{.Image}}')
BK_DIR="/opt/titan-backups/deploy-${TS}"
install -d -m 700 "$BK_DIR"

# 1) ثبت نسخه‌ها و وضعیت کانتینرها (بدون چاپ env)
printf '%s\n' "$PREV_SHA" > "$BK_DIR/git_sha.txt"
printf '%s\n' "$PREV_IMAGE" > "$BK_DIR/worker_image_id.txt"
docker inspect titan-worker-1 titan-postgres-1 titan-redis-1 > "$BK_DIR/containers.inspect.json"
# فایل .env فقط روی همان سرور کپی می‌شود، هرگز وارد Git نمی‌شود:
install -m 600 /opt/titan/.env "$BK_DIR/env.backup"

# 2) تگ پایدار ایمیج فعلی برای بازگشت بدون نیاز به Build مجدد
docker tag "$PREV_IMAGE" "titan-worker:rollback-${TS}"

# 3) بکاپ کامل Custom Format + تست خوانایی فهرست آرشیو + SHA256
docker exec -u postgres titan-postgres-1 \
  pg_dump -U titan -d titan -Fc -Z6 -f "/tmp/titan-pre-${TS}.dump"
docker cp "titan-postgres-1:/tmp/titan-pre-${TS}.dump" "$BK_DIR/titan.dump"
docker exec -u postgres titan-postgres-1 rm -f "/tmp/titan-pre-${TS}.dump"
pg_restore --list "$BK_DIR/titan.dump" > "$BK_DIR/titan.dump.list"   # یا docker run با همان ایمیج postgres:17-alpine
sha256sum "$BK_DIR/titan.dump" > "$BK_DIR/titan.dump.sha256"
```

- اگر `pg_restore --list` خطا دهد یا فایل خالی باشد، **استقرار شروع نمی‌شود**.
- در صورت کمبود فضای دیسک برای بکاپ، **ابتدا** فقط Build Cache بلااستفاده (`docker builder prune`) بررسی/آزاد می‌شود؛ حذف بکاپ‌های قبلی یا دادهٔ دیتابیس هرگز اقدام اول نیست.

---

## ۳. سناریوهای Rollback به تفکیک لایه

### ۳.۱. بازگشت تغییرات صرفاً مستنداتی در GitHub (بدون اثر روی Production)
```bash
git fetch origin
git revert --no-edit <docs-commit-sha>
git push origin main
```
نیازی به Restart سرور نیست.

### ۳.۲. بازگشت کد Worker (قبل یا بعد از Restart) — بدون تغییر Schema مخرب
تمام Migrationهای جدید باید **Backward-compatible (Expand-only)** باشند تا ایمیج قبلی بتواند روی Schema جدید کار کند:
```bash
cd /opt/titan
BK_DIR=/opt/titan-backups/deploy-<TS>
docker compose stop -t 30 worker            # Graceful shutdown: ثبت CANCELLED برای Jobهای حلقهٔ اصلی
git fetch origin
git checkout --detach "$(cat "$BK_DIR/git_sha.txt")"   # یا بازگشت به main پس از revert در GitHub
docker tag "titan-worker:rollback-<TS>" titan-worker:latest
docker compose up -d --no-deps --no-build worker
```
سپس بررسی سلامت: بالا آمدن Jobها، نبود خطای Migration/Pool، پیشروی `market_candles` و ادامهٔ مانیتورینگ سیگنال‌های `NEW/ACTIVE/TP1_HIT/TP2_HIT`.

> **قانون Git سرور:** اگر `/opt/titan` روی `main` دنبال می‌شود، به‌جای ماندن طولانی‌مدت روی detached HEAD، ابتدا در GitHub یک `git revert` ثبت و Push می‌شود و سپس روی سرور `git pull --ff-only` انجام می‌گیرد تا GitHub و سرور ناسازگار نمانند. تگ ایمیج `rollback-<TS>` برای بازگشت فوری چندثانیه‌ای استفاده می‌شود.

### ۳.۳. بازگشت ایندکس‌ها و تنظیمات PostgreSQL (DB-1)
- **حذف ایندکس اضافه‌شده (بدون قفل نوشتن):**
  `DROP INDEX CONCURRENTLY IF EXISTS <index_name>;` (با `SET lock_timeout = '5s'`).
- **بازگرداندن ایندکس حذف‌شدهٔ زائد:** فقط در صورت افت کارایی مشاهده‌شده، با `CREATE INDEX CONCURRENTLY` از تعریف ذخیره‌شده در `pg_indexes` پیش از تغییر.
- **بازگرداندن تنظیمات PG:** بازگردانی فایل کانفیگ قبلی از `$BK_DIR` به محل Mount کانفیگ و Restart یک‌بارهٔ `postgres` (در صورتی که پارامتر تغییرکرده `postmaster`-level باشد؛ برای پارامترهای `sighup` فقط `SELECT pg_reload_conf();`).
- اگر به هر دلیل `idle_in_transaction_session_timeout` باعث ابطال Job قانونی شد، بلافاصله `ALTER SYSTEM SET idle_in_transaction_session_timeout = '180s'; SELECT pg_reload_conf();` و سپس رفع علت در کد (خارج‌کردن HTTP از تراکنش).

### ۳.۴. بازیابی دیتابیس از بکاپ (فقط در خرابی شدید و با مجوز مالک؛ RPO = زمان آخرین بکاپ/WAL)
- **استفادهٔ معمول غیرمخرب (توصیه‌شده):** بازیابی بکاپ به یک دیتابیس/کانتینر **جداگانه** (`titan_restore`) برای مقایسه یا استخراج ردیف‌های گم‌شده بدون بازنویسی دیتابیس زنده:
  ```bash
  createdb -U titan titan_restore
  pg_restore -U titan -d titan_restore --no-owner --jobs=1 "$BK_DIR/titan.dump"
  ```
- **بازنویسی کامل دیتابیس اصلی از بکاپ** به‌معنای از دست رفتن تمام کندل‌ها/رویدادهای پس از زمان بکاپ است (مگر WAL Archive فعال و PITR پیکربندی شده باشد) و جزو **اقدامات مخرب نیازمند تأیید صریح مالک** است؛ هرگز به‌صورت خودکار انجام نمی‌شود.

### ۳.۵. بازگشت از معماری جدید (WS / Candle Engine / BEST / LAST Monitor) — جلوگیری از دو Writer
1. **WS Feed / Candle Engine (فاز ۲):** تا پیش از Cutover، مسیر جدید فقط در حالت **Shadow** است و هیچ سیگنال یا اعلانی نمی‌سازد؛ خاموش‌کردن Feature Flag (`TITAN_LIVE_FEED_MODE=shadow|off`) کافی است و REST Writer قبلی بدون تغییر ادامه می‌دهد.
2. **BEST / Analysis (فاز ۳):** ابتدا مصرف Taskهای جدید با `lease/fencing` متوقف می‌شود؛ صبر تا اتمام یا ابطال Taskهای `LEASED`؛ سپس فعال‌سازی Writer قبلی. هرگز دو Scheduler هم‌زمان روی یک `selection_window` رتبه‌بندی/ارسال نمی‌کنند (قفل سطح ردیف پنجره + Fencing Token).
3. **Live Trade Monitor LAST (فاز ۴):**
   - **ابتدا** Writer جدید را با Flag + Fencing غیرفعال می‌کنیم تا هیچ ترنزیشن جدیدی صادر نکند.
   - رویدادهای `AMBIGUOUS` یا Gap باز را شناسایی و فهرست می‌کنیم؛ هیچ Replay کور برای دورهٔ بدون پوشش انجام نمی‌شود.
   - **هشدار صریح:** بازگشت به Lifecycle کندل‌محور قبلی به‌معنای **تنزل موقت از معیار LAST Price** (و تشخیص دیرتر TP/SL تا بسته‌شدن کندل) است؛ باید در `DEPLOYMENT_LOG.md` ثبت و به مالک اعلام شود و بازهٔ بررسی نشده به‌عنوان نامطمئن علامت بخورد، نه اینکه با حدس Stop-first/TP-first بسته شود.
4. **Notification Outbox (فاز ۵):** توقف Dispatcher جدید؛ آزادسازی/انقضای Leaseها؛ بررسی دستی پیام‌های وضعیت `UNKNOWN` (که ممکن است تلگرام پذیرفته باشد) **پیش از** بازگرداندن به Retry قدیمی تا پیام تکراری ارسال نشود.

---

## ۴. چک‌لیست سلامت پس از هر Rollback
1. `docker ps` — هر سرویس لازم `Up` و Healthy، `RestartCount` افزایش نیافته باشد.
2. `git -C /opt/titan rev-parse HEAD` و ثبت اختلاف احتمالی با GitHub + برنامهٔ هم‌سوسازی (`revert` + `ff-only`).
3. دیتابیس: `SELECT version_num FROM alembic_version;` و اتصال عادی Pool بدون خطا.
4. تازگی داده: `MAX(open_time)` کندل 1m و 5m در `candle_sync_state`/`market_candles` نسبت به ساعت سرور (`chrony`) پیشروی کند.
5. مانیتورینگ: تعداد سیگنال‌های `NEW/ACTIVE/TP1_HIT/TP2_HIT` و معاملات `OPEN` پیش و پس از Rollback برابر و قابل‌ردیابی باشد؛ هیچ موقعیتی از رجیستری جا نیفتد.
6. Outbox: سن قدیمی‌ترین Intent `PENDING/LEASED` کاهش یابد و صفر ارسال تکراری رخ دهد.
7. منابع: CPU، RAM، Swap-out و فضای آزاد دیسک در محدودهٔ امن؛ ثبت نتیجه در `DEPLOYMENT_LOG.md` و `TEST_RESULTS.md`.
