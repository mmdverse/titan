# استخراج قوانین قابل پیاده‌سازی از روش Al Brooks — برای TITAN Sniper Engine — ۲۰۲۶-۱۲-۰۷

**اصل راهنما:** صرف نام مفاهیم کافی نیست. هر مفهوم یا به «قانون OHLCV علّی» تبدیل می‌شود یا «غیرقابل پیاده‌سازی صادقانه» علامت می‌خورد. هیچ مفهوم تبلیغاتی تأیید نشده وارد سیستم نمی‌شود.

## اصول پایه که با دادهٔ ما قابل پیاده‌سازی هستند

### ۱) کندل و فشار (Buying/Selling Pressure) — پیاده‌سازی می‌شود
- Bull bar: `close > open`؛ فشار خرید با `close_location = (close-low)/(high-low) ≥ 0.6` و غلبهٔ بدنه بر سایهٔ بالایی.
- Strong bull close: close_location ≥ 0.7؛ Weak bull close: ≤ 0.4. برعکس برای شورت.
- Consecutive trend bars: شمارندهٔ کندل‌های هم‌جهت متوالی؛ ≥ 3 کندل هم‌جهت = Spike.

### ۲) Trend / Trading Range / Spike-and-Channel — پیاده‌سازی می‌شود
تعاریف علّی (بدون استفاده از آینده):
- `BOS_up`: بسته‌شدن کندل بالاتر از آخرین Swing High تأییدشده (در ساختار فعلی نزولی/رنج شناسایی می‌شود).
- Always-In Long: آخرین شکست ساختار به بالا رخ داده و کف میانی اخیر هنوز نشکسته است؛ Always-In Short معکوس. اگر هیچ‌کدام برقرار نباشد → Trading Range/Unclear.
- Trend leg: توالی کندل‌های هم‌جهت بین دو Swing متضاد؛ شمارش طبق Bar Counting (Low 2/High 2).
- Tight channel: شیب روند مثبت/منفی با پولبک‌های کم‌عمق (برد کندل‌ها هم‌اندازه؛ سایه‌ها کوتاه)؛ Broad channel: کانال با هم‌پوشانی بیشتر. شناسایی کیفی؛ قانون کمی: پولبک ≤ 40% بدنۀ لگ.

### ۳) Signal Bar / Entry Bar / Trigger — پیاده‌سازی می‌شود
- Signal Bar لانگ: کندل صعودی در انتهای پولبک با close در نیمهٔ بالایی؛ در روند صعودی.
- Entry: سفارش توقفی در ۱ تیک بالاتر از سقف Signal Bar (ورود در کندل بعد — بدون نگاه به آینده).
- رد: Signal Bar بدنهٔ بسیار کوچک (range < ATR×0.1) یا سایهٔ پایینی خیلی بلند (ضعف) یا close زیر نیمه.

### ۴) First / Second Entry (H1/H2, L1/L2) — پیاده‌سازی می‌شود
- در روند Always-In Long: پولبک = حداقل ۱ کندل منفی یا مکث؛ H1 = اولین کندلی که سقف کندل قبل را می‌شکند؛ H2 = دومین تلاش بعد از شکست ناموفق H1 (ساختار دو آبشار پایین‌تر در خود پولبک).
- قوانین: H2 فقط اگر H1 ناموفق (ورود اول به هدف TP نرسید ولی stop هم نخورد)؛ ورود H2 با همان منطق Trigger.
- شکست H2 → سیگنال رد می‌شود (Failed Second Entry = Failure احتمال reversal).

### ۵) Breakout / Breakout Failure (Failed Breakout) — پیاده‌سازی می‌شود
- Breakout معتبر: بسته‌شدن بیرون محدوده/سوئینگ با range ≥ 1.3× ATR یا با close در نیمهٔ بیرونی و حجم نسبی ≥ 1.2.
- Failed Breakout: بسته‌شدن بیرون + کندل بعدی (یا همان کندل) بسته‌شدن برعکس به داخل محدوده با close در نیمهٔ داخلی → Fakeout؛ می‌تواند سیگنال reversal باشد (Spring/Upthrust در ادبیات Wyckoff هم هست).
- Breakout Pullback: پس از Breakout معتبر، پولبک به ناحیهٔ شکست → ورود هم‌جهت با تایید کندل سیگنال.

### ۶) Trading Range Behavior — پیاده‌سازی می‌شود
- محدوده: حداقل دو واکنش از بالا و دو واکنش از کف (touches≥2 هر طرف) در پنجرهٔ ≥ N کندل و ارتفاع محدود < ATR×6.
- Always-In none؛ معاملات فقط از لبه‌ها: Reversal at range extremes با signal bar؛ نه در میانه.
- Breakout Mode: در تنگ‌ترین نقطه (Volatility Compression)؛ خروج با قانون Breakout Failure اگر برگشت کند.

