"""Centralized Persian Telegram message templates; independent of signal logic."""

from __future__ import annotations

from decimal import Decimal, InvalidOperation
from html import escape
from typing import Any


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
    rendered = f"{number:,.{places}f}".rstrip("0").rstrip(".")
    return rendered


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


def signal_message(
    *, direction: str, symbol: str, entry: Any, target: Any, stop: Any, score: Any, score_scale: float = 100.0
) -> str:
    long = direction.upper() in {"LONG", "BUY"}
    title = "🟢 موقعیت لانگ" if long else "🔴 موقعیت شورت"
    return (
        f"<b>{title}</b>\n\n"
        f"ارز: <b>{symbol_fa(symbol)}</b>\n"
        f"نقطه ورود: <b>{price(entry)}</b>\n"
        f"نقطه خروج (TP): <b>{price(target)}</b>\n"
        f"حد ضرر (SL): <b>{price(stop)}</b>\n"
        f"اعتبار سیگنال: <b>{score_out_of_ten(score, source_scale=score_scale)} از ۱۰</b>"
    )


def signal_outcome(
    *, direction: str, symbol: str, event: str, exit_price: Any, timeframe: str | None = None
) -> str:
    direction_fa = "لانگ" if direction.upper() in {"LONG", "BUY"} else "شورت"
    normalized = event.upper()
    if normalized.startswith("TP") or normalized in {"TAKE_PROFIT", "WIN"}:
        target = next((digit for digit in "123" if f"TP{digit}" in normalized), "")
        ordinal = {"1": "اول", "2": "دوم", "3": "سوم"}.get(target)
        title = f"✅ حد سود {ordinal} فعال شد" if ordinal else "✅ حد سود فعال شد"
        result = "موفق"
    elif normalized in {"STOP_LOSS", "STOPPED", "LOSS"}:
        title, result = "❌ حد ضرر فعال شد", "ناموفق"
    elif normalized in {"EXPIRED"}:
        title, result = "⌛ سیگنال منقضی شد", "بدون نتیجه"
    elif normalized in {"INVALIDATED", "CANCELLED", "REJECTED"}:
        title, result = "⚠️ سیگنال باطل شد", "بدون نتیجه"
    elif normalized == "ACTIVE":
        title, result = "🔔 محدوده ورود فعال شد", "در حال پیگیری"
    else:
        title, result = "🔔 به‌روزرسانی سیگنال", "در حال پیگیری"
    suffix = f"\nتایم‌فریم: {timeframe_fa(timeframe)}" if timeframe else ""
    return (
        f"<b>{title}</b>\n\n"
        f"سیگنال: {direction_fa} <b>{symbol_fa(symbol)}</b>{suffix}\n"
        f"قیمت خروج: <b>{price(exit_price)}</b>\n"
        f"نتیجه: <b>{result}</b>"
    )


def _reason_fa(reason: str) -> str:
    import re

    text = reason
    replacements = (
        (r"Swing low confirmed by three right-hand closed candles", "کف نوسانی با تأیید سه کندل بسته‌شده"),
        (r"Higher-low market structure", "ساختار کف بالاتر"),
        (r"Latest confirmed structural low", "آخرین کف ساختاری تأییدشده"),
        (r"Previous confirmed swing low used as structure reference", "مقایسه با کف نوسانی قبلی"),
        (r"Lowest low of the prior (\d+) closed candles", r"کمترین قیمت در \1 کندل بسته‌شدهٔ قبلی"),
        (r"Horizontal range boundary with (\d+) lower-zone tests", r"مرز افقی محدوده با \1 آزمون حمایتی"),
        (r"Range width ([0-9.]+)%", r"عرض محدوده \1٪"),
        (
            r"New 20-bar low with a close in the upper half of the candle",
            "ثبت کف ۲۰ کندلی و بسته‌شدن در نیمهٔ بالایی کندل",
        ),
        (r"Liquidity sweep below the prior 20-bar low", "جمع‌آوری نقدینگی زیر کف ۲۰ کندلی قبلی"),
        (r"Bullish rejection close with rising RSI", "کندل برگشتی صعودی همراه با افزایش شاخص قدرت نسبی"),
        (r"Price touched the zone; close location ([0-9.]+)", r"قیمت محدوده را لمس کرد؛ محل بسته‌شدن کندل \1"),
        (
            r"RSI rising: (True|False); rejection candle: (True|False)",
            r"شاخص قدرت نسبی رو به افزایش: \1؛ کندل برگشتی: \2",
        ),
        (r"Close is ([0-9.]+)% above the floor zone", r"بسته‌شدن قیمت \1٪ بالاتر از محدوده کف"),
        (r"Closed below the floor and its volatility buffer", "قیمت زیر سطح کف و حاشیهٔ نوسان بسته شد"),
        (r"Floor break is not a buy signal", "شکست کف سیگنال خرید نیست"),
    )
    for pattern, replacement in replacements:
        text = re.sub(pattern, replacement, text)
    if text == reason:
        return "تأیید بر اساس رفتار قیمت و دادهٔ کندل‌های بسته‌شده"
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
        "APPROACHING": ("🔻 هشدار نزدیک‌شدن به کف قیمت", "نزدیک‌شدن به سطح"),
        "TOUCHED": ("🟠 سطح کف لمس شد", "سطح لمس شده؛ برگشت تأیید نشده است"),
        "PROBABLE_FLOOR": ("🟡 احتمال تشکیل کف قیمت", "هنوز برگشت قیمت تأیید نشده است"),
        "CONFIRMED_REVERSAL": ("🟢 برگشت از کف تأیید شد", "برگشت بر اساس کندل بسته‌شده تأیید شده است"),
        "BROKEN": ("⚠️ سطح کف شکسته شد", "این سطح دیگر حمایت محسوب نمی‌شود"),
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
        lines.extend(["", "دلایل شناسایی:"])
        lines.extend(f"• {escape(_reason_fa(str(reason)))}" for reason in reasons[:3])
    lines.extend(["", f"وضعیت: {status}"])
    return "\n".join(lines)


def technical_name_fa(value: str) -> str:
    names = {
        "STALE_MARKET_DATA": "دادهٔ بازار کهنه است",
        "ABNORMAL_24H_MOVE": "تغییر غیرعادی قیمت در ۲۴ ساعت",
        "ABNORMAL_SPREAD": "اختلاف غیرعادی قیمت خرید و فروش",
        "ABNORMAL_FUNDING": "نرخ تأمین مالی غیرعادی",
        "ABNORMAL_OPEN_INTEREST": "تغییر غیرعادی موقعیت‌های باز",
        "ABNORMAL_PRICE_MOVE": "حرکت غیرعادی قیمت",
        "ABNORMAL_VOLUME": "حجم معاملات غیرعادی",
        "MARKET_HIGH_VOLATILITY": "نوسان بالای بازار",
        "MARKET_DATA_STALE": "داده‌های بازار به‌روز نیستند",
        "INFO": "اطلاعات",
        "WARNING": "هشدار",
        "CRITICAL": "بحرانی",
        "LOW": "کم",
        "MEDIUM": "متوسط",
        "HIGH": "زیاد",
    }
    return names.get(value.upper(), "رویداد بازار")


def market_message(title: str, lines: list[str]) -> str:
    return f"<b>{escape(title)}</b>\n\n" + "\n".join(escape(line) for line in lines[:8])
