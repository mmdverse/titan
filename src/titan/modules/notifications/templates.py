"""Centralized Persian Telegram message templates; independent of signal logic."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from html import escape
from typing import Any
from zoneinfo import ZoneInfo


def symbol_fa(symbol: str) -> str:
    parts = symbol.upper().split("-")
    if len(parts) >= 3 and parts[-2] in {"SWAP", "PERP", "PERPETUAL"}:
        return f"{parts[0]}/{parts[-1]}"
    if "/" in symbol:
        return symbol.upper()
    if len(parts) == 2:
        return f"{parts[0]}/{parts[1]}"
    return escape(symbol.upper())


def price(value: Any) -> str:
    if value is None or value == "":
        return "—"
    try:
        number = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return escape(str(value))
    if not number.is_finite():
        return "—"
    if number == 0:
        return "0"
    magnitude = abs(number)
    if magnitude >= 1000:
        places = 2 if magnitude < 10000 else 1 if magnitude < 1_000_000 else 0
    elif magnitude >= 1:
        places = 4
    elif magnitude >= Decimal("0.01"):
        places = 6
    else:
        places = 8
    rendered = f"{number:,.{places}f}"
    return rendered.rstrip("0").rstrip(".") if places else rendered


def price_with_tick(value: Any, tick_size: Any = None) -> str:
    if value is None or tick_size in (None, ""):
        return price(value)
    try:
        number = Decimal(str(value))
        tick = Decimal(str(tick_size))
        if not number.is_finite() or not tick.is_finite() or tick <= 0:
            return price(value)
        quantized = (number / tick).quantize(Decimal("1"), rounding=ROUND_HALF_UP) * tick
        exponent = tick.normalize().as_tuple().exponent
        decimals = max(0, -exponent) if isinstance(exponent, int) else 0
        rendered = f"{quantized:,.{decimals}f}"
        return rendered.rstrip("0").rstrip(".") if decimals else rendered
    except (InvalidOperation, ValueError, TypeError):
        return price(value)


def score_out_of_ten(value: Any, *, source_scale: float = 100.0) -> str:
    try:
        score = float(value) / source_scale * 10
    except (TypeError, ValueError):
        return "—"
    return f"{max(0.0, min(10.0, score)):.1f}"


def timeframe_fa(value: str) -> str:
    names = {
        "1m": "۱ دقیقه",
        "3m": "۳ دقیقه",
        "5m": "۵ دقیقه",
        "15m": "۱۵ دقیقه",
        "30m": "۳۰ دقیقه",
        "1h": "۱ ساعت",
        "4h": "۴ ساعت",
        "1d": "۱ روز",
    }
    return names.get(value, escape(value))


def timestamp_fa(value: Any) -> str:
    if value is None:
        return ""
    moment: datetime | None = value if isinstance(value, datetime) else None
    if moment is None and isinstance(value, str):
        try:
            moment = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return escape(value.replace(" UTC", " به‌وقت هماهنگ جهانی"))
    if moment is None:
        return escape(str(value))
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return escape(moment.astimezone(ZoneInfo("Asia/Tehran")).strftime("%Y-%m-%d %H:%M")) + " به‌وقت تهران"


def signal_message(
    *,
    direction: str,
    symbol: str,
    timeframe: str,
    entry_low: Any,
    entry_high: Any,
    targets: list[Any],
    stop: Any,
    risk_reward: Any,
    score: Any,
    issued_at: Any,
    expires_at: Any,
    tick_size: Any = None,
    score_scale: float = 100.0,
    issued_label: str = "زمان صدور",
    candle_close_at: Any = None,
    rr_label: str = "نسبت سود به ضرر (R:R)",
) -> str:
    long = direction.upper() in {"LONG", "BUY"}
    title = "🟢 لانگ بگیر" if long else "🔴 شورت بگیر"
    if entry_low == entry_high:
        entry_text = price_with_tick(entry_low, tick_size)
    else:
        entry_text = f"{price_with_tick(entry_low, tick_size)} – {price_with_tick(entry_high, tick_size)}"
    lines = [
        f"<b>{title}</b>",
        "",
        f"ارز: <b>{symbol_fa(symbol)}</b>",
        f"تایم‌فریم: {timeframe_fa(timeframe)}",
        f"محدوده ورودت: <b>{entry_text}</b>",
    ]
    ordinals = ("۱", "۲", "۳")
    lines.extend(
        f"تارگت {ordinals[index]} (TP{index + 1}): <b>{price_with_tick(target, tick_size)}</b>"
        for index, target in enumerate(targets[:3])
        if target is not None
    )
    if stop is not None:
        lines.append(f"حد بگایی (SL): <b>{price_with_tick(stop, tick_size)}</b>")
    if risk_reward is not None:
        try:
            rr = Decimal(str(risk_reward))
            if rr.is_finite() and rr > 0:
                lines.append(f"{escape(rr_label)}: <b>۱:{price(rr)}</b>")
        except (InvalidOperation, ValueError):
            pass
    if score is not None:
        lines.append(f"امتیاز سیگنال: <b>{score_out_of_ten(score, source_scale=score_scale)} از ۱۰</b>")
    if issued_at is not None:
        lines.append(f"{escape(issued_label)}: {timestamp_fa(issued_at)}")
    if candle_close_at is not None:
        lines.append(f"زمان بسته‌شدن کندل مبنا: {timestamp_fa(candle_close_at)}")
    if expires_at is not None:
        lines.append(f"مهلت ورود تا: {timestamp_fa(expires_at)}")
    return "\n".join(lines)


def signal_outcome(
    *,
    direction: str,
    symbol: str,
    event: str,
    exit_price: Any,
    timeframe: str | None = None,
    realized_pnl: Any = None,
    final: bool = False,
    tick_size: Any = None,
    uncertain_entry: bool = False,
) -> str:
    direction_fa = "لانگ" if direction.upper() in {"LONG", "BUY"} else "شورت"
    normalized = event.upper()
    if normalized.startswith("TP") or normalized in {"TAKE_PROFIT", "WIN"}:
        target = next((digit for digit in "123" if f"TP{digit}" in normalized), "")
        ordinal = {"1": "اول", "2": "دوم", "3": "سوم"}.get(target)
        title = f"✅ تارگت {ordinal} خورد" if ordinal else "✅ تارگت خورد"
        result = "موفق"
    elif normalized in {"STOP_LOSS", "STOPPED", "LOSS", "SL_HIT"}:
        title, result = "❌ حد بگایی (SL) خورد", "ناموفق"
    elif normalized in {"EXPIRED"}:
        title, result = "⌛ مهلت سیگنال تموم شد", "بدون نتیجه"
    elif normalized in {"INVALIDATED", "CANCELLED", "REJECTED"}:
        title, result = "⚠️ سیگنال دیگه معتبر نیست", "بدون نتیجه"
    elif normalized == "ACTIVE":
        title, result = "🔔 قیمت به محدوده ورود رسید", "در حال پیگیری"
    else:
        title, result = "🔔 خبر تازه از سیگنال", "در حال پیگیری"
    suffix = f"\nتایم‌فریم: {timeframe_fa(timeframe)}" if timeframe else ""
    price_label = "قیمت برخورد" if normalized.startswith("TP") else "قیمت خروج"
    lines = [f"<b>{title}</b>", "", f"سیگنال: {direction_fa} <b>{symbol_fa(symbol)}</b>{suffix}"]
    if exit_price is not None:
        lines.append(f"{price_label}: <b>{price_with_tick(exit_price, tick_size)}</b>")
    if realized_pnl is not None:
        pnl_value = Decimal(str(realized_pnl))
        pnl_label = "سود/ضرر نهایی" if final else "سود/ضرر ثبت‌شده توی این مرحله"
        lines.append(f"{pnl_label}: <b>{price(pnl_value)} USDT</b>")
        if final:
            result = "سود" if pnl_value > 0 else "زیان" if pnl_value < 0 else "سربه‌سر"
    if uncertain_entry:
        if normalized.startswith("TP"):
            lines[0] = "<b>🔔 قیمت به محدوده تارگت رسید</b>"
        elif normalized in {"STOP_LOSS", "STOPPED", "LOSS"}:
            lines[0] = "<b>🔔 قیمت به محدوده حد بگایی (SL) رسید</b>"
        lines.append("نتیجه معامله: <b>نامشخص</b>")
        lines.append("⚠️ ترتیب یا زمان ورود از کندل معلوم نیست؛ این پیام فقط برخورد قیمت رو نشون می‌ده.")
    else:
        lines.append(f"نتیجه معامله: <b>{result}</b>")
    return "\n".join(lines)


def _reason_fa(reason: str) -> str:
    import re

    text = reason
    replacements = (
        (r"Swing low confirmed by three right-hand closed candles", "کف نوسانی با سه کندل بسته‌شده تأیید شد"),
        (r"Higher-low market structure", "ساختار کف بالاتره"),
        (r"Latest confirmed structural low", "آخرین کف ساختاری تأییدشده"),
        (r"Previous confirmed swing low used as structure reference", "مقایسه با کف نوسانی قبلی"),
        (r"Lowest low of the prior (\d+) closed candles", r"کمترین قیمت توی \1 کندل بسته‌شده قبلی"),
        (r"Horizontal range boundary with (\d+) lower-zone tests", r"مرز محدوده با \1 بار تست حمایت"),
        (r"Range width ([0-9.]+)%", r"عرض محدوده \1٪"),
        (
            r"New 20-bar low with a close in the upper half of the candle",
            "کف ۲۰ کندلی ثبت شد و کندل توی نیمه بالایی بسته شد",
        ),
        (r"Liquidity sweep below the prior 20-bar low", "جمع‌آوری نقدینگی زیر کف ۲۰ کندل قبلی"),
        (r"Bullish rejection close with rising RSI", "کندل برگشتی صعودی با RSI رو به بالا"),
        (r"Price touched the zone; close location ([0-9.]+)", r"قیمت به محدوده خورد؛ جای بسته‌شدن کندل \1"),
        (
            r"RSI rising: (True|False); rejection candle: (True|False)",
            r"RSI رو به بالا: \1؛ کندل برگشتی: \2",
        ),
        (r"Close is ([0-9.]+)% above the floor zone", r"قیمت \1٪ بالاتر از محدوده کف بسته شد"),
        (r"Closed below the floor and its volatility buffer", "قیمت زیر کف و حاشیه نوسان بسته شد"),
        (r"Floor break is not a buy signal", "شکست کف سیگنال خرید نیست"),
    )
    for pattern, replacement in replacements:
        text = re.sub(pattern, replacement, text)
    if text == reason:
        return "تأیید با رفتار قیمت و کندل‌های بسته‌شده"
    return text.replace("True", "بله").replace("False", "خیر")


def floor_message(
    *,
    symbol: str,
    timeframe: str,
    stage: str,
    current_price: Any,
    floor_low: Any,
    floor_high: Any,
    distance: Any,
    score: Any,
    floor_type: str,
    reasons: list[str] | None = None,
    confirming_timeframes: list[str] | None = None,
) -> str:
    stages = {
        "APPROACHING": ("🔻 قیمت داره به کف نزدیک می‌شه", "قیمت به سطح نزدیکه"),
        "TOUCHED": ("🟠 سطح کف لمس شد", "قیمت به سطح خورده؛ برگشت هنوز تأیید نشده"),
        "PROBABLE_FLOOR": ("🟡 شاید قیمت داره کف می‌سازه", "برگشت قیمت هنوز تأیید نشده"),
        "CONFIRMED_REVERSAL": ("🟢 برگشت از کف تأیید شد", "برگشت با کندل بسته‌شده تأیید شده"),
        "BROKEN": ("⚠️ کف شکست", "این سطح دیگه حمایت نیست"),
    }
    title, status = stages.get(stage, ("🔻 هشدار سطح قیمت", "در حال بررسی"))
    floor_zone = price(floor_low) if floor_low == floor_high else f"{price(floor_low)} تا {price(floor_high)}"
    type_names = {
        "SWING_LOW": "کف نوسانی",
        "STRUCTURAL_FLOOR": "کف ساختاری",
        "RANGE_FLOOR": "کف محدوده",
        "ROLLING_FLOOR": "کف بازه‌ای",
        "NEW_LOW": "کف جدید",
        "POTENTIAL_REVERSAL": "احتمال برگشت",
    }
    multi_timeframe = len(set(confirming_timeframes or [])) > 1
    type_fa = "کف حمایتی چندتایم‌فریمی" if multi_timeframe else type_names.get(floor_type, "سطح حمایتی")
    lines = [
        f"<b>{title}</b>",
        "",
        f"ارز: <b>{symbol_fa(symbol)}</b>",
        f"تایم‌فریم: {timeframe_fa(timeframe)}",
        f"قیمت فعلی: <b>{price(current_price)}</b>",
        f"محدوده کف: <b>{floor_zone}</b>",
        f"فاصله تا کف: <b>{price(distance)}٪</b>",
        f"قدرت سطح: <b>{score_out_of_ten(score)} از ۱۰</b>",
        f"نوع کف: {type_fa}",
    ]
    if stage in {"PROBABLE_FLOOR", "CONFIRMED_REVERSAL"} and reasons:
        lines.extend(["", "چرا این سطح رو دیدم:"])
        lines.extend(f"• {escape(_reason_fa(str(reason)))}" for reason in reasons[:3])
    lines.extend(["", f"وضعیت: {status}"])
    return "\n".join(lines)


def technical_name_fa(value: str) -> str:
    names = {
        "VOLUME_SPIKE": "حجم غیرعادی معاملات",
        "RAPID_5M_MOVE": "جهش سریع ۵ دقیقه‌ای",
        "RAPID_15M_MOVE": "جهش سریع ۱۵ دقیقه‌ای",
        "STALE_MARKET_DATA": "داده بازار قدیمیه",
        "ABNORMAL_24H_MOVE": "تغییر غیرعادی قیمت در ۲۴ ساعت",
        "ABNORMAL_SPREAD": "اختلاف غیرعادی قیمت خرید و فروش",
        "ABNORMAL_FUNDING": "نرخ تأمین مالی غیرعادی",
        "ABNORMAL_OPEN_INTEREST": "تغییر غیرعادی موقعیت‌های باز",
        "ABNORMAL_PRICE_MOVE": "حرکت غیرعادی قیمت",
        "ABNORMAL_VOLUME": "حجم معاملات غیرعادی",
        "MARKET_HIGH_VOLATILITY": "نوسان بالای بازار",
        "MARKET_DATA_STALE": "داده‌های بازار به‌روز نیستن",
        "INFO": "اطلاعات",
        "WARNING": "هشدار",
        "CRITICAL": "بحرانی",
        "LOW": "کم",
        "MEDIUM": "متوسط",
        "HIGH": "زیاد",
    }
    return names.get(value.upper(), "رویداد بازار")


def atl_message(
    *,
    event_type: str,
    symbol: str,
    current_price: Any,
    previous_atl: Any,
    new_atl: Any,
    history_first_at: Any,
    history_complete: bool,
    timeframe: str,
    tick_size: Any = None,
    penetration_low: Any = None,
    verification_reason: str | None = None,
) -> str:
    def fmt(value: Any) -> str:
        return price_with_tick(value, tick_size)

    exhausted_boundary = history_complete and verification_reason == "EXCHANGE_HISTORY_EXHAUSTED"
    if exhausted_boundary:
        history_label = (
            f"تاریخچه تا مرز داده‌های صرافی پیموده شد (از: {timestamp_fa(history_first_at)}؛ "
            "لیستینگ تأیید نشده)"
        )
        floor_label = "کف تاریخچهٔ صرافی"
    elif history_complete:
        history_label = f"تاریخچه بررسی‌شده از: {timestamp_fa(history_first_at)}"
        floor_label = "کف تاریخی"
    else:
        first_seen = timestamp_fa(history_first_at) if history_first_at else "نامشخص"
        history_label = f"پایین‌ترین قیمت در داده‌های موجود از: {first_seen}"
        floor_label = "پایین‌ترین قیمت در داده‌های موجود"
    if event_type == "ATL_NEAR":
        title = (
            "🔻 قیمت داره به کف تاریخچهٔ صرافی نزدیک می‌شه"
            if exhausted_boundary
            else "🔻 قیمت داره به کف تاریخی نزدیک می‌شه"
            if history_complete
            else "🔻 قیمت به پایین‌ترین سطح داده‌های موجود نزدیک می‌شه"
        )
        distance = None
        try:
            distance = (
                (Decimal(str(current_price)) - Decimal(str(previous_atl))) / Decimal(str(previous_atl)) * 100
            )
        except (InvalidOperation, TypeError, ValueError, ZeroDivisionError):
            pass
        lines = [
            f"<b>{title}</b>",
            "",
            f"ارز: <b>{symbol_fa(symbol)}</b>",
            f"قیمت فعلی: <b>{fmt(current_price)}</b>",
            f"{floor_label}: <b>{fmt(previous_atl)}</b>",
        ]
        if distance is not None:
            lines.append(f"فاصله تا کف تاریخی: <b>{price(distance)}٪</b>")
        lines.extend(
            [
                f"تاریخچه: {history_label}",
                f"تایم‌فریم تشخیص: {timeframe_fa(timeframe)}",
                "حواست باشه: قیمت به ATL نزدیکه؛ این هشدار سیگنال خرید نیست.",
            ]
        )
    elif event_type == "ATL_POTENTIAL_BREAK":
        title = (
            "🟡 شاید کف تاریخچهٔ صرافی شکسته باشه"
            if exhausted_boundary
            else "🟡 شاید کف تاریخی شکسته باشه"
            if history_complete
            else "🟡 قیمت زیر پایین‌ترین سطح داده‌های موجود رفته"
        )
        lines = [
            f"<b>{title}</b>",
            "",
            f"ارز: <b>{symbol_fa(symbol)}</b>",
            f"{floor_label} قبلی: <b>{fmt(previous_atl)}</b>",
            f"قیمت فعلی: <b>{fmt(current_price)}</b>",
        ]
        if penetration_low is not None:
            lines.append(f"کمترین قیمت نفوذ: <b>{fmt(penetration_low)}</b>")
        lines.extend(
            [
                f"تاریخچه: {history_label}",
                f"تایم‌فریم تشخیص: {timeframe_fa(timeframe)}",
                "قیمت زیر سطح رفته، ولی شکست هنوز با کندل بسته‌شده تأیید نشده.",
            ]
        )
    else:
        break_pct = None
        try:
            break_pct = (
                (Decimal(str(previous_atl)) - Decimal(str(new_atl))) / Decimal(str(previous_atl)) * 100
            )
        except (InvalidOperation, TypeError, ValueError, ZeroDivisionError):
            pass
        title = (
            "🚨 پایین‌ترین قیمت جدید در تاریخچهٔ صرافی ثبت شد"
            if exhausted_boundary
            else "🚨 کف تاریخی جدید (ATL) ثبت شد"
            if history_complete
            else "🚨 پایین‌ترین قیمت جدید توی داده‌های موجود ثبت شد"
        )
        lines = [
            f"<b>{title}</b>",
            "",
            f"ارز: <b>{symbol_fa(symbol)}</b>",
            f"قیمت فعلی: <b>{fmt(current_price)}</b>",
            f"کف تاریخی قبلی: <b>{fmt(previous_atl)}</b>",
            f"کف تاریخی جدید: <b>{fmt(new_atl)}</b>",
        ]
        if break_pct is not None:
            lines.append(f"میزان شکست کف قبلی: <b>{price(break_pct)}٪</b>")
        lines.extend(
            [
                f"تاریخچه: {history_label}",
                f"تایم‌فریم تشخیص: {timeframe_fa(timeframe)}",
                "کف جدید ثبت شد؛ این به‌تنهایی نشونه برگشت صعودی نیست.",
            ]
        )
    return "\n".join(lines)


def market_message(title: str, lines: list[str]) -> str:
    return f"<b>{escape(title)}</b>\n\n" + "\n".join(escape(line) for line in lines[:8])
