> **یادداشت وضعیت:** این ممیزی تصویر تاریخی پیش از تغییر محلی ۶ دسامبر است. تصمیم قطعی فعلی مالک برای BEST حداکثر سه سیگنال در مجموع دو جهت است؛ پرسش‌ها و توصیف سه سیگنال در هر جهت در متن زیر تاریخی‌اند. وضعیت پیاده‌سازی و محدودیت‌های جاری را در `IMPLEMENTATION_PROGRESS.md` و `NEW_ARCHITECTURE.md` ببینید.

# گزارش تحقیق، ممیزی و طراحی موتور استراتژی TITAN با الهام از Al Brooks

**تاریخ:** ۶ دسامبر ۲۰۲۶ | **مبنای کد:** `e555eec`، شاخه `main` | **نوع مأموریت:** تحقیق و طراحی؛ بدون تغییر کد، migration، داده، سرور یا تنظیمات تولید.

## ۱. خلاصهٔ مدیریتی و محدودهٔ شواهد

TITAN دو مسیر مستقل تولید تحلیل دارد: (۱) موتور سناریوی کوتاه‌مدت عملیاتی که بدون ارتقای تحقیقاتی سناریو می‌سازد و (۲) مسیر استراتژی‌های ثبت‌شده، تحقیق، validation، assignment و Paper. این دو را نباید هم‌معنا فرض کرد. در رجیستری فعلی **۲۰ استراتژی** و در موتور کوتاه‌مدت **۳ setup** وجود دارد. Camac یکی از ۲۰ مورد و research-only است.

**نتیجه:** پیشنهاد، بازنویسی کامل یا حذف فوری نیست؛ تقویت زیرساخت causal، هزینه و اعتبارسنجی، سپس آزمایش محدود Context و دو خانوادهٔ اولویت‌دار H2/L2 و شکست/شکست ناموفق در کنار baseline است. هیچ فرضیهٔ Brooks یا استراتژی موجود در این مأموریت برای PAPER یا تولید تأیید نشده است. Short-term فعلی از قبل از دروازهٔ پژوهشی مستقل است؛ تغییر آن نیازمند طراحی، مهاجرت رفتاری و مجوز جداست.

**شواهد این بررسی:** خواندن کد اصلی و تست‌های مرتبط، مرور گزارش discovery، مستندات رسمی عمومی Brooks و Toobit و منابع آماری. `53 passed` در تست‌های هدفمند محلی؛ یک سناریوی باگ validation نیز جداگانه بازتولید شد. هیچ بک‌تست جدیدی روی دادهٔ واقعی، مطالعهٔ تولید یا تأیید عملکرد مالی انجام نشده است. متون کامل کتاب‌های پولی و کل دورهٔ آموزشی Brooks در دسترس یا بررسی نشده‌اند؛ این گزارش بر مبنای منابع عمومی قابل مشاهده است و ادعای تبدیل کامل قضاوت انسانی Brooks به کد ندارد. اعداد تجربی نقل‌شده توسط Brooks به Toobit/کریپتو تعمیم داده نمی‌شوند.

**ابهام مهم محصول:** مشخصات جدید برای موتور مستقل کف، علاوه بر ATL، شامل local/structural bottom و حساسیت است؛ موتور ساختاری `floors` قبلاً در `b998be7` بازنشسته شد و اکنون وجود ندارد. ATL موجود را با آن اشتباه نگیریم. پیشنهاد بازگرداندن تدریجی قابلیت مستقل، تصمیم جدید محصول است، نه ادعای موجود بودن آن.

## ۲. معماری فعلی و خط سیر سیگنال

`Toobit REST → universe/classification → market_candles/ticker/derivatives →` دو مسیر:

1. **Short-term:** `short_term/service.py` قراردادهای فعال crypto perpetual را به ترتیب حجم تا سقف تنظیمی انتخاب می‌کند؛ ticker، spread و حجم در صورت وجود بررسی می‌شوند؛ کندل بسته، کیفیت و تازگی بررسی می‌شود؛ از `engine.py` تا یک setup برتر در هر جهت/تایم‌فریم می‌آید؛ فیلتر امتیاز و R/R، رفع تضاد، cooldown و dedup سپس صف انتخاب پنج‌دقیقه‌ای، guard ارسال و در صورت فعال بودن، گیت تعاملی هر چت و Telegram اجرا می‌شوند. پیش‌فرض‌های کد: `min_score=68`, `min_rr=1.5`, `cooldown=30m`, `max_spread=30bps`, حداقل حجم روزانه 100,000 و سقف ۲۵ سیگنال در scan؛ وضعیت واقعی سرور بررسی نشده است. شرط نبودن دادهٔ ticker/spread در تمام موارد الزاماً به رد منجر نمی‌شود؛ باید سیاست دادهٔ ناقص صریح آزمایش شود.
2. **Research/assignment:** `strategies/` → `research/backtest.py`, `validation.py`, `lab.py` → `strategy_engine/engine.py` فقط برای assignment در مراحل PAPER_TRADING/PRODUCTION با بررسی وضعیت تعریف → `paper/engine.py`, `risk/manager.py`. برچسب PRODUCTION در این مسیر به معنی مجوز سفارش واقعی نیست؛ این build order router ندارد. در `scan_assignment` ویژگی/رژیم روی کندل بستهٔ ماقبل آخر محاسبه می‌شود و آخرین کندل بسته برای زمان/بازار مرجع به کار می‌رود؛ فرض ورود همان کندل از بک‌تست را نمی‌توان بدون مدل latency به سیگنال زنده تعمیم داد.

ATL و پایش بازار از دادهٔ مشترک استفاده می‌کنند اما مستقل از تصمیم خرید/فروش‌اند. Worker با APScheduler و قفل DB و Redis limiter کار می‌کند. رقابت CPU بین jobهای متفاوت همچنان ممکن است.

### ۲.۱. انتخاب BEST فعلی، نه BEST مورد فرض

`short_term/selection.py:rank_window`: پنجرهٔ UTC پنج‌دقیقه‌ای، **حداکثر سه نامزد برای هر جهت**، یک مورد برای هر قرارداد/جهت؛ ترتیب با score نزولی، سپس data-quality، زمان کشف و شناسه. رزرو ارسال نیز حداکثر سه تلاش در پنجرهٔ لغزان پنج‌دقیقه‌ای هر جهت دارد. guard پیش از ارسال ممکن است نامزد را defer یا invalidate کند. score یک رتبهٔ heuristic است نه احتمال سود. این با عبارت جدید «بهترین فرصت معتبر» ممکن است متفاوت باشد؛ یک سیگنال کل، یک سیگنال در هر جهت، یا top-3 هر جهت تصمیم مالک است. تغییر cadence پنج دقیقه‌ای نیز تصمیم مجزاست.

### ۲.۲. منطق سه setup عملیاتی

