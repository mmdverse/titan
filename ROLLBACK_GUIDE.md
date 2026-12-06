# ROLLBACK_GUIDE — راهنمای اجرایی بازگشت امن (Rollback) TITAN

> **Historical / point-in-time:** This document includes dated observations and plans, not verified current production state or current code behavior. For current code documentation see [project handbook](docs/PROJECT_HANDBOOK_FA.md).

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
Migration `c8f1a2b3d4e5` (DB-1) کاملاً **Expand-only** است: جدول‌های `candle_sync_state`، `timeframe_sync_state` و `runtime_state` فقط افزوده شده‌اند و ایندکس‌های پیشوند حذف‌شده توسط ایندکس‌های ترکیبی پوشش داده می‌شوند؛ بنابراین ایمیج قبلی روی Schema جدید بدون `downgrade` کار می‌کند.

نقطهٔ بازگشت ثبت‌شدهٔ DB-1 (2026-12-05):
- Commit پیش از DB-1: `464300ced9641e2e792d94aa08c294753f95b9bd`
- تگ ایمیج Rollback روی سرور: `titan-worker:rollback-464300c` (`19c8843bcb43`)
- ایمیج مستقر DB-1: `titan-worker:322463c8c6f4` (`sha256:91ae24c672d5...`)
- کانفیگ‌های پیش از DB-1: `/opt/titan-backups/env.pre_db1_20261205` و `/opt/titan-backups/docker-compose.pre_db1.yml` (`600`)
- بکاپ کامل تست‌شده: `/opt/titan-backups/pre_db1_20261205T050703Z.dump` (+ `.list` ۴۶ جدول داده‌دار و `.sha256` تأییدشده؛ Restore کامل روی PG17 یک‌بارمصرف در ۱۹۸ ثانیه آزمایش شد)

```bash
cd /opt/titan
docker compose stop -t 30 worker            # Graceful shutdown: بدون دو Writer هم‌زمان
# 1) بازگشت فوری ایمیج از طریق پین TITAN_IMAGE_TAG (بدون نیاز به Build):
cp -p /opt/titan/.env /opt/titan-backups/env.rollback_$(date -u +%Y%m%dT%H%M%SZ)
sed -i '/^TITAN_IMAGE_TAG=/d' /opt/titan/.env
echo 'TITAN_IMAGE_TAG=rollback-464300c' >> /opt/titan/.env
chmod 600 /opt/titan/.env

# 2) اگر مقصد بازگشت کد پیش از DB-1 (464300c) است، idle_in_transaction_session_timeout=15000
#    تراکنش‌های طولانی HTTP کد قدیمی را می‌کشد. فلگ -c در command بر ALTER SYSTEM غلبه دارد؛
#    بنابراین یا مقدار idle_in_transaction_session_timeout=15000 را در docker-compose.yml به 0 تغییر دهید
#    و `docker compose up -d postgres` بزنید، یا docker-compose.pre_db1.yml را بازگردانید (همراه §۳.۳).

# 3) هم‌ترازی Git با تاریخچهٔ Fast-Forward (پس از revert در GitHub) یا checkout موقت نسخهٔ قبلی:
git fetch origin
git checkout -B main 464300ced9641e2e792d94aa08c294753f95b9bd   # فقط در صورت بازگشت کامل کد+compose
docker compose config --quiet
docker compose up -d --no-deps worker
```
سپس بررسی سلامت: بالا آمدن Jobها، نبود خطای Migration/Pool، پیشروی `market_candles` و ادامهٔ مانیتورینگ سیگنال‌های `NEW/ACTIVE/TP1_HIT/TP2_HIT`.

> **قانون Git سرور:** برای بازگشت پایدار، در GitHub `git revert` ثبت و Push می‌شود و روی سرور `git pull --ff-only` انجام می‌گیرد؛ تگ `titan-worker:rollback-464300c` مخصوص بازگشت فوری چندثانیه‌ای است. هرگز Commit Push‌شده را `--amend` نکنید.
> **مقاوم‌سازی Migration `c8f1a2b3d4e5`:** این Migration idempotent است (`_ensure_table` + `ON CONFLICT DO NOTHING`) و در صورت برخورد به قفل (`55P03/40P01/40001`) ایندکس نامعتبر (`indisvalid=false`) باقی‌مانده از `CREATE INDEX CONCURRENTLY` را خودکار `DROP INDEX CONCURRENTLY` کرده و تا ۳ بار تلاش مجدد می‌کند.

### ۳.۳. بازگشت ایندکس‌ها و تنظیمات PostgreSQL (DB-1)
- **حذف ایندکس اضافه‌شده (بدون قفل نوشتن):**
  `DROP INDEX CONCURRENTLY IF EXISTS <index_name>;` (با `SET lock_timeout = '5s'`).
