#!/usr/bin/env python3
"""One-command Hunter revalidation on accumulated Production data.

Run on the Production host (stdlib only). It:
1. reports the REAL candle coverage for the timeframe (first/last bar) and warns when the
   requested window reaches further back than the data;
2. runs the validation battery with a named preset (the live policy or its ungated baseline);
3. writes a Persian Markdown report with overall KPIs, time-split stability and a verdict.

Examples (on the host):
    python3 /opt/titan/scripts/revalidate.py --preset live-gated --since 2026-12-01 --until 2026-12-13
    python3 /opt/titan/scripts/revalidate.py --preset live-gated --detach     # long runs: background

Verdict rules (anti-overfit, same spirit as forensics):
- INSUFFICIENT: fewer than MIN_SIGNALS scored signals.
- STABLE: expectancy > 0 AND profit factor > 1 in train AND in val+oos combined.
- UNSTABLE: otherwise (including any split that is negative).
Nothing here is a trading instruction; a STABLE verdict on a short window is not proof.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

DEFAULT_OUT_DIR = "/opt/titan/data/research"
DB_CONTAINER = "titan-postgres-1"
MIN_SIGNALS = 100

# Presets mirror the owner-approved live policy (see docs/ops_FA.md).
PRESETS: dict[str, dict[str, Any]] = {
    "live-gated": {
        "tf": "15m",
        "args": [
            "--entry-style",
            "confirmation",
            "--management",
            "none",
            "--no-time-expiry",
            "--dump-signals",
            "--min-net-rr",
            "6",
            "--skip-hours",
            "4,23",
            "--skip-weekdays",
            "0",
        ],
    },
    "live-ungated": {
        "tf": "15m",
        "args": [
            "--entry-style",
            "confirmation",
            "--management",
            "none",
            "--no-time-expiry",
            "--dump-signals",
        ],
    },
}

TF_RE = re.compile(r"^[0-9]+[mh]$")
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def validate_date(value: str | None, name: str) -> str | None:
    if value is None:
        return None
    if not DATE_RE.match(value):
        raise SystemExit(f"{name} must be YYYY-MM-DD, got {value!r}")
    try:
        datetime.strptime(value, "%Y-%m-%d")  # rejects impossible dates such as 2026-13-40
    except ValueError as exc:
        raise SystemExit(f"{name} is not a valid date: {value!r}") from exc
    return value


def parse_ts(raw: str) -> datetime:
    """Parse psql timestamps such as ``2026-11-03 00:00:00+00`` into aware UTC datetimes."""
    text = raw.strip().replace(" ", "T")
    if re.search(r"[+-]\d{2}$", text):
        text += ":00"  # ``+00`` -> ``+00:00`` for fromisoformat
    value = datetime.fromisoformat(text)
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def parse_coverage(psql_csv: str) -> dict[str, Any] | None:
    """Parse one `timeframe|min|max|count` line from psql -At output."""
    for line in psql_csv.strip().splitlines():
        parts = line.split("|") if "|" in line else line.split(",")
        if len(parts) != 4 or not parts[1].strip():
            continue
        return {"first": parse_ts(parts[1]), "last": parse_ts(parts[2]), "bars": int(parts[3])}
    return None


def coverage_warning(coverage: dict[str, Any] | None, since: str | None) -> str | None:
    if coverage is None:
        return "هیچ کندلی برای این تایم‌فریم در دیتابیس نیست؛ اعتبارسنجی ممکن نیست."
    if since is None:
        return None
    since_dt = datetime.strptime(since, "%Y-%m-%d").replace(tzinfo=UTC)
    if since_dt < coverage["first"]:
        return (
            f"⚠️ بازهٔ درخواستی از {since} شروع می‌شود، اما داده از "
            f"{coverage['first']:%Y-%m-%d %H:%M} UTC است. بخش قبل از آن در نتیجه نیست."
        )
    return None


def fetch_coverage(tf: str) -> dict[str, Any] | None:
    if not TF_RE.match(tf):
        raise SystemExit(f"bad timeframe {tf!r}")
    sql = (
        "SELECT timeframe, min(open_time), max(open_time), count(*) "
        f"FROM market_candles WHERE timeframe = '{tf}' GROUP BY timeframe"
    )
    completed = subprocess.run(
        ["docker", "exec", DB_CONTAINER, "psql", "-U", "titan", "-d", "titan", "-At", "-F", "|", "-c", sql],
        capture_output=True,
        text=True,
        timeout=300,
        check=False,
    )
    if completed.returncode != 0:
        raise SystemExit(f"coverage query failed: {completed.stderr.strip()[:300]}")
    return parse_coverage(completed.stdout)


def verdict(report: dict[str, Any]) -> tuple[str, str]:
    overall = report.get("overall", {}) or {}
    n = int(overall.get("signals") or 0)
    if n < MIN_SIGNALS:
        return "INSUFFICIENT", f"تعداد سیگنال کم است (n={n} < {MIN_SIGNALS})"
    splits = report.get("splits", {}) or {}
    train = splits.get("train", {}) or {}
    rest_pf_ok = _split_ok(splits.get("val", {}), splits.get("oos", {}))
    train_ok = _ok(train)
    if train_ok and rest_pf_ok:
        return "STABLE", "train و val+oos هر دو انتظار مثبت و PF>1 دارند (هنوز اثبات نیست)"
    return "UNSTABLE", "حداقل یکی از بخش‌های train یا val+oos منفی یا بدون برتری است"


def _ok(section: dict[str, Any]) -> bool:
    exp = section.get("expectancy_r_net")
    pf = section.get("profit_factor")
    return exp is not None and pf is not None and exp > 0 and pf > 1


def _split_ok(val: dict[str, Any], oos: dict[str, Any]) -> bool:
    # combined expectancy weighted by signal count
    n_val = int(val.get("signals") or 0)
    n_oos = int(oos.get("signals") or 0)
    if n_val + n_oos == 0:
        return False
    e_val = float(val.get("expectancy_r_net") or 0.0)
    e_oos = float(oos.get("expectancy_r_net") or 0.0)
    exp = (e_val * n_val + e_oos * n_oos) / (n_val + n_oos)
    gross_ok = (val.get("profit_factor") or 0) > 1 or (oos.get("profit_factor") or 0) > 1
    return exp > 0 and gross_ok


def _fmt(value: Any, digits: int = 3) -> str:
    if value is None:
        return "—"
    if isinstance(value, float):
        return f"{value:.{digits}f}"
    return str(value)


def build_markdown(
    *,
    preset: str,
    tag: str,
    since: str | None,
    until: str | None,
    coverage: dict[str, Any] | None,
    warning: str | None,
    summary: dict[str, Any],
) -> str:
    lines = [
        f"# بازاعتبارسنجی Hunter — پیش‌تنظیم `{preset}`",
        "",
        f"- برچسب: `{tag}`",
        f"- بازهٔ درخواستی (UTC): {since or 'ابتدای داده'} تا {until or 'انتهای داده'}",
    ]
    if coverage:
        lines.append(
            f"- پوشش واقعی داده: {coverage['first']:%Y-%m-%d %H:%M} تا {coverage['last']:%Y-%m-%d %H:%M} UTC "
            f"({coverage['bars']:,} کندل)"
        )
    if warning:
        lines += ["", warning]
    lines += ["", "> ℹ️ نتیجهٔ بک‌تست است؛ اثبات سودآوری نیست. RR≥۱:۴ اثبات نشده است.", ""]

    for vr, report in summary.items():
        overall = report.get("overall", {}) or {}
        label, reason = verdict(report)
        lines += [
            f"## حجم‌فیلتر {vr}",
            "",
            f"**حکم: {label}** — {reason}",
            "",
            "| شاخص | مقدار |",
            "|---|---|",
            f"| سیگنال (n) | {_fmt(overall.get('signals'), 0)} |",
            f"| سیگنال سانسورشده (باز در پایان داده) | {_fmt(overall.get('censored'), 0)} |",
            f"| نرخ برد | {_fmt(overall.get('win_rate'), 4)} |",
            f"| Profit Factor | {_fmt(overall.get('profit_factor'))} |",
            f"| Expectancy خالص (R) | {_fmt(overall.get('expectancy_r_net'))} |",
            f"| Max Drawdown (R) | {_fmt(overall.get('max_drawdown_r'))} |",
            "",
            "### پایداری زمانی (train / val / oos)",
            "",
            "| بخش | n | PF | Expectancy خالص (R) |",
            "|---|---|---|---|",
        ]
        for name in ("train", "val", "oos"):
            sec = (report.get("splits", {}) or {}).get(name, {}) or {}
            lines.append(
                f"| {name} | {_fmt(sec.get('signals'), 0)} | {_fmt(sec.get('profit_factor'))} | "
                f"{_fmt(sec.get('expectancy_r_net'))} |"
            )
        lines.append("")
    return "\n".join(lines)


def build_command(
    *, script_dir: Path, preset: str, tf: str, tag: str, since: str | None, until: str | None, out_dir: str
) -> list[str]:
    cmd = [
        sys.executable,
        str(script_dir / "hunter_validation_battery.py"),
        "--tf",
        tf,
        "--out-dir",
        out_dir,
        "--tag",
        tag,
        *PRESETS[preset]["args"],
    ]
    if since:
        cmd += ["--since", since]
    if until:
        cmd += ["--until", until]
    return cmd


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="One-command Hunter revalidation (Production host).")
    parser.add_argument("--preset", choices=sorted(PRESETS), default="live-gated")
    parser.add_argument("--since", help="window start, UTC date YYYY-MM-DD (inclusive)")
    parser.add_argument("--until", help="window end, UTC date YYYY-MM-DD (exclusive)")
    parser.add_argument("--out-dir", default=DEFAULT_OUT_DIR)
    parser.add_argument("--tag", default="", help="run tag; default derived from preset and window")
    parser.add_argument("--coverage-only", action="store_true", help="print data coverage and exit")
    parser.add_argument("--detach", action="store_true", help="run in background; log to <out-dir>/<tag>.log")
    parser.add_argument(
        "--report-only",
        action="store_true",
        help="skip the battery; rebuild the report from an existing summary",
    )
    args = parser.parse_args(argv)

    since = validate_date(args.since, "--since")
    until = validate_date(args.until, "--until")
    tf = PRESETS[args.preset]["tf"]
    coverage = fetch_coverage(tf)
    warning = coverage_warning(coverage, since)
    if coverage:
        print(
            f"[coverage] {tf}: {coverage['first']:%Y-%m-%d %H:%M} → {coverage['last']:%Y-%m-%d %H:%M} UTC, "
            f"{coverage['bars']:,} bars"
        )
    if warning:
        print(warning)
    if args.coverage_only:
        return 0

    tag = args.tag or f"{args.preset}-{since or 'start'}-{until or 'end'}".replace(":", "")
    script_dir = Path(__file__).resolve().parent
    cmd = build_command(
        script_dir=script_dir,
        preset=args.preset,
        tf=tf,
        tag=tag,
        since=since,
        until=until,
        out_dir=args.out_dir,
    )
    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    if args.detach:
        # The child runs this same script without --detach, so battery AND report both finish.
        child_argv = [a for a in (argv if argv is not None else sys.argv[1:]) if a != "--detach"]
        log = out_dir / f"revalidate-{tag}.log"
        with open(log, "w", encoding="utf-8") as fh:
            proc = subprocess.Popen(  # noqa: S603 - fixed argv, no shell
                [sys.executable, str(Path(__file__).resolve()), *child_argv],
                stdout=fh,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
        print(f"[detached] pid={proc.pid} log={log}")
        return 0

    summary_path = out_dir / f"battery-{tf}{tag}-summary.json"
    if not args.report_only:
        completed = subprocess.run(cmd, check=False)  # noqa: S603 - fixed argv, no shell
        if completed.returncode != 0:
            print(f"[error] battery exited with {completed.returncode}")
            return completed.returncode
    if not summary_path.exists():
        print(f"[error] summary not found: {summary_path}")
        return 1
    summary = json.loads(summary_path.read_text(encoding="utf-8"))
    report_path = out_dir / f"revalidate-{tag}.md"
    report_path.write_text(
        build_markdown(
            preset=args.preset,
            tag=tag,
            since=since,
            until=until,
            coverage=coverage,
            warning=warning,
            summary=summary,
        ),
        encoding="utf-8",
    )
    print(f"[report] {report_path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
