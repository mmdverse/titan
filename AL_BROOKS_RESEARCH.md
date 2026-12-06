# Al Brooks — تحقیق و محدودهٔ پیاده‌سازی

مبنای تحقیق و مقایسهٔ ۲۰ استراتژی: [STRATEGY_AUDIT.md](STRATEGY_AUDIT.md)، بخش‌های ۴ تا ۷ و منابع اصلی Brooks. صرفاً منابع عمومی بررسی شده‌اند؛ کتاب‌ها و دورهٔ کامل بررسی نشده‌اند. قواعد این پروژه تقریب مکانیکی قابل آزمایش‌اند، نه نسخهٔ کامل قضاوت صلاحدیدی Brooks.

## مرحلهٔ فعلی: فقط آزمایشی

`src/titan/modules/research/experimental/brooks.py` هیچ مسیر ثبت استراتژی، اعلان، assignment یا Paper ندارد:

- `classify_context`: نسبت جابه‌جایی قیمت بسته‌شدن به مجموع حرکت مطلق در پنجرهٔ مشخص؛ سه حالت BULL/BEAR/RANGE و UNKNOWN برای دادهٔ ناکافی. آستانهٔ ۰٫۴ یک **فرضیه** است، نه احتمال کالیبره‌شده و نه Always In واقعی.
- `detect_breakout`: بسته‌شدن بالاتر/پایین‌تر از حد ثابت پنجرهٔ قبلی؛ بدون فیلتر حجم تا تأثیر آن جداگانه آزموده شود.
- `detect_second_entry`: شمارش سادهٔ pullback، تلاش اول، pullback مجدد و شکست محدودهٔ کندل قبلی در close کندل جاری؛ outside bar مبهم state را reset می‌کند. رویداد H2/L2 بعد از وقوع trigger قابل مشاهده است، نه پیش از آن. این تعریف تنها یکی از تقریب‌های ممکن و کاملاً آزمایشی است.

واژگان و هشدار تفاوت signal bar و entry bar: [واژه‌نامهٔ رسمی](https://www.brookstradingcourse.com/price-action-trading-terms-glossary/) و [stop orders](https://www.brookstradingcourse.com/how-to-trade-manual/stop-orders/). انتخاب فرمول، شرایط توقف و مقایسهٔ ابلیشن نیازمند پژوهش مستقل است. Breakout pullback، failed breakout، trend reversal، wedge، double top/bottom و تشخیص دقیق trading range هنوز در این مرحله پیاده‌سازی نشده‌اند.
