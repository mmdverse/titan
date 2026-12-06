# TITAN — تحلیل و پایش فیوچرز کریپتو

TITAN دادهٔ عمومی Toobit را برای تحلیل بازار فیوچرز، سناریوهای کوتاه‌مدت، هشدار کف تاریخی و Paper Trading به کار می‌گیرد. **سیستم سفارش واقعی ارسال نمی‌کند.** سیگنال یا نتیجهٔ بک‌تست تضمین سود نیست.

## از کجا شروع کنم؟

- [راهنمای فارسی پروژه](docs/PROJECT_HANDBOOK_FA.md) — قابلیت‌ها و محدودیت‌ها
- [وضعیت نسخه و Production](docs/CURRENT_STATUS_FA.md) — آخرین مشاهدهٔ زمان‌دار، نه مانیتور زنده
- [فهرست مستندات](docs/index.md) — راهنماهای فنی، API و گزارش‌ها
- [معماری](docs/architecture.md) · [موتورها و BEST](docs/engines.md) · [داده و retention](docs/data-model.md)
- [عملیات](docs/operations.md) · [استقرار](docs/deployment.md) · [بازگشت](ROLLBACK_GUIDE.md)
- [پژوهش و بک‌تست](docs/research-methodology.md) · [نتایج تست](TEST_RESULTS.md) · [تاریخچهٔ استقرار](DEPLOYMENT_LOG.md)

## وضعیت محصول به زبان ساده

- داده‌های بازار در PostgreSQL مشترک هستند؛ Redis برای محدودسازی نرخ استفاده می‌شود. ATL مستقل از انتخاب سیگنال است و برای تمام قراردادهای واجد شرایط، نه فقط Core 50، طراحی شده است.
- BEST حداکثر سه نامزد را **در مجموع LONG و SHORT** برای هر پنجره انتخاب می‌کند. پیاده‌سازی فعلی تا پایان پنجره صبر می‌کند؛ ارسال آنی و SLA تلگرام هنوز اثبات نشده‌اند.
- Context، H2/L2 و Breakout موجود در `research/experimental` نمونهٔ تحقیقاتی‌اند و به مسیر سیگنال عملیاتی وصل نشده‌اند. بک‌تست فعلی برای اثبات سودآوری یا ارتقای استراتژی کافی نیست.
- موتور قدیمی کف ساختاری بازنشسته شده؛ ATL جایگزین کامل Local/Structural Bottom نیست. WebSocket سراسری با replay و پایش تیک‌به‌تیک اثبات نشده است.
- retention مطابق سیاست فعلی مالک داده‌های قدیمی منتخب را حذف می‌کند؛ این مخزن آرشیو کامل تاریخچه نیست.

## توسعهٔ ایزوله

Python 3.12 یا جدیدتر لازم است:

```bash
python -m venv .venv
source .venv/bin/activate
pip install -e '.[dev]'
pytest -q
ruff check src tests
mypy src
alembic heads
```

برخی تست‌ها به PostgreSQL و Redis **یک‌بارمصرف** نیاز دارند و بدون آن‌ها skip می‌شوند. هرگز URL دیتابیس تولید را به `TITAN_TEST_PG_URL` ندهید: بعضی تست‌ها داده حذف می‌کنند. اطلاعات محرمانه و `.env` را commit یا در لاگ چاپ نکنید.