در `short_term/engine.py` حداقل ۲۱۰ کندل، EMA9/21/50/200، RSI14، ATR14، ADX/DI، MACD و حجم نسبی استفاده می‌شود. LONG/SHORT قرینه‌اند:
- **TREND_PULLBACK:** EMA21 بالاتر/پایین‌تر EMA50، ADX حداقل ۱۵؛ تماس ۳ کندل قبلی با EMA21/50 و کندل جهت‌دار با بسته‌شدن بالا/پایین محدوده و عبور EMA9. فرضیهٔ بازار رونددار؛ در روند نامنظم/رنج whipsaw.
- **BREAKOUT:** بسته‌شدن فراتر از بیشینه/کمینهٔ ۲۰ کندل قبلی و حجم فعلی ≥۱٫۲ برابر میانگین ۲۰ کندل قبلی. فرضیهٔ expansion؛ false breakout و هزینهٔ ورود دیرهنگام محتمل.
- **MOMENTUM:** چینش EMA9/21، قیمت نسبت EMA21، علامت MACD histogram و RSI در محدودهٔ ۵۲–۷۲ برای long یا ۲۸–۴۸ برای short. فرضیهٔ حرکت ادامه‌دار؛ با trend pullback و breakout هم‌بستگی زیاد دارد.

امتیازهای فعلی: trend تا ۲۵، momentum تا ۲۰، structure تا ۲۵، volume تا ۱۵، volatility تا ۱۰ و HTF تا ۱۰؛ جمع در ۱۰۰ سقف می‌شود، پس بخشی از تمایزها از بین می‌روند. تضاد شدید HTF با `directional_bias < -0.35` رد می‌شود. این وزن‌ها از کدند نه برآورد آماری. حدضرر ساختاری از حد ۱۰ کندل اخیر ±۰٫۲۵ ATR ساخته و فاصله به ۱ تا ۲٫۵ ATR محدود می‌شود؛ سقف درصدی وابسته به TF. هدف‌های ۱R، ۲R، ۳R و ناحیهٔ ورود ±۰٫۰۸ ATR هستند؛ مقدار ثابت `risk_reward=2.0` است، نه نسبت تحقق‌یافتهٔ وزن‌دار پس از هزینه. برش stop به ۲٫۵ ATR گاهی stop را داخل سطح ساختاری می‌گذارد؛ باید به‌صورت فرضیهٔ ریسک ارزیابی شود. زمان انقضای سناریو ۲۴ ساعت است؛ جزئیات گیت تعاملی و ثبت قیمت ورود با مسیر تحقیق یکسان نیست.

## ۳. اندیکاتورها، ساختار و فیلترها

- **RSI14:** در short-term محدوده و شیب امتیاز momentum می‌دهند؛ در familyها هم فیلتر یا محرک mean-reversion است. اشباع RSI به‌تنهایی دلیل برگشت نیست.
- **MACD 12/26/9:** histogram و شیب در امتیاز کوتاه‌مدت؛ `momentum_macd` کراس صفر histogram + بازهٔ RSI است. خط و signal به هم وابسته‌اند و نباید مستقل دو تأیید شمرده شوند.
- **EMA200:** در short-term قرار گرفتن قیمت در سمت جهت ۵ امتیاز دارد و شرط مطلق همهٔ setupها نیست؛ در `trend_following` و `trend_pullback` هم‌راستایی EMAها شرط مستقیم است. تأخیر و هم‌خطی با EMAهای دیگر خطرند.
- **حجم:** short-term حجم کندل جاری را بر میانگین ۲۰ کندل *قبلی* تقسیم می‌کند. `families._common` از `relative_volume` محاسبه‌شده توسط تابع عمومی استفاده می‌کند؛ آستانه‌ها را بدون تطبیق فرمول پایه یکسان فرض نکنید. OBV و delta تخمینی به قیمت/حجم وابسته‌اند. تک‌صرافی بودن حجم مانع تعمیم است.
- **Divergence:** `confirmed_pivots(left=3,right=3)` pivot را پس از ۳ کندل تأیید منتشر می‌کند؛ واگرایی از RSI در محل pivot قیمت نمونه می‌گیرد. برخلاف docstring تابع، کد وجود pivot مستقل oscillator را تأیید نمی‌کند؛ پس باید آن را «واگرایی RSI نمونه‌برداری‌شده در pivot قیمت» نامید. در تأیید واقعی و قطعی ورود مراقب تأخیر و اختلاف تعریف باشید.
- **MTF:** `timeframe_bias` امتیاز EMA20/50/200 و RSI دارد؛ وزن‌های ترکیبی 1d=.35، 4h=.30، 1h=.20، 15m=.10، 5m=.05 فقط برای فریم‌های در دسترس بازنرمال می‌شوند؛ 30m در این ترکیب وزن ندارد. short-term فقط فریم‌های بالاتر از TF هدف را به آن می‌دهد. نبود HTF به bias صفر تبدیل می‌شود؛ لازم است UNKNOWN با NEUTRAL اشتباه نشود. در discovery، `attach_higher_timeframe_bias` زمان بسته‌شدن 1h را رعایت و دادهٔ بیش از ۲ ساعت قدیمی را حذف می‌کند؛ دو family مربوطه به ستون `htf_bias` وابسته‌اند. مسیر assignment عمومی این ستون را به‌طور آشکار به frame اضافه نمی‌کند؛ احتمال عدم تولید سیگنال آن دو نیازمند تست یکپارچه است، نه ادعای رفع‌شده.
- **رژیم فعلی:** `intelligence/regime.py` داده با کیفیت زیر ۹۵ یا تاریخچه ناکافی را UNCERTAIN می‌کند؛ breakout با حد ۲۰ کندل و حجم ≥۱٫۲ پیش از reversal/divergence، سپس ADX و امتیاز EMA/ساختار در تصمیم می‌آیند. خروجی confidence عدد heuristic است نه probability کالیبره. `compatible_regimes` فراداده است؛ در `scan_assignment` صرف وجود آن اثبات فیلتر اجرایی خودکار نیست.
- **اندیکاتورهای دیگر موجود:** SMA، RMA، Stoch RSI، ROC، CCI، Williams %R، ADX/DI، SuperTrend، ATR، Bollinger، Keltner، historical volatility، VWAP، volume profile، pivot و الگوهای کندلی. وجود تابع به معنی استفادهٔ همه در سیگنال زنده یا اثبات ارزش افزوده نیست.

## ۴. فهرست کامل استراتژی‌ها و مقایسهٔ فرضیه‌ها

در جدول، «کاربرد» فقط فرضیهٔ رژیم مناسب، نه عملکرد اثبات‌شده است. برای خانواده‌های `families.py` خروجی عمومی پس از شرط ورود با stop پیش‌فرض ۱٫۸ ATR و هدف‌های ۱/۲/۳R است؛ خروج واقعی را بک‌تست/Paper کنترل می‌کند. در جدول L/S سمت قرینه است، مگر ذکر خلاف. «شواهد» برای **تمام ردیف‌ها**: هیچ شواهد تأییدی کافی برای edge روی Toobit در این مأموریت موجود نیست؛ گزارش ۱۹ خانواده اکتشافی بود و Camac در آن ۱۹گانه نیست. KEEP یعنی حفظ baseline/کد، نه تأیید سودآوری. تصمیم‌ها پیشنهادی‌اند، نه تغییر اجرایی.

