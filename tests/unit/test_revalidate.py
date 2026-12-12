from __future__ import annotations

import importlib.util
from datetime import UTC, datetime
from pathlib import Path

import pytest

_PATH = Path(__file__).resolve().parents[2] / "scripts" / "revalidate.py"
_spec = importlib.util.spec_from_file_location("revalidate", _PATH)
assert _spec and _spec.loader
rv = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(rv)


def test_parse_ts_handles_psql_offset_formats() -> None:
    assert rv.parse_ts("2026-11-03 00:00:00+00") == datetime(2026, 11, 3, tzinfo=UTC)
    assert rv.parse_ts("2026-11-03 00:00:00+00:00") == datetime(2026, 11, 3, tzinfo=UTC)
    assert rv.parse_ts("2026-11-03 00:00:00") == datetime(2026, 11, 3, tzinfo=UTC)


def test_parse_coverage_reads_first_last_and_count() -> None:
    cov = rv.parse_coverage("15m|2026-11-03 00:00:00+00|2026-12-11 23:45:00+00|12345\n")
    assert cov is not None
    assert cov["first"] == datetime(2026, 11, 3, tzinfo=UTC)
    assert cov["bars"] == 12345
    assert rv.parse_coverage("") is None


def test_coverage_warning_when_window_reaches_before_data() -> None:
    cov = {"first": datetime(2026, 11, 3, tzinfo=UTC), "last": datetime(2026, 12, 11, tzinfo=UTC), "bars": 1}
    assert "بازهٔ درخواستی" in rv.coverage_warning(cov, "2026-07-01")
    assert rv.coverage_warning(cov, "2026-11-10") is None
    assert rv.coverage_warning(cov, None) is None
    assert "هیچ کندلی" in rv.coverage_warning(None, None)


def test_validate_date_rejects_bad_input() -> None:
    assert rv.validate_date("2026-12-01", "--since") == "2026-12-01"
    with pytest.raises(SystemExit):
        rv.validate_date("2026/12/01", "--since")
    with pytest.raises(SystemExit):
        rv.validate_date("2026-13-40", "--since")


def _report(n: int, train_exp: float, train_pf: float, val_exp: float, oos_exp: float) -> dict:
    def sec(exp: float, pf: float, signals: int) -> dict:
        return {"signals": signals, "expectancy_r_net": exp, "profit_factor": pf, "win_rate": 0.3}

    return {
        "overall": {
            "signals": n,
            "expectancy_r_net": 0.2,
            "profit_factor": 1.2,
            "win_rate": 0.3,
            "max_drawdown_r": 10.0,
            "censored": 2,
        },
        "splits": {
            "train": sec(train_exp, 1.4 if train_exp > 0 else 0.7, n // 2),
            "val": sec(val_exp, 1.3 if val_exp > 0 else 0.8, n // 4),
            "oos": sec(oos_exp, 1.3 if oos_exp > 0 else 0.8, n // 4),
        },
    }


def test_verdict_insufficient_stable_unstable() -> None:
    assert rv.verdict(_report(20, 0.5, 1.4, 0.5, 0.5))[0] == "INSUFFICIENT"
    assert rv.verdict(_report(400, 0.5, 1.4, 0.4, 0.3))[0] == "STABLE"
    assert rv.verdict(_report(400, -0.1, 0.7, 0.4, 0.3))[0] == "UNSTABLE"
    assert rv.verdict(_report(400, 0.5, 1.4, -0.4, -0.3))[0] == "UNSTABLE"
    # the live-run pattern that exposed the old rule: strong val, failing oos -> must NOT be STABLE
    label, reason = rv.verdict(_report(679, 0.514, 1.467, 1.25, -0.286))
    assert label == "UNSTABLE"
    assert "oos" in reason and "val" not in reason.split(":")[-1]


def test_build_command_gated_vs_ungated_and_window_flags() -> None:
    gated = rv.build_command(
        script_dir=Path("/opt/titan/scripts"),
        preset="live-gated",
        tf="15m",
        tag="t",
        since="2026-12-01",
        until="2026-12-13",
        out_dir="/tmp/x",
    )
    ungated = rv.build_command(
        script_dir=Path("/opt/titan/scripts"),
        preset="live-ungated",
        tf="15m",
        tag="t",
        since=None,
        until=None,
        out_dir="/tmp/x",
    )
    assert "--min-net-rr" in gated and gated[gated.index("--min-net-rr") + 1] == "6"
    assert gated[gated.index("--skip-hours") + 1] == "4,23"
    assert gated[gated.index("--skip-weekdays") + 1] == "0"
    assert gated[gated.index("--since") + 1] == "2026-12-01"
    assert "--min-net-rr" not in ungated and "--skip-hours" not in ungated
    assert "--since" not in ungated
    assert "--no-time-expiry" in gated and "--no-time-expiry" in ungated
    assert gated[gated.index("--tf") + 1] == "15m"


def test_markdown_contains_verdict_coverage_and_disclaimer() -> None:
    cov = {
        "first": datetime(2026, 11, 3, tzinfo=UTC),
        "last": datetime(2026, 12, 11, tzinfo=UTC),
        "bars": 999,
    }
    text = rv.build_markdown(
        preset="live-gated",
        tag="t",
        since="2026-11-01",
        until=None,
        coverage=cov,
        warning="⚠️ هشدار نمونه",
        summary={"1.0": _report(400, 0.5, 1.4, 0.4, 0.3)},
    )
    assert "پیش‌تنظیم `live-gated`" in text
    assert "**حکم: STABLE**" in text
    assert "999" in text
    assert "⚠️ هشدار نمونه" in text
    assert "اثبات سودآوری نیست" in text
    assert "| oos |" in text