- **بازگرداندن ایندکس حذف‌شدهٔ زائد:** فقط در صورت افت کارایی مشاهده‌شده، با `CREATE INDEX CONCURRENTLY` از تعریف ذخیره‌شده در `pg_indexes` پیش از تغییر.
- **بازگرداندن تنظیمات PG (Profile A):** در DB-1 هر ۲۲ پارامتر PG از طریق `command: ["postgres", "-c", ...]` در `docker-compose.yml` اعمال می‌شوند (نه فایل Mount و نه `ALTER SYSTEM`). برای بازگشت کامل به پیش‌فرض‌های قبلی:
  ```bash
  cd /opt/titan
  docker compose stop -t 30 worker
  install -m 600 /opt/titan-backups/docker-compose.pre_db1.yml /opt/titan/docker-compose.yml
  install -m 600 /opt/titan-backups/env.pre_db1_20261205 /opt/titan/.env
  docker compose up -d postgres redis worker
  ```
  (پنجرهٔ ری‌استارت PG در استقرار DB-1 فقط **۷ ثانیه** اندازه‌گیری شد.)
- **تغییر نقطه‌ای `idle_in_transaction_session_timeout`:** چون فلگ خط فرمان `-c` بر `ALTER SYSTEM` اولویت دارد، `ALTER SYSTEM` به‌تنهایی اثر نمی‌کند. برای تغییر فوری، مقدار `-c` متناظر در `docker-compose.yml` (مثلاً `idle_in_transaction_session_timeout=0`) ویرایش و سپس `docker compose up -d postgres` اجرا شود. برای اتصال‌های جدید Worker بدون ری‌استارت PG نیز `server_settings` در `src/titan/db/session.py` این مقدار را روی ۱۵۰۰۰ms تنظیم می‌کند؛ بنابراین رفع علت در کد (خارج‌کردن HTTP از تراکنش، صف اولویت‌دار Toobit، و Backoff کوتاه تلگرام) راه‌حل اصلی است، نه غیرفعال‌کردن دائمی گاردریل.
- **Rollback اختیاری Schema (`alembic downgrade -1`):** روی بکاپ ۳.۳GB در **۸ ثانیه** تست شد؛ اما چون جدول‌های جدید تداخلی با کد قدیمی ندارند، در Rollback عادی نیازی به اجرای آن نیست (اجرا فقط با Worker متوقف).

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

### ۳.۶. بازگشت دروازهٔ تعاملی سیگنال (`d9e1f2a3b4c5`) و مشتق‌سازی محلی `3m/5m` در SMD

الف) **غیرفعال‌سازی نرمِ دکمه‌های تعاملی برای سیگنال‌های جدید (بدون Restart بلند، بدون از دست رفتن پایش جاری):**
```bash
cp -p /opt/titan/.env /opt/titan-backups/env.pre_igate_off_$(date -u +%Y%m%dT%H%M%SZ)
sed -i '/^TITAN_SHORT_TERM_INTERACTIVE_GATE_ENABLED=/d' /opt/titan/.env
echo 'TITAN_SHORT_TERM_INTERACTIVE_GATE_ENABLED=false' >> /opt/titan/.env
chmod 600 /opt/titan/.env
cd /opt/titan && docker compose up -d --no-deps worker
```
سیگنال‌های جدید دوباره با چرخهٔ کلاسیک پایش می‌شوند؛ پیشنهادهای `AWAITING` قبلی حداکثر تا ۱۵ دقیقه توسط `sweep_expired_decisions` حذف می‌شوند و معاملات `ENTERED` کاربران تا پایان (TP3/SL/`TIME_STOP` ۲۴ساعته) همچنان امن پایش می‌شوند.

ب) **غیرفعال‌سازی مشتق‌سازی محلی `3m/5m` از `1m` (بازگشت به دریافت مستقیم HTTP از توبیت):**
```bash
sed -i '/^TITAN_MARKET_DATA_DERIVE_FROM_1M=/d' /opt/titan/.env
echo 'TITAN_MARKET_DATA_DERIVE_FROM_1M=false' >> /opt/titan/.env
cd /opt/titan && docker compose up -d --no-deps worker
```
(توجه: بازگشت به HTTP برای `3m/5m` در لین `PRIORITY_BULK` انجام می‌شود؛ روی ۱ vCPU بار SMD بیشتر می‌شود.)

ج) **بازگشت فوری ایمیج به `83edabe7fc9f` (پیش از دروازهٔ تعاملی و فازبندی Cron):**