### ۷) Always-In + Context Before Signal — پیاده‌سازی می‌شود (لایهٔ رژیم)
خروجی عددی نیست؛ دسته‌بندی: AI_LONG / AI_SHORT / AIS_NONE + مرحلهٔ حرکت (Spike / Channel / Range / Climax).

### ۸) Wedge / Final Flag / Major Trend Reversal — تقریب صادقانه
- Wedge: سه تلاش هم‌جهت با شیب کم‌شونده (سه High بالاتر با فاصله‌های کاهشی / دایورجنس با RSI به‌عنوان شواهد کمکی، نه مبنا). پیاده‌سازی: ۳ لگ + همگرایی خطوط → سیگنال ضعیف reversal.
- Major Trend Reversal: CHoCH در تایم‌فریم بالاتر + سیگنال بار در جهت جدید + SL پشت لگ.
- Final Flag: کانال تنگ آخر روند + کثرت کندل‌های کوچک + تلاش ناموفق ادامه → در عمل با «Volatility Compression پس از روند» و «Three Failed Breaks» تقریب زده می‌شود.

## مفاهیمی که با OHLCV صداقت‌نامه دارند و پیاده‌سازی نمی‌شوند
| مفهوم | چرا نیست/مشکل | تصمیم |
|---|---|---|
| Always-In از دید انسان (هر لحظه «چه کسی در کنترل است؟») | داوری نسبی؛ بشری | فقط با BOS/CHoCH علّی تقریب؛ ادعای بازتولید قضاوت Brooks ممنوع |
| Probability of Success (۶۰–۷۰٪) | بدون دیتاست اعتبارسنجی خودمان قابل ادعا نیست | هیچ احتمالی نشر نمی‌دهیم؛ فقط Expectancy اندازه‌گیری‌شده |
| Scalping vs Swing از روی حس | سلیقه‌ای | R-multiple و holding-time گزارش می‌شود؛ تصمیم مبتنی بر آن |
| Bar Counting با داوری «چند High تشکیل شد» در داخل محدوده | استثناهای زیاد | فقط نسخهٔ علّی: H1/H2/L1/L2 با قانون صریح لگ‌ها |
| Measuring Gap دقیق | شناسایی subjective | حذف؛ هدف‌ها از ساختار (swing/measured move عینی) |
| Vacuum Test / Liquidity Void | نیاز به دادهٔ لول۲/تاپ | با تقریب رنج بدون برخورد (inefficiency) تقریبی؛ مستقل ارزیابی می‌شود |
| Climactic buying with volume ± divergence | دایورجنس RSI کمک‌رسان است ولی مبنا نیست | به‌عنوان شواهد کمکی در Ablation آزمایش می‌شود؛ بدون آن رد نمی‌شود مگر کاهش کیفیت اثبات شود |

## ۹) Wyckoff / Auction Market / Order Flow — وضعیت دادهٔ ما
- **Volume Profile / Value Area / POC**: با کندل‌های ۱m قابل برآورد تقریبی است؛ برای نسخهٔ اول فقط Relative Volume و Liquidity Sweep پیاده می‌شود؛ Volume Profile به‌عنوان Ablation مستقل آزمایش می‌شود.
- **Wyckoff Spring/Upthrust**: تبدیل به قانون شکست‌ناموفق (Failed Breakout) — همان‌جا پوشش داده می‌شود؛ برچسب‌گذاری Wyckoff جدا انجام نمی‌شود.
- **CVD/Taker Buy**: صرافی فیلد `taker_buy_base_volume` در کندل‌های ما دارد؛ نسبیِ Taker/Total قابل‌محاسبه است. به‌عنوان شواهد کمکی در Ablation؛ بدون آن لازم نیست.
- **Liquidation/OI**: OI لحظه‌ای snapshot داریم؛ تاریخچه کافی نیست → در نسخهٔ اول استفاده نمی‌شود.
- **Funding**: تاریخچه داریم (funding_history)؛ در Backtest برای معاملات > ۸h لحاظ می‌شود.

## ۱۰) خروجی این تحقیق برای معماری
- پایهٔ تصمیم = ساختار علّی (BOS/CHoCH/Always-In) + رفتار کندل + Location (سطوح/سوئینگ/نقدشوندگی).
- اندیکاتورها فقط نقش فیلتر کمکی دارند، نه مبنای تولید سیگنال.
- هیچ احتمال ذهنی published نمی‌شود؛ فقط نتایج اندازه‌گیری‌شده.
- هر Setup که Expectancy OOS مثبت نداشته باشد حذف می‌شود.
