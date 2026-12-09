"""Exploratory overlapping-window OHLC event counts from an existing CSV.

CSV must be one contract, sorted by open_time, with columns open_time, open,
high, low, close. No trading or database access. The bar open is a historical
reference, not a fill; counts are not independent episodes or prediction scores.
"""

import argparse
import csv
import json
from datetime import datetime, timedelta

from titan.modules.premove.events import Candle, label_future


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("csv_path")
    p.add_argument("--bar-minutes", type=int, required=True)
    p.add_argument("--horizon-minutes", type=int, required=True)
    args = p.parse_args()
    duration, horizon = timedelta(minutes=args.bar_minutes), timedelta(minutes=args.horizon_minutes)
    if duration <= timedelta(0) or horizon <= timedelta(0) or horizon % duration:
        p.error("durations must be positive and horizon divisible by bar duration")
    with open(args.csv_path, newline="", encoding="utf8") as f:
        bars = [
            Candle(
                datetime.fromisoformat(r["open_time"]),
                *[float(r[k]) for k in ("open", "high", "low", "close")],
            )
            for r in csv.DictReader(f)
        ]
    n = horizon // duration
    summary = {}
    for threshold in (0.05, 0.10, 0.20, 0.50):
        counts = {"valid_windows": 0, "invalid_windows": 0, "up_hit": 0, "down_hit": 0, "ambiguous_first": 0}
        for i in range(max(0, len(bars) - n + 1)):
            window = bars[i : i + n]
            try:
                result = label_future(
                    window,
                    decision_time=window[0].open_time,
                    bar_duration=duration,
                    horizon=horizon,
                    reference_price=window[0].open,
                    threshold=threshold,
                )
            except ValueError:
                counts["invalid_windows"] += 1
                continue
            counts["valid_windows"] += 1
            counts["up_hit"] += result.up_hit
            counts["down_hit"] += result.down_hit
            counts["ambiguous_first"] += result.first_touch == "AMBIGUOUS"
        summary[str(threshold)] = counts
    print(
        json.dumps(
            {
                "source_rows": len(bars),
                "bar_minutes": args.bar_minutes,
                "horizon_minutes": args.horizon_minutes,
                "windows_overlap": True,
                "reference": "historical open, not guaranteed executable",
                "counts": summary,
            },
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