*(نسخهٔ جاری Production: `00248a633725` (بازگشت یک‌مرحله‌ای: `cbaa9c8d79ab`). ایمیجهای میانی سالم و نگه‌داشته‌شده روی VPS: `8228be140935`، `4de720597c08`، `afade98308dc`، `83edabe7fc9f`، و بکاپ کامل پیش از دروازه: `/opt/titan-backups/pre_igate_20261205T084658Z.dump`.)*
Migration `d9e1f2a3b4c5` کاملاً Expand-only است (فقط ۲ جدول جدید `short_term_signal_subscriptions` و `short_term_subscription_events` می‌سازد) و ایمیج `83edabe7fc9f` بدون Downgrade روی اسکیمای جدید بالا می‌آید. **هشدار:** ایمیج قدیمی وضعیت `ENTERED` در `short_term_signal_subscriptions` را پایش نمی‌کند؛ بنابراین پیش از بازگشت ایمیج، ابتدا بند (الف) را اجرا کنید و صبر کنید `SELECT count(*) FROM short_term_signal_subscriptions WHERE decision='ENTERED' AND monitor_status IN ('ENTERED','TP1_HIT','TP2_HIT')` صفر شود (یا پایش آن موقعیت‌ها را به مالک اعلام و منتقل کنید).
```bash
cd /opt/titan
docker compose stop -t 30 worker
sed -i '/^TITAN_IMAGE_TAG=/d' /opt/titan/.env
echo 'TITAN_IMAGE_TAG=83edabe7fc9f' >> /opt/titan/.env
docker compose up -d --no-deps worker
```

د) **Downgrade اختیاری اسکیما (`d9e1f2a3b4c5` → `c8f1a2b3d4e5`):**
فقط وقتی که قابلیت تعاملی کاملاً کنار گذاشته شده و هیچ ردیف فعالی در ۲ جدول جدید لازم نیست (حذف این ۲ جدول، تاریخچهٔ تصمیم/قیمت ورود لحظه‌ای هر چت را پاک می‌کند؛ جداول اصلی `short_term_signals` و `telegram_deliveries` دست‌نخورده می‌مانند). روی PG17 یک‌بارمصرف تست شد (`DRIFT_COUNT=0`):
```bash
cd /opt/titan
docker compose stop -t 30 worker
docker compose run --rm --no-deps worker alembic downgrade c8f1a2b3d4e5
docker compose up -d --no-deps worker
```

---

## ۴. چک‌لیست سلامت پس از هر Rollback
1. `docker ps` — هر سرویس لازم `Up` و Healthy، `RestartCount` افزایش نیافته باشد.
2. `git -C /opt/titan rev-parse HEAD` و ثبت اختلاف احتمالی با GitHub + برنامهٔ هم‌سوسازی (`revert` + `ff-only`).
3. دیتابیس: `SELECT version_num FROM alembic_version;` و اتصال عادی Pool بدون خطا.
4. تازگی داده: `MAX(open_time)` کندل 1m و 5m در `candle_sync_state`/`market_candles` نسبت به ساعت سرور (`chrony`) پیشروی کند.
5. مانیتورینگ: تعداد سیگنال‌های `NEW/ACTIVE/TP1_HIT/TP2_HIT` و معاملات `OPEN` پیش و پس از Rollback برابر و قابل‌ردیابی باشد؛ هیچ موقعیتی از رجیستری جا نیفتد.
6. Outbox: سن قدیمی‌ترین Intent `PENDING/LEASED` کاهش یابد و صفر ارسال تکراری رخ دهد.
7. منابع: CPU، RAM، Swap-out و فضای آزاد دیسک در محدودهٔ امن؛ ثبت نتیجه در `DEPLOYMENT_LOG.md` و `TEST_RESULTS.md`.

### وضعیت strategy-fc00c9c
نسخهٔ عملیاتی `strategy-fc00c9c` با base `00248a633725` است؛ سورس checkout `/opt/titan` نسخهٔ ایمیج نیست. برای rollback تغییر کد بدون migration، worker فعلی را متوقف کرده و ایمیج قبلی `titan-worker:00248a633725` را در Compose اجرا کنید، سپس tag مؤثر در env امن را به همان نسخه بازگردانید. پس از آن health، jobها و صف را بررسی کنید؛ restore دیتابیس معمولاً برای rollback کد لازم نیست. هنگام تعویض قفل BEST، دو نسخهٔ قدیم و جدید هم‌زمان فعال نباشند. بکاپ کامل قبلی فقط catalog-check شده و restore آن اثبات نشده است.

### بازگشت از `67d3dd1`
ایمیج قبلی `titan-worker:strategy-fc00c9c` حفظ شده است؛ ابتدا worker جدید متوقف شود، سپس worker با tag قبلی و بدون restart دیتابیس/Redis جایگزین و tag پایدار env اصلاح شود. پس از راه‌اندازی، health، jobها و تازگی بازار بررسی شود. تغییر جدید migration نداشت و در حالت معمول restore دیتابیس لازم نیست.
