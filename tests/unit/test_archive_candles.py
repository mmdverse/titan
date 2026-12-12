from __future__ import annotations

import importlib.util
from datetime import date
from pathlib import Path

import pytest

_PATH = Path(__file__).resolve().parents[2] / "scripts" / "archive_candles.py"
_spec = importlib.util.spec_from_file_location("archive_candles", _PATH)
assert _spec and _spec.loader
ac = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ac)


def test_sql_is_one_utc_day_and_closed_bars_only() -> None:
    sql = ac.build_sql("15m", date(2026, 12, 10))
    assert "mc.timeframe = '15m'" in sql
    assert "mc.is_closed" in sql
    assert "'2026-12-10 00:00:00+00'" in sql
    assert "'2026-12-11 00:00:00+00'" in sql
    assert sql.rstrip().endswith("ORDER BY c.symbol, mc.open_time")


@pytest.mark.parametrize("bad", ["15m' OR '1'='1", "2h", "", "1d"])
def test_sql_rejects_unexpected_timeframes(bad: str) -> None:
    with pytest.raises(ValueError):
        ac.build_sql(bad, date(2026, 12, 10))


def test_days_between_end_is_exclusive() -> None:
    days = ac.days_between(date(2026, 12, 9), date(2026, 12, 12))
    assert days == [date(2026, 12, 9), date(2026, 12, 10), date(2026, 12, 11)]
    assert ac.days_between(date(2026, 12, 12), date(2026, 12, 9)) == []


def test_day_path_layout(tmp_path: Path) -> None:
    assert ac.day_path(tmp_path, "15m", date(2026, 12, 10)) == tmp_path / "15m" / "2026-12-10.csv.gz"


def test_existing_day_file_is_skipped_without_touching_db(tmp_path: Path, monkeypatch) -> None:
    target = ac.day_path(tmp_path, "15m", date(2026, 12, 10))
    target.parent.mkdir(parents=True)
    target.write_bytes(b"")

    def boom(*args, **kwargs):  # any DB call would be a bug for an already archived day
        raise AssertionError("psql must not run for an archived day")

    monkeypatch.setattr(ac.subprocess, "Popen", boom)
    assert ac.archive_day("15m", date(2026, 12, 10), tmp_path) == ("SKIPPED", 0)


def test_future_end_is_refused() -> None:
    with pytest.raises(SystemExit):
        ac.main(["--end", "2999-01-01", "--start", "2999-01-01", "--out-dir", "/tmp/nope"])