| استراتژی فعلی | منطق ورود خلاصه؛ کاربرد فرضی و ضعف/هم‌پوشانی | شباهت Brooks / تصمیم پژوهشی |
|---|---|---|
| `trend_pullback` | EMA20>50>200، تماس قبلی EMA20، بازپس‌گیری، RSI45–68، کندل صعودی، ADX≥20؛ قرینه short. stop=1.5ATR، TP=1/2/3R؛ رونددار؛ overlap با hybrid و ST pullback. | H1/H2 continuation؛ **COMBINE** مشروط: شمردن دومین تلاش در برابر baseline و ابلیشن EMA/RSI. |
| `donchian_breakout` | close فراتر کانال قبلی ۲۰ و حجم ≥۱٫۵ میانگین؛ stop=2ATR، TP=1.5/2.5/4R؛ روند/expansion؛ حساس به تأخیر و شکست جعلی. | Breakout؛ **IMPROVE** با کیفیت شکست و follow-through مقایسهٔ مستقل و هزینه یکسان. |
| `rsi_mean_reversion` | بسته قبلی بیرون Bollinger، فعلی داخل، RSI≤25 یا ≥75، کندل برگشتی، ADX≤22؛ stop=1.2ATR، TP=1/1.8/2.5R. رنج فرضی؛ ریسک ادامه روند. | برگشت لبهٔ range؛ **COMBINE** با موقعیت لبه/ساختار، ablation RSI. |
| `trend_following` | ترتیب EMA20/50/200 + شکست حد ۱۲ کندل + ADX≥20؛ روند؛ مشابه Donchian و ST breakout. | روند/شکست؛ **KEEP** baseline و تست ارزش افزودهٔ ADX/EMA. |
| `momentum_macd` | تغییر علامت histogram همراه RSI 50–72 یا 28–50؛ مومنتوم؛ lag و false-cross در رنج. | trend continuation؛ **IMPROVE** با context، مقایسهٔ MACD on/off. |
| `zscore_mean_reversion` | zscore باند کمتر از −1.8 یا بیشتر +1.8، کندل برگشتی و ADX<25؛ رنج؛ هم‌پوشانی RSI/Bollinger. | range reversal؛ **COMBINE** فقط اگر conditional incremental return بعد هزینه بهبود یابد. |
| `range_breakout_volume` | close فراتر حد ۱۲ کندل و حجم نسبی ≥۱٫۳؛ breakout؛ هم‌پوشانی Donchian. | Breakout؛ **KEEP** کنترل مشترک و مقایسهٔ عادلانهٔ ۱۲/۲۰ دوره. |
| `breakout_pullback` | شکست ۲۰ کندل در پنج کندل گذشته، retest حد محاسبه‌شدهٔ جاری و close/بدنهٔ جهت‌دار؛ false retest و حرکت سطح مرجع. | Breakout Pullback؛ **IMPROVE** با ثبت سطح frozen در لحظهٔ شکست و آزمون مقایسه. |
| `price_action_reversal` | wick حداقل دو برابر body + موقعیت بسته‌شدن ≥۰٫۶۵/≤۰٫۳۵ یا engulfing ساده، نزدیک extreme ۲۰ کندلی (۱٪)؛ countertrend و overlap. | signal bar در edge؛ **COMBINE** با ساختار، نه صدور از یک کندل. |
| `market_structure_shift` | pivot 3/3 تأییدشده؛ higher-low/lower-high همان بار، سمت EMA20 و عبور close از swing مقابل؛ ساختار؛ تأخیر confirmation و سیگنال کم. | reversal/structure؛ **IMPROVE** با تست تأخیر و دادهٔ causal. |
| `rsi_divergence` | regular یا hidden RSI با pivot قیمت 3/3؛ ۱٫۸ ATR؛ برگشت/ادامه به نوع واگرایی؛ در کد هر دو نوع در یک خانواده تجمیع‌اند. | خستگی/second entry؛ **COMBINE** در آزمایش جداگانه regular/hidden، نه تأیید الزامی. |
| `volume_expansion` | حجم ≥۱٫۸، OBV بالاتر از پنج کندل قبل و close>EMA20، یا سمت مخالف؛ OBV تغییر نکرده نیز برای short `not obv_rising` است؛ حساس به نویز. | breakout strength؛ **IMPROVE** با تفکیک مساوی و کنترل افزایشی. |
| `order_flow_imbalance_proxy` | حجم وزن‌دار به موقعیت close در پنج کندل، imbalance ±۰٫۲۵ و قیمت در سمت rolling VWAP؛ research-only؛ order flow واقعی نیست. | فشار کندل؛ **KEEP** پژوهشی؛ حذف/جایگزینی تنها با شواهد و دادهٔ واقعی. |
| `taker_flow_momentum` | imbalance پنج کندل از `2*taker_buy-volume` ≥±۰٫۱۵، سمت EMA20 و VWAP20 و HTF bias ±۱؛ momentum؛ نیاز به هم‌ترازی. | follow-through؛ **IMPROVE** با اعتبارسنجی دسترسی داده و ablation، نه inference از دفتر سفارش. |
| `sweep_reclaim_taker_flow` | عبور wick از حد ۲۰ و close بازگشتی + imbalance ±۰٫۱۵ + حجم≥۱٫۳ و HTF ±۱؛ trap فرضی؛ پوشش و تأخیر داده مهم. | Failed Breakout؛ **COMBINE** با سطح frozen و کنترل هم‌پوشانی proxy. |
| `vwap_reclaim` | کراس close از VWAP لغزان ۲۰ کندل همراه RSI>50 یا <50؛ نه session/anchored VWAP؛ حساس به cross چرخشی. | reclaim/context؛ **KEEP** کنترل و مقایسهٔ rolling با نسخهٔ causal مشخص. |
| `volatility_compression` | bandwidth کندل قبل ≤۱٫۰۵ برابر کمینه ۵۰ کندل و خروج از باند فعلی با حجم ≥۱٫۲؛ squeeze expansion؛ هزینه و سیگنال کم. | breakout mode؛ **COMBINE** با محدوده/ساختار و مقایسهٔ بدون فیلتر. |
| `hybrid_confluence` | EMA20/50 هم‌جهت، close سمت EMA20، تماس قبلی، RSI 48–68 یا 32–52، حجم ≥۱٫۱؛ overlap زیاد و تأییدهای وابسته. | H2/continuation؛ **IMPROVE** از طریق ablation و جلوگیری از شمارش تکراری. |
| `futures_liquidation_proxy` | sweep حد ۲۰، reclaim، wick≥۲body و حجم≥۱٫۸؛ research-only؛ **دادهٔ liquidation واقعی نیست**. | Failed Breakout/trap؛ **KEEP** صرفاً کنترل پژوهشی، هرگونه ادعای liquidation ممنوع. |
| `camac_public_adapter` | تغییر جهت **حداقل یکی** از دو SuperTrend با ATR طول ۲/۳ و Chandelier طول ۱ و ضریب ۱٫۸؛ بر اساس Pine عمومی SqGF2R95، stop جداگانه ۲ATR و هدف ۱/۲/۳R؛ `research_only=True`. چند مؤلفه می‌توانند هم‌زمان فعال شوند و امتیاز ۰٫۵+۰٫۱۵ به ازای مؤلفه است. | تغییر جهت/تلاش reversal؛ **KEEP** مستقل و تحقیق روی whipsaw/هم‌پوشانی؛ مقایسهٔ نسخه‌به‌نسخه با Pine و شرط licensing/سورس؛ نه بازنویسی و نه ادعای برابری با نسخه‌های خصوصی. |

