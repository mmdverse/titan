# TITAN Strategy Discovery Lab — نتیجهٔ تحقیق و غربال اولیه

> **Historical report:** Findings and implementation status refer to the date and revision described below; current behavior may differ. See [current handbook](../PROJECT_HANDBOOK_FA.md).

**تاریخ گزارش:** ۲ دسامبر ۲۰۲۶
**وضعیت:** آزمایش واقعی روی OHLCV و funding تاریخی Toobit انجام شد؛ **هیچ استراتژی‌ای به تأیید نهایی نرسید**. هیچ موتور معاملاتی، سیگنال جدید یا اعلان تولیدی فعال نشده است.

## خلاصهٔ اجرایی

- زیرساخت فعلی بررسی شد: TITAN از قبل رجیستری استراتژی، تعریف نسخه‌دار، بک‌تست رویدادمحور، ثبت معامله/هزینه، فیلترهای اعتبارسنجی و دروازهٔ Paper Trading داشت. این مسیر سالم بازنویسی نشد؛ Strategy Discovery Lab از همان جداول و موتور استفاده می‌کند.
- رجیستری آزمایش به **۱۹ استراتژی/خانواده** رسید؛ از میان آن‌ها **۲ ترکیب جدید** طراحی و پیاده‌سازی شد.
- **۱۶ منبع عمومی** در دفتر تحقیق ثبت شد؛ از مقالات Quant، مستندات Toobit، GitHub متن‌باز و اسکریپت‌های عمومی TradingView. منابع/خانواده‌ها با منطق قابل‌آزمایش استاندارد شدند.
- روی دادهٔ واقعی Toobit برای BTC و ETH، چهار تایم‌فریم ۱m/۳m/۵m/۱۵m و هر دو سمت Long/Short، **۳۰۴ پیکربندی مستقل** غربال شد. برای هرکدام Train، Validation و OOS با یک تقسیم زمانی ثابت و یک سناریوی هزینهٔ دوبرابر اجرا شد: **۱٬۲۱۶ اجرای بک‌تست**.
- ۴۸ از ۳۰۴ نتیجهٔ OOS پس از هزینه‌های پایه مثبت بودند؛ فقط **۱۹ از ۳۰۴** در سناریوی هزینهٔ دوبرابر هم مثبت ماندند. تنها شش مورد دست‌کم پنج معامله داشتند و هم در پایه و هم در stress مثبت بودند؛ اما در Validation هر شش فقط **۱ تا ۳ معامله** داشتند. بنابراین هیچ‌کدام از حداقل نمونهٔ اعتبارسنجی TITAN عبور نکردند.
- دو ترکیب جدید شواهد کافی ندادند: `taker_flow_momentum` در OOS مجموعاً ۷ معامله در ۱۶ برش داشت و نتیجهٔ تجمیعی برش‌ها نزدیک به صفر و منفی بود؛ `sweep_reclaim_taker_flow` فقط یک معامله در OOS داشت و مثبت نبود.
- **هیچ استراتژی‌ای وارد کتابخانهٔ تأییدشده یا Paper Trading نشد.** تمام تعریف‌های جدید در وضعیت `RESEARCH` هستند و برایشان assignment سیگنال وجود ندارد.

> نتایج این مرحله غربال اکتشافی‌اند، نه اثبات edge. نمونه بسیار کوتاه است، دورهٔ OOS هنگام توسعه چند بار دیده شد و انتخاب چندآزمایشی هنوز با DSR/PBO تصحیح نشده است. بنابراین حتی ردیف‌های مثبت جدول پایین «بهترین نتیجهٔ غربال» هستند، نه استراتژی برنده یا قابل‌معامله.

## منابع و برداشت پژوهشی

۱۶ منبع در `src/titan/modules/research/lab.py` ثبت شده‌اند. منابع محوری و اثرشان بر طراحی:

- پژوهش Shen, Urquhart & Wang دربارهٔ مومنتوم درون‌روزی BTC، و Wen et al. دربارهٔ هم‌زیستی مومنتوم و برگشت: به‌جای فرض یک جهت دائمی، روند/برگشت و Long/Short جداگانه آزموده شدند. شواهد آن بازار/دوره به‌تنهایی قابل انتقال به Toobit نیستند. [Shen et al.](https://centaur.reading.ac.uk/100181/) · [Wen et al.](https://papers.ssrn.com/sol3/papers.cfm?abstractid=4080253)
- De Nicola دربارهٔ رفتار درون‌روزی بیت‌کوین و برگشت؛ برای فرضیهٔ mean reversion، نه برای اعلام سودآوری: [Ledger](https://ledger.pitt.edu/ojs/ledger/article/download/213/212/1232)
- He, Manela & Ross دربارهٔ مکانیزم funding، basis و هزینهٔ نقدشوندگی perpetualها: [arXiv](https://arxiv.org/abs/2212.06888)
- Bailey & López de Prado و کارهای PBO برای خطر انتخاب بهترین نتیجه از تعداد زیادی آزمایش؛ در همین اجرای کوتاه DSR/PBO محاسبه نشده و نتیجهٔ مثبت تعدیل‌شده اعلام نمی‌شود: [DSR PDF](https://www.davidhbailey.com/dhbpapers/deflated-sharpe.pdf) · [PBO/SSRN](https://papers.ssrn.com/sol3/papers.cfm?abstract_id=2326253)
- مستندات Toobit برای کندل، funding، فیلترهای مقدار/گام سفارش و نرخ کارمزد. نرخ پایهٔ منتشرشدهٔ Futures در VIP0 برابر ۰٫۰۶٪ taker و ۰٫۰۲٪ maker است؛ این آزمایش ورود/خروج taker را با نرخ ۰٫۰۶٪ هر سمت هزینه‌گذاری کرد: [Market Data API](https://api-docs.toobit.com/api/usdt-m-market-data) · [Fee Schedule](https://www.toobit.com/en-US/support/fee-rate)
- GitHub: کتابخانهٔ SMC، راهنمای lookahead در Freqtrade و پروژه‌های Order Flow/OFI بررسی شدند. نکتهٔ عملی مهم این بود که Swing/Pivotهایی که با کندل‌های آینده تأیید می‌شوند باید فقط پس از تأیید در دسترس باشند؛ همچنین پیش‌بینی‌پذیری قیمت الزاماً edge قابل‌اجرا پس از spread/fee نیست. [SMC Python](https://github.com/joshyattridge/smart-money-concepts) · [Freqtrade lookahead](https://www.freqtrade.io/en/2026.8/lookahead-analysis/) · [Crypto order-flow system](https://github.com/CarlosDsuarez/order-flow-system) · [Microstructure vs executable alpha](https://github.com/AMIRMAHMOUDINIA/microstructure-signals-vs-executable-alpha)
- TradingView: اسکریپت‌های عمومی Liquidity Sweep/Market Structure/FVG برای استخراج فرضیه و تعریف مکانیکی بررسی شدند؛ توضیح اسکریپت، شواهد تجربی مستقل محسوب نمی‌شود. [ICT 2022 Model](https://www.tradingview.com/script/Doc312Ae-ICT-2022-Model-Liquidity-Sweep-MSS-FVG-Entry/) · [Liquidity Sweep & Structure](https://www.tradingview.com/script/hhAt4Q6Z-ICT-Liquidity-Sweep-Structure-JOAT/)

**دامنهٔ بررسی منبع:** مقالات و صفحات پژوهشی، GitHub، TradingView و مستندات رسمی بررسی شدند. جست‌وجوی اختصاصی انجمن‌ها، کتاب‌ها و مصاحبه‌ها در این چرخه تکمیل نشد؛ بنابراین ادعایی به آن منابع نسبت داده نشده است.

## استراتژی‌های استانداردشده و آزموده‌شده

همهٔ قوانین زیر روی کندل بسته‌شده تصمیم می‌گیرند و ورود بک‌تست در بازشدن کندل بعدی است. برای همهٔ استراتژی‌ها Long و Short جدا اجرا شده‌اند.

| # | شناسه | فرضیه و منطق مکانیکی اصلی |
|---:|---|---|
| 1 | `trend_pullback` | هم‌راستایی EMAهای سریع/میانی/کند با RSI و ADX؛ ورود پس از pullback، ریسک با ATR. |
| 2 | `donchian_breakout` | شکست کانال قبلی با تأیید حجم نسبی؛ stop و TP بر حسب ATR/R. |
| 3 | `rsi_mean_reversion` | بازگشت به داخل باند Bollinger پس از خروج قبلی، RSI افراطی و فیلتر ADX برای بازار رِنج؛ در روند قوی مناسب فرض نشده است. |
| 4 | `trend_following` | EMA20/50/200، شکست محدودهٔ قبلی و حداقل ADX؛ Long/Short قرینه. |
| 5 | `momentum_macd` | کراس MACD با guardrail RSI؛ جهت‌ها جدا. |
| 6 | `zscore_mean_reversion` | انحراف از Bollinger/میانگین در رژیم کم‌روند، همراه با برگشت کندل. |
| 7 | `range_breakout_volume` | شکست سقف/کف ۱۲ کندل بسته‌شده و حداقل حجم نسبی. |
| 8 | `breakout_pullback` | شکست، سپس retest علّی سطح کانال و تأیید جهت؛ نه تعقیب کندل شکست. |
| 9 | `market_structure_shift` | شکست swingهای تأییدشده؛ نقطهٔ pivot فقط پس از کندل‌های تأیید قابل‌استفاده است. |
| 10 | `price_action_reversal` | ردّ قیمت با wick/engulfing در حاشیهٔ محدودهٔ قبلی. |
| 11 | `rsi_divergence` | واگرایی RSI روی pivot تأییدشده؛ نه pivot آینده‌نگر. |
| 12 | `volume_expansion` | حجم نسبی بالا و تأیید OBV. |
| 13 | `vwap_reclaim` | reclaim/loss نسبت به **VWAP لغزان ۲۰ کندلی** با RSI؛ Anchored VWAP نیست. |
| 14 | `volatility_compression` | فشردگی باند/نوسان و سپس expansion جهت‌دار. |
| 15 | `hybrid_confluence` | ترکیب trend + pullback + RSI + volume؛ نرخ سیگنال عمداً محدود. |
| 16 | `order_flow_imbalance_proxy` | proxy مکان بسته‌شدن کندل و حجم؛ **CVD واقعی نیست** و به‌عنوان proxy جدا برچسب خورده است. |
| 17 | `futures_liquidation_proxy` | wick/حجم در شکست سطح؛ **دادهٔ liquidation یا forced orders نیست**. |
| 18 | `taker_flow_momentum` — ترکیب جدید | تغییر خالص taker از فیلد واقعی Toobit `2 × taker_buy_base_volume − volume` در پنج کندل؛ آستانهٔ imbalance ±۰٫۱۵، هم‌جهتی EMA20 و VWAP لغزان و رژیم بسته‌شدهٔ ۱h (EMA20 در برابر EMA50). |
| 19 | `sweep_reclaim_taker_flow` — ترکیب جدید | عبور wick از extreme بیست کندل قبلی و بسته‌شدن دوباره داخل محدوده، تأیید delta پنج‌ کندلی و حجم نسبی ≥۱٫۳، هم‌جهت با رژیم ۱h. این تعریف، **proxy مکانیکی sweep** است؛ BOS/CHoCH کامل، Order Block یا FVG ادعا نمی‌کند. |

در `taker_flow_momentum`، delta واقعی aggregate کندل Toobit مصرف می‌شود؛ این داده برابر tape معامله‌به‌معامله، عمق دفتر سفارش، صف، absorption یا liquidation feed نیست. فیلتر ۱h فقط پس از بسته‌شدن کندل ۱h قابل‌استفاده است؛ آزمون واحد نشان می‌دهد کندل ۱h هنوزبسته‌نشده به گذشته تزریق نمی‌شود.

## روش آزمایش

- **داده:** جدول محلی TITAN از کندل‌های `toobit-rest`، فقط قراردادهای زندهٔ `BTC-SWAP-USDT` و `ETH-SWAP-USDT` با `is_crypto=1` و نوع perpetual. کندل‌های 1m/3m/5m/15m بسته و بدون فاصلهٔ نامنظم در بازهٔ در دسترس بودند.
- **بازه‌ها:** 1m از ۱ دسامبر ۲۰۲۶ تا ۲ دسامبر (حدود ۱٫۱ روز)، 3m حدود ۳ روز، 5m حدود ۵ روز و 15m از ۱۶ نوامبر تا ۲ دسامبر (حدود ۱۶ روز). جزئیات start/end و مرز هر بخش در JSON پیوست است.
- **تقسیم:** زمانی و بدون shuffle: ۴۰٪ Train، ۲۰٪ Validation، ۴۰٪ OOS. هر بخش جداگانه ۲۱۰ کندل warm-up دارد؛ در نتیجه بخش Validation فقط ۹۱ تا ۱۱۳ کندل قابل‌معامله پس از warm-up در هر داده‌سری داشت. هیچ hyperparameterی با OOS انتخاب نشد.
- **دادهٔ مشتقه:** نرخ funding واقعی Toobit از `funding_history` لازم بود؛ funding ساختگی صفر/ثابت جایگزین نشد. در هر پنجرهٔ OOS تعداد settlement برای هر نماد ۱، ۳، ۶ و ۱۹ به‌ترتیب برای 1m/3m/5m/15m بود.
- **هزینه:** VIP0 taker fee برابر ۰٫۰۶٪ هر سمت؛ slippage پایه ۲bp هر fill به‌علاوهٔ مدل impact وابسته به participation/حجم؛ حداکثر participation برابر ۱٪ quote-volume هر کندل. سناریوی stress، taker fee را به ۰٫۱۲٪ هر سمت و slippage پایه را به ۴bp افزایش داد. مقدار و گام سفارش از metadata در صورت موجود بودن اعمال شد؛ برای BTC و ETH مقدار min-notional در snapshot ثبت‌شده صفر بود، پس محدودیت min-notional واقعی از metadata در این آزمون قابل‌اعمال نبود.
- **خروج/ابهام کندل:** stop/target درون یک کندل با قاعدهٔ محافظه‌کارانهٔ stop-first؛ TPهای پله‌ای/جابجایی stop در موتور سالم موجود حفظ شد. معاملهٔ تازه در کندل بعد از سیگنال بسته‌شده باز می‌شود.
- **لیکوییدیتی:** اندازهٔ سفارش نسبت به حجم کندل محدود، step-size و minimum quantity اعمال شد. با این حال، دفتر سفارش تاریخیِ پیوسته و spread هم‌زمان در داده‌های این بازه موجود نبود؛ spread جداگانه هزینه‌گذاری نشد. بنابراین این هنوز شبیه‌سازی اجرای کامل نیست.
- **دفتر آزمایش:** ۳۰۴ ترکیب (۱۹ استراتژی × ۲ دارایی × ۴ تایم‌فریم × ۲ جهت) و ۱٬۲۱۶ اجرا (Train/Validation/OOS + هزینهٔ دوبرابر روی OOS) در `backtest_runs`/`backtest_trades` با fingerprint داده/پارامتر/هزینه/funding ثبت شده‌اند. اجرای تکراری با همان fingerprint از درج مجدد جلوگیری می‌کند.

## نتایج OOS — غربال، نه تأیید

| معیار | نتیجه |
|---|---:|
| پیکربندی‌های پایه | ۳۰۴ |
| اجراهای بک‌تست شامل Train/Validation/OOS و stress | ۱٬۲۱۶ |
| معاملات OOS در همهٔ اجرای مستقل | ۱٬۸۵۹ |
| OOS مثبت پس از هزینهٔ پایه | ۴۸ از ۳۰۴ |
| OOS مثبت با دوبرابر fee و slippage | ۱۹ از ۳۰۴ |
| نتیجه با ≥۵ معامله و مثبت در پایه و stress | ۶ مورد |
| نتیجه‌ای که Validation هم ≥۵ معامله داشت | **۰ مورد از آن ۶** |

### چند نتیجهٔ مثبت‌تر در پنجرهٔ 15m

PnL بر حسب USDT و برای هر بک‌تست مستقل با سرمایهٔ آغازین ۱۰٬۰۰۰ است؛ این ردیف‌ها **قابل‌جمع به‌عنوان پورتفولیو نیستند** و پس از دیدن نتایج انتخاب شده‌اند.

| قرارداد | استراتژی | جهت | OOS معاملات | Win rate | Profit factor | Expectancy/معامله | Net PnL | PnL با هزینهٔ ۲× | معاملات Validation |
|---|---|---:|---:|---:|---:|---:|---:|---:|---:|
| BTC | `order_flow_imbalance_proxy` | Short | 10 | 90.0٪ | 8.27 | 24.37 | +243.72 | +160.19 | 2 |
| ETH | `vwap_reclaim` | Short | 7 | 85.7٪ | 3.98 | 18.10 | +126.72 | +71.12 | 2 |
| BTC | `vwap_reclaim` | Short | 7 | 71.4٪ | 2.07 | 14.24 | +99.70 | +42.85 | 3 |
| BTC | `momentum_macd` | Long | 6 | 66.7٪ | 1.96 | 13.66 | +81.98 | +39.96 | 1 |
| BTC | `rsi_divergence` | Short | 5 | 80.0٪ | 2.63 | 15.59 | +77.93 | +35.86 | 2 |
| ETH | `order_flow_imbalance_proxy` | Short | 9 | 77.8٪ | 1.72 | 8.02 | +72.22 | +0.38 | 3 |

این‌ها **نتیجهٔ برتر انتخاب‌شده از ۳۰۴ آزمایش** هستند؛ برتری ظاهری و نرخ برد بالا می‌تواند صرفاً نمونهٔ کوچک/انتخاب چندگانه باشد. حتی این شش مورد در Validation فقط ۱–۳ معامله داشتند؛ دو مورد در Train منفی بودند. بنابراین هیچ‌کدام به مرحلهٔ Candidate/Paper Trading نرفتند.

### Long/Short و تایم‌فریم

| برش | OOS مثبت از ۷۶ پیکربندی | مثبت در ۲× هزینه از ۷۶ | تعداد معاملهٔ OOS | جمع PnL مستقل* |
|---|---:|---:|---:|---:|
| 1m | ۲ | ۰ | ۶۴۷ | −۹٬۵۱۹ |
| 3m | ۸ | ۳ | ۴۱۳ | −۵٬۵۱۰ |
| 5m | ۱۶ | ۳ | ۳۹۹ | −۴٬۴۶۱ |
| 15m | ۲۲ | ۱۳ | ۴۰۰ | −۲٬۹۳۹ |
| Long | ۱۹ از ۱۵۲ | ۵ از ۱۵۲ | ۹۱۹ | −۱۲٬۱۶۰ |
| Short | ۲۹ از ۱۵۲ | ۱۴ از ۱۵۲ | ۹۴۰ | −۱۰٬۲۶۸ |

\*جمع PnL فقط جمع حساب‌های آزمایشی مستقل با setupهای تکراری است؛ **ارزش پورتفولیویی ندارد**. قابل‌اتکاترین جمع‌بندی این است که بیشتر ترکیب‌ها منفی شدند و روی نمونهٔ فعلی 15m تعداد بیشتری از گزینه‌های مثبت دیده شد؛ آن نیز شواهد کافی برای تعمیم یا معامله نیست.

## اعتبارسنجی و تصمیم

- **قبول نهایی:** ۰.
- **Paper Trading جدید:** ۰. اجرای paper-forward جداگانه انجام نشده است.
- **رد/عدم نگه‌داری برای promotion:** هر ۱۹ تعریف فعلاً `RESEARCH`; هیچ‌کدام به‌خاطر این غربال به strategy assignment وصل نشدند. دو ترکیب جدید هنوز با نمونهٔ ناکافی‌اند؛ sweep combo تنها یک معامله در OOS داشت.
- **بهترین candidateهای مشروط:** شش ردیف مثبت بالا برای تحقیق بعدی نگه‌داری می‌شوند، نه برای سیگنال‌دهی؛ همه به‌علت کمتر از پنج معامله در Validation و نبود walk-forward مستقل رد promotion شدند.
- **چرا این OOS «blind» نهایی نیست:** در چرخهٔ توسعه، داده/نتایج اولیه دیده شد و سپس تعریف آزمون گسترش یافت؛ دوره‌های تاریخی هم‌پوشان‌اند. پس اجرای فعلی chronological و OOS-برچسب‌خورده است، اما استفادهٔ تکراری در فرایند تحقیق، آن را برای ادعای confirmatory آلوده می‌کند. دورهٔ زمانی آینده/دادهٔ کاملاً قفل‌شده لازم است.
- **Multiple testing:** ۳۰۴ پیکربندی جاری ثبت شده‌اند؛ اجرای prototypeهای قبلی نیز در همان DB باقی است. DSR، PBO/CSCV، block bootstrap و تعدیل آزمون‌های متعدد هنوز اجرا نشده‌اند. تا اجرای این مرحله، مثبت‌بودن OOS خام را معناداری آماری تلقی نمی‌کنیم.
- **Walk-forward:** در این مرحله یک تقسیم زمانی ثابت اجرا شد، نه چندین پنجرهٔ غیرهم‌پوشان walk-forward؛ history موجود برای تکرار معتبر پنجره‌ها و warm-up مستقل کافی نبود. ابزارهای validation موجودند اما گزارش نهایی walk-forward هنوز تولید نشده.

## تغییرهای پیاده‌سازی

- `src/titan/modules/research/lab.py`: رجیستری ۱۶ منبع، ۱۹ فرضیه/استراتژی، کنترل قرارداد crypto perpetual، فیلتر تایم‌فریم و ثبت idempotent با fingerprint در `BacktestRun`.
- `src/titan/modules/strategies/families.py`: دو ترکیب جدید و causal؛ taker delta واقعی aggregate و sweep proxy با فیلتر ۱h. هر دو برای استفاده به‌تنهایی کافی نیستند.
- `src/titan/modules/research/backtest.py`: سقف participation نسبت به quote-volume کندل، minimum quantity، گام مقدار و min-notional قابل‌تنظیم؛ قاعدهٔ stop-first/هزینه‌ها و مدل پایه حفظ شده‌اند.
- `scripts/run_discovery_screen.py`: اجرای ماتریس frozen، تفکیک زمانی، stress هزینه، ثبت report JSON و ذخیرهٔ آزمایش‌ها/معاملات با عدم تکرار fingerprint.
- تست: کل suite برابر **۹۹ passed**؛ Ruff و mypy موفق.

## محدودیت‌ها و قدم بعدی

1. مهم‌ترین نیاز، backfill چندسالهٔ 1m/3m/5m/15m از Toobit برای چندین قرارداد، به همراه اعتبارسنجی gap و قراردادهای delisted/relisted است. دادهٔ این آزمایش فقط ۱–۱۶ روز بود.
2. گرفتن/ذخیرهٔ پیوستهٔ trades و L2 book (spread, OFI, absorption, queue) لازم است؛ snapshotهای موجود برای بازسازی تاریخی پیوسته کافی نیستند.
3. Funding واقعی ثبت شد، اما OI/funding به‌عنوان predictor هنوز در این ماتریس فیلتر سیگنال نشده‌اند؛ ابتدا تاریخچهٔ هم‌تراز و کافی لازم است.
4. Volume Profile، Anchored VWAP، full BOS/CHoCH + Order Block/FVG، و liquidation events هنوز پیاده/آزموده نشده‌اند؛ فعلاً VWAP لغزان و sweep proxy داریم. ML نیز عمداً ساخته/بهینه نشد: نمونهٔ فعلی برای آن به‌مراتب ناکافی است.
5. min-notional در metadata محلی BTC/ETH صفر بود؛ محدودیت minimum quantity و step size موجود اعمال شد، ولی min-notional باید از API/فیلتر معتبر contract استخراج شود.
6. آزمایشگر batch با `--persist` به‌صورت operator-triggered اجرا می‌شود؛ job هفتگی APScheduler یا فعال‌سازی روی سرور اضافه/اجرا نشد تا هزینهٔ CPU/API و کیفیت اجرای تکرارشونده قبل از schedule روشن شود.
7. پس از قفل‌کردن قوانین/پارامترها، دورهٔ آیندهٔ untouched یا backfill کاملاً جدید را فقط یک‌بار اجرا کنیم؛ سپس walk-forward غیرهم‌پوشان، DSR/PBO، سنجش حساسیت به fee/slippage و حداقل ۲۰ معاملهٔ Paper-forward لازم است. تا آن زمان، **هیچ استراتژی واجد شرایط اعتماد یا ورود به معاملات نیست**.

## فایل‌های خروجی و وضعیت محیط

- ماتریس ۳۰۴ پیکربندی و نتایج تفصیلی: `docs/reports/2026-12-02-strategy-discovery-screen.json`
- ثبت پایدار اجرای نهایی: `backtest_runs` و `backtest_trades` در پایگاه‌دادهٔ محلی TITAN؛ اجرای مجدد همان fingerprint، ۸۳۲ اجرای موجود را بازیافت کرد و فقط ۳۸۴ اجرای مربوط به شش استراتژی اضافه‌شده را تازه ثبت کرد.
- این مأموریت **به سرور production deploy نشد** و هیچ اعلان/سیگنال/موتور معاملاتی فعال نشد. تغییرها فعلاً در workspace و مخزن محلی هستند.