**خروج واقعی:** `SignalIntent.invalidation` رشتهٔ توصیفی است و نباید بدون شواهد فرض کرد هر مورد مانند شکست EMA یا سیگنال مخالف در بک‌تست به خروج اجرایی تبدیل می‌شود. بک‌تست از SL، TP پله‌ای، پایان داده و اختیاری max holding استفاده می‌کند؛ TP1 پیش‌فرض stop را به breakeven انتقال می‌دهد. Paper مسیر مستقل خود را دارد. برای هر تغییر باید parity میان signal، backtest و paper تست شود.

## ۵. تحقیق Brooks: اصول و ترجمهٔ علّی

در منابع اصلی، setup صرفاً الگوی کندلی نیست؛ context، قدرت نسبی خریدار/فروشنده، سطوح، کانال، موقعیت در محدوده، کیفیت signal bar و follow-through بررسی می‌شوند [1](https://www.brookstradingcourse.com/price-action-trading-terms-glossary/) [2](https://www.brookstradingcourse.com/price-action/10-best-price-action-trading-patterns/) [3](https://www.brookstradingcourse.com/trading-strategies/5-steps-to-finding-todays-trades/). ابزار مکانیکی زیر **تقریب پیشنهادی** است و نه تعریف یگانه یا مدلی اثبات‌شده از همهٔ قضاوت‌های Brooks.

| خانواده | ایدهٔ زمینه‌محور | تقریب causal پیشنهادی و خطر |
|---|---|---|
| H1/H2، L1/L2 | اولین/دومین تلاش برگشت از pullback در جهت leg؛ بار سیگنال لزوماً فعال نمی‌شود. | state machine با جهت leg تثبیت‌شده، pullback، تلاش اول، pullback مجدد، کاندید دوم، شکست high/low سیگنال پس از بسته‌شدن. reset، inside/outside و برابری قیمت صریح و تست‌شده باشند. شمارش ذهنی ذاتاً مبهم است [4](https://www.brookstradingcourse.com/support-forum/programming-automation/seeking-h1-h2-l1-l2-indicator-for-tradestation-or-thinkorswim/). |
| Breakout | عبور از سطح مهم و قدرت کندل و ادامه؛ شکست لزوماً موفق نیست. | ثبت سطح از قبل، close خارج، نسبت بدنه/ATR، موقعیت close، فاصله تا سطح و بررسی follow-through فقط پس از وقوع آن؛ انتظار برای آن تأخیر دارد. |
| Breakout Pullback | پس از شکست، بازآزمایی و تلاش ازسرگیری؛ نه بازنویسی گذشته. | level و زمان شکست frozen؛ retest طی تعداد کندل از پیش مشخص و سپس signal bar با expiry. |
| Failed Breakout / trap | عبور از سطح و بازگشت به محدوده/شکست تداوم در context مناسب. | ابتدا ثبت breach سپس reclaim بسته‌شده و invalidation مشخص؛ هویت معامله‌گران گرفتار واقعاً قابل مشاهده نیست، «trap» برچسب استنباطی است. |
| Major Trend Reversal | روند، شکست کانال، تلاش ادامه، سپس حرکت مخالف؛ ممکن است فقط pullback باشد [2](https://www.brookstradingcourse.com/price-action/10-best-price-action-trading-patterns/). | pivotهای تأییدشده، تغییر ساختار و retest بدون آینده‌نگری؛ خروجی candidate، نه اعلام قطعی روند. |
| Wedge | چند push در کانال؛ الزاماً مثلث همگرا نیست و ممکن است ادامه‌ای یا برگشتی باشد [2](https://www.brookstradingcourse.com/price-action/10-best-price-action-trading-patterns/). | سه push تأییدشده با قواعد فاصله/مدت/نسبت ATR، ذخیرهٔ origin و confirmation؛ ابتدا فقط پژوهش، چون تعریف leg ذهنی است. |
| Double Top/Bottom | دو آزمون تقریباً هم‌سطح، اغلب به‌همراه الگوی دیگر، با context. | دو pivot علّی با tolerance بر حسب tick/ATR، neckline از دادهٔ موجود، trigger بعد از تأیید؛ هم‌پوشانی با wedge و H2 را یکی کنید. |
| Trading Range | هم‌پوشانی، بازگشت‌های متعدد، فشار دوطرفه؛ لبه با مرکز متفاوت است. | width/ATR، overlap، بازدید لبه و شکست‌های ناموفق در پنجرهٔ گذشته؛ حالت UNKNOWN و هزینهٔ spread در رنج تنگ. |

**Always In:** در متد Brooks ارزیابی جهت غالب فرضی است، نه الزام به داشتن موقعیت [1](https://www.brookstradingcourse.com/price-action-trading-terms-glossary/). پروکسی پیشنهادی فقط بر اساس شکست و ساختار موجود و با حالت `LONG/SHORT/UNKNOWN` و hysteresis؛ هرگز ادعا نکنیم AIL واقعی یا calibrated است. **Micro-channel:** تعداد کندل‌های متوالی بدون شکست low قبلی در صعود یا high قبلی در نزول، با قرارداد برابر بودن قیمت و missing bars روشن؛ بار قوی و طولانی ممکن است خطر معاملهٔ خلاف روند را زیاد کند اما حکم قطعی نیست. **Signal bar/entry bar:** signal پس از close مشخص است، entry فقط پس از touch/fill؛ هیچ لحظه‌ای از high/low آینده برای ادعای ورود در open استفاده نشود. Brooks از stop-entry بالای/پایین signal bar سخن می‌گوید [5](https://www.brookstradingcourse.com/how-to-trade-manual/stop-orders/)، در حالی که بک‌تست فعلی open کندل بعد را پر می‌کند؛ این دو **سناریوی متفاوت** هستند.

## ۶. معماری پیشنهادی حداقلی و عدم دوباره‌کاری

```text
Point-in-time snapshots + data quality
   → Shared Feature/Structure Service (indicators, swings, body/wick)
   → Context/Regime [trend, range, breakout-mode, unknown] + MTF as-of
   → Candidate families chosen by context (baseline + Brooks proxies)
   → canonical candidate/event identity + dedup/conflict grouping
   → entry timing + execution feasibility + risk
   → frozen, validated ranking/BEST or NO_TRADE
   → existing short-term selection/outbox → Telegram

Shared Feature/Structure Service → independent bottom/ATL detector → separate alerts
Offline snapshots → research/backtest/validation → gated artifacts → shadow → approval
```

نام‌های ده‌گانهٔ خواسته‌شده **مرز منطقی‌اند نه الزام ده process یا ده جدول**:

1. **Market Structure:** pivotهای فعلی با origin، confirmation و کیفیت؛ سطح‌ها از پیش در دسترس، expiration و شکست ثبت شود. هدف: context مشترک و حذف محاسبات تکراری.
2. **Trend Detector:** امتداد ساختار و slope/ATR، تراکم بدنه و micro-channel؛ خروجی جهت و confidence خام، UNKNOWN. مزیت: تمایز روند واقعی از صرف چینش EMA.
3. **Range Detector:** overlap نسبی، جابه‌جایی خالص/ATR، مرزهای علّی، پهنا و موقعیت نسبی [0,1]؛ لبه/مرکز. هیچ عدد ثابت بدون pre-registration؛ هدف پرهیز از continuation وسط رنج.
4. **Price Action Engine:** بدنه `abs(C-O)/(H-L)`، موقعیت close `(C-L)/(H-L)` و سایه‌های بالا/پایین نسبت به دامنه، دامنه/ATR؛ دامنه صفر/missing به UNKNOWN، نه تقسیم مصنوعی. مزیت: توصیف مشترک، نه سیگنال مستقل.
5. **Setup Detector:** ماشین حالت هر خانواده با version، سطح و زمان ایجاد/تأیید، expiry و invalidation؛ ابتدا H2/L2 و breakout/failed breakout؛ wedge و MTR پس از صحت برچسب‌گذاری. مزیت: آزمایش قطعه‌ای و ردیابی.
6. **Indicator Confirmation:** RSI/MACD/EMA/volume/divergence به‌صورت feature و ablation اختیاری؛ هیچ اندیکاتوری صرفاً با عنوان محبوب الزام نمی‌شود. هم‌بستگی محاسبه و دوباره‌شماری کاهش یابد.
7. **MTF Context:** join آخرین snapshot *بسته‌شده و در دسترس* هر 30m/1h/4h/1d در `decision_time`، age/quality مشخص، وزن 30m صریح و missing=UNKNOWN. محاسبهٔ cache فقط هنگام close HTF؛ LTF منتظر کندل در حال شکل‌گیری HTF نمی‌ماند.
8. **Entry Timing:** تصمیم در close+latency؛ مدل A: next-bar market/open فقط در latency فرض‌شده و بدون استفاده از اطلاعات آینده؛ مدل B: stop بالای high/پایین low + tick با trigger و expiry؛ عدم fill ثبت شود؛ gap با open بدتر، collision ambiguous. این‌ها دو فرضیه جداگانه‌اند.
9. **Risk:** فیلتر با stop سمت درست، tick/step، max exposure، leverage، spread، فاصلهٔ liquidation و هزینه؛ اندازه با Decimal/متادیتای نسخه‌دار. نه صرافی واقعی نه سفارش واقعی.
10. **Scoring/Selection:** baseline فعلی حفظ، ranking تجربی فقط از train و calibration در validation؛ تخمین expectancy پس از هزینه و عدم‌قطعیت، نرخ fill/latency/کیفیت و ریسک هم‌بستگی. در دادهٔ ناکافی NO_TRADE یا baseline با برچسب غیرکالیبره؛ نه probability ساختگی.

## ۷. قوانین ترکیب، انتخاب و زمان

- ابتدا quality/coverage و context؛ در روند فرضیه continuation، در لبهٔ range فرضیه mean reversion، در breakout-mode شکست و شکست ناموفق؛ unknown یعنی پرهیز یا مسیر کنترل‌شده. routing باید با مدل «بدون routing» مقایسه شود تا افت opportunity count دیده شود.
- به‌جای جمع‌کردن نام‌ها، رویدادهایی که روی یک حرکت/سطح هستند را در یک canonical opportunity خوشه‌بندی کنید: مثلاً H2 + double bottom + divergence یک فرصت با ویژگی‌های متعدد، نه سه رأی مستقل. برای اختلاف جهت، یا NO_TRADE یا سیاست از پیش ثبت‌شده؛ هیچ تغییر فعلی بدون تأیید.
- برای هر ترکیب ۴ بازو: baseline، Brooks-only، baseline + Brooks و baseline + فیلتر تصادفی/ساده با نرخ پذیرش مشابه. سپس حذف تک‌تک RSI، divergence، EMA200 و volume و مقایسهٔ paired after-cost؛ برتری خام ناشی از کاهش تعداد معامله را از edge واقعی جدا کنید.
- BEST پیشنهادی: واجد شرایط بودن → حذف تکراری → برآورد lower confidence bound از expectancy خالص در bucketهای دارای نمونه کافی یا abstain → مرتب‌سازی پایدار → guard قیمت زنده پس از latency → ثبت چرایی و نامزدهای ردشده. پیش از دادهٔ کافی، فقط سایه و مقایسه با ranking فعلی؛ confidence bound به دلیل correlation با block bootstrap و صرفاً با مفروضات گزارش شود. Top-1 سراسری/Top-1 هر جهت/Top-3 هر جهت و برخورد با بهترین نامزد invalidated از مالک سؤال شود.

## ۸. ممیزی بک‌تست، اشکالات و اختلاف با اجرای واقعی

در `research/backtest.py` بک‌تست event-driven در سطح کندل است: signal در close، pending ورود با open کندل بعد؛ funding، taker fee و slippage فرضی، SL-first در برخورد هم‌زمان، TP پله‌ای و stop breakeven پس از TP1، max holding اختیاری و خروج پایان داده. این پایه مفید است اما برای پذیرش مأموریت کافی نیست:

1. **نگاه به آینده در مدل اجرا:** sizing و slippage در open از `bar.quote_volume`/`bar.volume` کل همان کندل استفاده می‌کنند؛ این مقدار در open دانسته نیست. روی خروج درون کندل نیز حجم کامل همان کندل می‌تواند بعد از زمان خروج باشد. این یک خطر قطعی در طراحی محاسبات است، نه صرفاً نگرانی نظری؛ برای مدلی که از این حجم برای fill در open استفاده کند، اطلاعات آینده وارد sizing/impact شده است. از حجم lagged یا دادهٔ trade/book تا لحظهٔ fill و آزمایش حساسیت استفاده شود.
2. **Funding/ordering:** funding قبل از ارزیابی stop/target برای تمام رویدادهای داخل کندل محاسبه می‌شود؛ اگر پوزیشن پیش از settlement بسته شده باشد، OHLC ترتیب را مشخص نمی‌کند. از close همان کندل به‌عنوان notional استفاده می‌شود، نه mark لحظهٔ settlement. `ACTUAL_REQUIRED` فقط دست‌کم یک رویداد در بازه را بررسی می‌کند، نه کامل بودن همهٔ settlementها. تاریخچه، mark و ترتیب باید بازبینی شود؛ Toobit interval متفاوت ۱/۲/۴/۸ ساعته و mark price را توضیح می‌دهد [6](https://www.toobit.com/en-US/support/how-funding-fees-are-calculated-in-futures-trading).
3. **Liquidation:** فرمول ثابت maintenance ۰٫۵٪ و isolated تخمینی فقط قبل از ورود stop را نسبت به liquidation مقایسه می‌کند؛ شبیه‌ساز liquidation واقعی mark-price و tierها یا gap از stop به liquidation ندارد. cross margin نیز مدل نشده. اطلاعات Toobit از mark و margin ratio استفاده می‌کند [7](https://support.toobit.com/hc/en-us/articles/14253344654105-Liquidation-Introduction-of-Perpetual-Contract).
4. **مدل پرشدن:** فعلاً ورود open است نه stop-trigger؛ spread و عمق تاریخی صریح/queue و latency عملیاتی مدل نشده‌اند. فرض پرشدن کامل و stop-first و فقط یک target در هر bar و آخرین equity قبل از هزینهٔ end-of-data می‌توانند ارزیابی را منحرف کنند. باید edge-caseها و محاسبهٔ drawdown نهایی تأیید شوند.
5. **هزینه:** پیش‌فرض کد `taker_fee_rate=0.0006` و maker 0.0002 است و اجرا از taker استفاده می‌کند. صفحهٔ فعلی fetch شدهٔ Toobit برای VIP0 عدد ۰٫۰۸٪ taker و ۰٫۰۲٪ maker نشان داد [8](https://www.toobit.com/en-US/support/fee-rate)، درحالی‌که خلاصهٔ جست‌وجو برای همان صفحه ۰٫۰۶٪ و گزارش قدیمی هم ۰٫۰۶٪ دارد. این تناقض ممکن است ناشی از زمان/منطقه/نسخه باشد؛ بدون تأیید schedule مؤثر در هر تاریخ و حساب، نرخ واقعی قطعی نیست. هیچ نرخ ثابت برای تمام تاریخ و کاربران فرض نشود. stress دوبرابر فعلی فقط `base_slippage_bps` و fee را دوبرابر می‌کند نه کل مؤلفهٔ impact/slippage محقق‌شده.
6. **Validation:** حد فعلی ۵ معامله برای validation/OOS کافی برای ادعای آماری قوی نیست. `fixed_walk_forward` پارامترها را ثابت نگه می‌دارد، به‌تنهایی nested re-optimization نیست؛ و کد service نتیجهٔ walk-forward را ثبت می‌کند ولی در فراخوانی `promotion_decision` به‌عنوان ورودی مستقیم اعمال نمی‌کند. آستانه‌های promotion نیازمند بازبینی و قفل صریح هستند.
7. **باگ بازتولیدشده:** `promotion_decision` از `(max_drawdown_percent or 100)` استفاده می‌کند؛ صفر واقعی مانند دادهٔ ناموجود به ۱۰۰ تبدیل می‌شود. اجرای دستی local با ۵۰ معامله، سود مثبت، PF=2 و drawdown صفر، نتیجهٔ نادرست `TESTING` داد. نیازمند regression test و اصلاح در مرحلهٔ بعد، نه دستکاری فعلی.
8. **ریسک paper:** `risk/manager.py` قلهٔ equity را `max(starting_balance, current equity)` می‌گیرد؛ افت از قلهٔ سودآور تاریخی لزوماً منعکس نمی‌شود. sizing تخمینی liquidation است، و ابهام unit/multiplier قرارداد در گزارش قبلی باقی است. ابتدا تست موردی و اثبات مسیرها.
9. **Mismatch زمانی/مسیرها:** کوتاه‌مدت، گیت تعاملی، assignment و backtest زمان، پرشدن و lifecycle متفاوت دارند. صرف آزمون یک مسیر، تأیید بقیه نیست. به‌ویژه `scan_assignment` از سیگنال کندل ماقبل آخر و reference close سیگنال استفاده می‌کند؛ مقایسهٔ ناعادلانه با next-open می‌تواند optimistic باشد.

## ۹. برنامهٔ آزمایش و معیار پذیرش

**گیت ۰ — سلامت و reproducibility:** تست prefix-invariance برای تمام featureها و همهٔ TFها؛ تبدیل timestamp به `open_time`, `close_time`, `available_at`, `decision_at`, `received_at`, timezone UTC. از HTF نیمه‌تمام، pivot قبل از تأیید، دادهٔ اصلاح‌شدهٔ آینده و انتخاب universe امروزی در گذشته جلوگیری شود. یک dataset immutable و manifest شناسه/نسخه/هش و کیفیت/گپ لازم است. قراردادهای delisted، relisted و تغییر metadata در universe point-in-time لحاظ شوند.

**گیت ۱ — صحت execution:** سناریوهای مصنوعی hand-calculated از جمله عدم ورود، gap، ورود و SL در یک کندل، SL/TP هم‌زمان، targetهای متعدد، stop بعد TP1، تغییر spread، liquidation-before-stop، settlement در همان کندل، partial fill و قطعی. optimistic/pessimistic bounds برای ترتیب نامعلوم و حساسیت به latency و slippage. دادهٔ tick/mark در صورت نبودن به صراحت `AMBIGUOUS`، نه ترتیب حدسی. ۳ و ۵ دقیقه به‌دلیل نسبت غیرصحیح، از کندل‌های بستهٔ 1m در صورت پوشش کامل و سیاست صریح تولید شوند؛ بازسازی هرگز دادهٔ ناقص را معتبر نکند.

**گیت ۲ — مطالعهٔ ازپیش‌ثبت‌شده:** تعریف baseline فعلی و hypotheses/parameter grids/هزینه‌ها/eligibility/control و primary metric قبل از دیدن test. ثبت تمام تلاش‌ها و شکست‌ها، نسخهٔ کد، data fingerprint و random seed. بازه‌های گذشتهٔ گزارش قدیمی آلودهٔ تکرار مشاهده OOS هستند؛ برای test نهایی دوره‌ای جدید و ندیده لازم است.

**گیت ۳ — Walk-forward:** چند پنجرهٔ زمانی train→validation→test با warm-up صرفاً از گذشته، purge/embargo متناسب با طول نگهداری و رویدادهای هم‌پوشان؛ بهینه‌سازی فقط داخل train/validation هر پنجره. testهای مستقل غیرهم‌پوشان و OOS نهایی قفل‌شده به‌صورت جداگانه. طبقه‌بندی رژیم با اطلاعات آن زمان، نه hindsight؛ تضمین حضور روند صعودی/نزولی، رنج و دوره‌های هزینه/نوسان متفاوت.

**گیت ۴ — مقایسه:** سه setup short-term فعلی و ۲۰ استراتژی موجود به‌عنوان baseline، سپس هر Brooks proxy جداگانه؛ تفاوت بازوها فقط feature مورد آزمایش. معیار primary پیشنهادی: تفاوت expectancy خالص per eligible opportunity و per unit risk با فاصلهٔ اطمینان block bootstrap، به همراه نرخ fill و no-trade؛ معیارهای ثانویه win rate، PF، R/R، net PnL، MDD، Sharpe، تعداد، پوشش نماد/زمان و ثبات timeframe/regime. سود و حساب‌های مستقل روی دارایی‌ها قابل جمع ساده نیستند؛ پورتفولیوی مشترک با سقف هم‌بستگی جداگانه شبیه‌سازی شود.

**گیت ۵ — اعتبار آماری:** تعداد معامله کافی از تحلیل توان/حداقل اثر عملی و block dependence تعیین شود، نه عدد جادویی ثابت؛ تعداد خام به‌علاوهٔ تعداد بلوک/روز/نماد مستقل و فاصلهٔ اطمینان گزارش شود. گروه فرضیه‌ها، آزمون متعدد و benchmark از پیش تعریف شوند؛ block bootstrap مشترک بین استراتژی‌ها؛ DSR برای تعدیل انتخاب و دنباله‌های غیرنرمال [9](https://papers.ssrn.com/sol3/papers.cfm?abstract_id=2460551)، و در صورت کافی‌بودن ماتریس بازده، PBO/CSCV یا Reality Check/SPA به‌عنوان تشخیص مکمل، نه جایگزین walk-forward علّی یا تأیید برنده. Sharpe با فرکانس ثابت، serial dependence و دوره‌های غیرفعال بررسی شود؛ نتایج بعد هزینه و ۲× *کل* fee/slippage، spread، تأخیر و funding گزارش شوند.

**گیت ۶ — پیش‌شرط عبور:** بهبود اقتصادی ازپیش‌تعیین‌شده نسبت baseline با CI مناسب و کنترل جست‌وجو، حداقل داده بر مبنای power، استمرار در پنجره‌ها و regimeهای کافی، drawdown و capacity قابل قبول، stress ۲×، عدم leakage و گزارش کامل خطا. نمونه ناکافی = `INSUFFICIENT_EVIDENCE`، نه موفق و نه رد قطعی. سپس shadow بدون پیام/معامله، و فقط بعد از تأیید مستقل مالک paper-forward ایزوله. هیچ تبدیل خودکار به اعلان/تولید و هیچ معامله واقعی.

## ۱۰. دادهٔ موردنیاز و اثر سیاست retention

- OHLCV بسته 1m و 3m/5m/15m و HTF، timezone، timestamp دسترسی و revision، tick/step/multiplier، وضعیت listing و طبقه‌بندی دارایی در طول زمان، شناسهٔ قرارداد، gap و provenance. Candles derived باید constituents کامل و quality داشته باشند.
- Ticker/BBO و spread زمانمند، ترجیحاً trade و depth لازم برای پرشدن/هزینه؛ snapshots پراکنده queue و مسیر قیمت را بازسازی نمی‌کنند. Maker-fill بر اساس OHLC تنها نامطمئن است.
- funding settlement + نرخ/mark و interval تاریخی هر قرارداد؛ mark price و maintenance tiers برای liquidation؛ نرخ fee واقعی مؤثر در زمان/نوع اجرا؛ availability و coverage صریح.
- رتبه‌بندی volume و انتخاب universe بر اساس اطلاعات همان لحظه؛ نه قراردادهای امروز در گذشته. نسخهٔ strategy/params، همهٔ نامزدها و ردها، snapshot context، fill assumptions و opportunity ID.
- retention موجود بخشی از تاریخچهٔ کوتاه را حذف می‌کند و طبق تصمیم مالک درست است؛ برای تحقیق طولانی، dataset جداگانه و محدود با snapshot/manifest یا دادهٔ خارجی معتبر و مجاز لازم است. این **پیشنهاد تغییر retention تولید نیست**. قبل از بک‌فیل حجیم، سقف disk/API/CPU و امکان بازیابی دادهٔ تاریخی صرافی باید سنجیده شود.

## ۱۱. موتور مستقل کف: وضع موجود و طرح پیشنهادی

**موجود:** `modules/atl/engine.py`، bootstrap روزانه paginated، fingerprint، وضعیت READY/PARTIAL/HISTORY_UNAVAILABLE، cursor چرخشی ۱۵ قرارداد Worker، مانیتور shared 1m و dedup سه رویداد. کل eligible crypto perpetual به مرور پیمایش می‌شود، ولی استمرار واقعی، تعداد پوشش و latency تولید در این بررسی سنجیده نشده است. ATR ساختاری، local-bottom، confluence حساسیت Sensitive/Balanced/Strict از موتور سابق در کد فعال نیستند. ATL wick-only تا close زیر سطح potential باقی می‌ماند؛ برای تعریف دقیق «کمترین low معتبر» و تشخیص alert احتمالی، این policy نیاز به تصمیم و بررسی دارد.

**طرح:** دو detector مستقل زیر یک سرویس/namespace bottom: (الف) ATL مبتنی بر تاریخچهٔ موجود و صحت/coverage، (ب) local/structural bottom مبتنی بر pivot مؤید و price action shared، با state و تنظیم مستقل. هیچ وابستگی به BEST یا صدور LONG نداشته باشد. رویدادهای `POTENTIAL` (با عدم قطعیت و بدون بازنویسی گذشته)، `CONFIRMED`، `INVALIDATED/BROKEN` و تغییر معنادار با کلید idempotent و cooldown؛ multi-TF فقط از snapshots بسته و موجود، حساسیت‌ها پارامترهای versioned و قبل از ارزیابی قفل شوند. اسکن تمام universe با cursor عادلانه، backpressure، سن هر قرارداد و stale coverage گزارش شود؛ بازهٔ اسکن ~= سقف تعداد/۱۵ دقیقه تنها تخمین ایده‌آل است و طول job/backfill/429 آن را افزایش می‌دهد. از داده‌های `floor_*` legacy فقط پس از ارزیابی سازگاری استفاده شود، نه احیای کورکورانه.

**ارزیابی جداگانه:** ground truth واقع‌بینانه، delay در مقابل دقت، نرخ false alert، زمان تشخیص، پوشش، تکرار و MAE/MFE و نتایج بر اساس سطح/رژیم؛ از معیارهایی که BROKEN را به صورت بدیهی شکست حساب می‌کنند اجتناب شود. هشدار کف احتمالی پیشنهاد خرید نیست. هیچ فعال‌سازی تولیدی پیشنهاد نمی‌شود.

## ۱۲. فایل‌های احتمالی و ارزش هر تغییر

| بخش/فایل | تغییر پیشنهادی آینده و دلیل |
|---|---|
| `intelligence/indicators.py`, `regime.py`, `features.py` | snapshot علّی، context/ساختار مشترک، زمان دسترسی و ambiguity؛ کاهش محاسبهٔ تکراری و leakage. |
| `strategies/base.py`, `families.py`, `camac.py` | interface versioned candidate و adapter برای setupها؛ حفظ baseline و جلوگیری از تکثیر نام‌ها. |
| `short_term/engine.py`, `service.py`, `selection.py`, `delivery_guard.py` | plug-in تدریجی، ranking نسخه‌دار و BEST مورد تأیید؛ حفظ outbox/gates، آزمایش parity و عدم تغییر بی‌مورد تلگرام. |
| `research/backtest.py`, `validation.py`, `lab.py`, `service.py` | رفع استفاده از حجم آینده، مدل fill/settlement/mark، validation gates، nested WF و ثبت آزمون؛ ارزش: قابل‌اعتمادشدن مقایسه. |
| `risk/manager.py`, `paper/engine.py` | peak تاریخی، قرارداد/liquidation، هم‌راستاسازی اجرای paper با نسخهٔ پژوهش؛ کاهش اختلاف مدل. |
| `atl/engine.py` و ماژول bottom جدید در صورت تصویب | استقلال local/structural از ATL/short-term و state نسخه‌دار؛ حذف هشدار تکراری. |
| `market_data`, `db/models.py`, `migrations/versions/` | provenance و snapshots/metadata موردنیاز؛ فقط پس از schema review، اندازه‌گیری رشد و migration برگشت‌پذیر. |
| `workers/runner.py`, `jobs.py` | throttle، بودجه‌بندی و جداسازی پژوهش در صورت اثبات نیاز؛ حفظ اولویت ingestion/alerts. |
| `notifications/templates.py`, outbox و bot | فقط در صورت محصول جدید، پیام فارسی ثابت و Reply؛ با category مستقل و آزمون crash/retry. |
| `tests/unit`, `tests/integration` | regression causal، stop-fill، multi-TF، BEST، ATL مستقل، PG concurrency، قطع شبکه و cost sensitivity. |

## ۱۳. نقشهٔ راه و معیار توقف

1. **تصویب دامنه:** تصمیم درباره BEST، هدف bottom، نرخ داده و شواهد لازم؛ هیچ رفتار تولید تغییر نکند.
2. **گیت‌های صحت موجود:** تست‌های شکست‌دهنده برای حجم آینده، funding داخل bar، drawdown صفر، peak equity، MTF ستون گمشده و parity؛ اصلاح‌ها به‌صورت جداگانه و بدون فعال‌سازی اعلان.
3. **Dataset پژوهشی ایزوله:** inventory و quality، snapshot/version و تعداد نماد/بازه؛ عدم کفایت = توقف، نه تولید نتیجه ساختگی. هزینهٔ کار و دسترسی API به‌صورت محدود و با اجازه.
4. **Baseline frozen:** بازتولید short-term فعلی و استراتژی‌های موجود با execution یکسان؛ ثبت همهٔ آزمایش‌ها و تست nested/walk-forward.
5. **Context و H2/L2 فقط در research:** تست causal و برچسب دستی کور روی نمونهٔ متنوع با توافق چند ارزیاب و موارد اختلاف؛ مقایسه با baseline.
6. **Breakout/failed breakout و bottom مستقل:** توسعهٔ تحقیقاتی تدریجی بر پایهٔ evidence؛ wedge/MTR پس از کافی‌بودن داده/برچسب‌ها.
7. **Ranking و no-trade در shadow:** مقایسه با انتخاب فعلی ۳ به ازای هر جهت و سنجش latency، duplicate، load و تغییر rate. تست اختلال و Telegram بدون ارسال تولیدی.
8. **تصمیم بر اساس نتایج:** اگر edge/coverage ناکافی باشد حفظ baseline یا توقف؛ هیچ استراتژی بدون آزمون آماری به PAPER/production نمی‌رود. Push و Deploy هرکدام اجازهٔ مستقل می‌خواهند.

### تصمیم‌های لازم از مالک پیش از پیاده‌سازی

- BEST: یک انتخاب در مجموع، یک مورد در هر جهت یا ادامهٔ سه مورد در هر جهت؟ پنجرهٔ ۵ دقیقه‌ای و جایگزینی پس از invalidation چگونه باشد؟
- آیا اضافه‌شدن قابلیت local/structural bottom مستقل، با وجود بازنشسته‌شدن موتور قبلی، مورد تأیید است؟ تفاوت سطح ATL با هشدار برگشتی مشخص شود.
- بودجه و محل dataset تحقیق و مقصد snapshot با توجه به retention فعلی؛ طول تاریخچه و تعداد نماد پس از inventory واقع‌بینانه تعیین شود.
- entry: market next-open، stop-trigger یا آزمایش موازی هر دو؟ سیاست collision، latency و حداکثر عمر پیشنهاد چیست؟
- fee tier مؤثر و مدل قیمت‌گذاری تاریخی، افق زمانی و سقف ریسک/حداقل اثر اقتصادی لازم برای پذیرش چیست؟

## ۱۴. شواهد منابع و اعتبارشان

1. [Glossary رسمی Brooks Trading Course](https://www.brookstradingcourse.com/price-action-trading-terms-glossary/) — تعاریف، context، signal bar، Always In و wedge؛ منبع مفهومی، نه آزمون آماری Toobit.
2. [10 best price action trading patterns](https://www.brookstradingcourse.com/price-action/10-best-price-action-trading-patterns/) — روند، H2/L2، breakout و چندpush؛ احتمال‌های بیان‌شده تجربی‌اند و برای TITAN کالیبره نشده‌اند.
3. [5 Steps to finding today's trades](https://www.brookstradingcourse.com/trading-strategies/5-steps-to-finding-todays-trades/) — توضیح مستقیم Brooks دربارهٔ context و ترکیب الگوها.
4. [Brooks support forum: H1/H2 programming](https://www.brookstradingcourse.com/support-forum/programming-automation/seeking-h1-h2-l1-l2-indicator-for-tradestation-or-thinkorswim/) — دیدگاه کاربران دربارهٔ ذهنی‌بودن counting؛ نه متن تألیفی قطعی Brooks.
5. [Brooks: Stop orders](https://www.brookstradingcourse.com/how-to-trade-manual/stop-orders/) — تفکیک signal و entry و ایدهٔ stop entry، نه شبیه‌ساز اجرای Toobit.
6. [Toobit funding](https://www.toobit.com/en-US/support/how-funding-fees-are-calculated-in-futures-trading) و [liquidation](https://support.toobit.com/hc/en-us/articles/14253344654105-Liquidation-Introduction-of-Perpetual-Contract) — قواعد منتشرشدهٔ venue، نیازمند تطبیق با زمان و قرارداد.
7. [Toobit fee rate](https://www.toobit.com/en-US/support/fee-rate) — صفحه fetch‌شده و خلاصهٔ جست‌وجو در این بررسی متناقض بودند؛ اعتبار تاریخی/حساب پیش از آزمایش تأیید شود.
8. [Deflated Sharpe Ratio, Bailey & López de Prado](https://papers.ssrn.com/sol3/papers.cfm?abstract_id=2460551) — selection bias و non-normality؛ DSR به‌تنهایی اثبات alpha نیست.
9. منابع داخلی: `docs/reports/2026-12-02-strategy-discovery-lab.md`, `docs/reports/2026-12-02-strategy-discovery-screen.json`, `TEST_RESULTS.md`, `docs/PROJECT_HANDBOOK_FA.md`, کد و تست‌های اشاره‌شده. گزارش‌های داخلی مربوط به تاریخ خود هستند؛ تولید فعلی را اثبات نمی‌کنند.

## ۱۵. نتیجهٔ تست‌های این مرحله

- دستور محلی روی ۹ فایل تست مربوط به backtest، lab، indicators، آماده‌سازی استراتژی، risk، selection، delivery guard و ATL: **۵۳ موفق در ۳٫۴۷ ثانیه**؛ بدون دسترسی تولید.
- مشاهدهٔ registry در اجرای محلی: **۲۰ استراتژی**؛ سه research-only شامل Camac، order-flow proxy و liquidation proxy.
- بازتولید مستقل باگ zero-drawdown مطابق بخش ۸؛ هیچ کدی برای اصلاح آن نوشته نشده است.
- هیچ backtest جدید واقعی/آزمون آماری، PostgreSQL production، ارسال تلگرام، تغییر تنظیمات، Push یا Deploy انجام نشد. موفقیت تست‌ها سودآوری یا صحت همهٔ فرض‌های اجرایی را ثابت نمی‌کند.
