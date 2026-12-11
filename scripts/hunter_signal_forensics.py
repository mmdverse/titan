#!/usr/bin/env python3
"""Winner/loser forensics over a battery per-signal dump (stdlib only).

Usage (prod host):
    python3 /opt/titan/scripts/hunter_signal_forensics.py \
        --signals /opt/titan/data/research/battery-15m_conf_none_noexp-signals-1.6.csv \
        --ref /opt/titan/data/research/battery-15m-btcref.csv

Selection rule (anti-overfit): a cut is PROMISING only if avgR improves on
TRAIN *and* on the pooled val+oos window — never trust a cut that only works
on the window that suggested it. Only PRE-ENTRY features are cut candidates.
"""

from __future__ import annotations

import argparse
import os
import sys

REPO = os.environ.get("TITAN_REPO", "/opt/titan")
sys.path.insert(0, os.path.join(REPO, "src"))

from titan.hunter.validation.forensics import (  # noqa: E402
    annotate_btc,
    evaluate_cut,
    load_ref_series,
    load_signal_rows,
    score_with_splits,
    split_bounds_ms,
)

CATEGORICAL = ("pa_setup", "style", "target_basis", "direction",
               "session", "hour_utc", "weekday_utc", "btc_aligned")


def _fmt(s: dict) -> str:
    return f"n={s['n']:>5} wr={s['wr']} pf={s['pf']} avgR={s['avgR']}"


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--signals", required=True, help="per-signal dump CSV")
    ap.add_argument("--ref", default="", help="BTC reference series CSV")
    ap.add_argument("--costs", type=float, default=0.1825)
    ap.add_argument("--min-n", type=int, default=30)
    args = ap.parse_args()

    rows = load_signal_rows(args.signals)
    if args.ref and os.path.exists(args.ref):
        annotate_btc(rows, *load_ref_series(args.ref))
    else:
        for r in rows:
            r["btc_ret24"] = None
            r["btc_aligned"] = None
    for r in rows:
        h = r["hour_utc"]
        r["session"] = ("asia" if h < 8 else "eu" if h < 14
                        else "us" if h < 22 else "late")

    bounds = split_bounds_ms(rows)
    base = score_with_splits(rows, bounds, args.costs)
    print(f"[baseline] {args.signals} total={len(rows)}")
    for name in ("overall", "train", "val", "oos", "val+oos"):
        print(f"  {name:>8}: {_fmt(base[name])}")

    for dim in CATEGORICAL:
        buckets: dict[str, list] = {}
        for r in rows:
            buckets.setdefault(str(r[dim]), []).append(r)
        print(f"\n[{dim}]")
        for key in sorted(buckets, key=lambda k: -len(buckets[k])):
            sub = buckets[key]
            if len(sub) < args.min_n:
                continue
            s = score_with_splits(sub, bounds, args.costs)
            print(f"  {key:>10} | {_fmt(s['overall'])} | train_avgR={s['train']['avgR']} "
                  f"val_avgR={s['val']['avgR']} oos_avgR={s['oos']['avgR']}")

    cuts: list[tuple[str, object]] = []
    for dim in CATEGORICAL:
        for key in {str(r[dim]) for r in rows}:
            if sum(1 for r in rows if str(r[dim]) == key) < args.min_n:
                continue
            cuts.append((f"drop {dim}={key}", lambda r, d=dim, k=key: str(r[d]) != k))
    for c in (0.3, 0.4, 0.5, 0.6):
        cuts.append((f"move_consumed<={c}", lambda r, c=c: r["move_consumed_at_entry"] <= c))
    for c in (3, 4, 5, 6, 7):
        cuts.append((f"net_rr>={c}", lambda r, c=c: r["planned_net_rr"] >= c))
    for c in (0.5, 1.0, 1.5, 2.0):
        cuts.append((f"risk_pct<={c}", lambda r, c=c: r["risk_pct"] <= c))
        cuts.append((f"risk_pct>={c}", lambda r, c=c: r["risk_pct"] >= c))
    cuts.append(("btc_aligned only", lambda r: r["btc_aligned"] is True))

    print("\n[candidate cuts] (PROMISING = train AND val+oos avgR both improve)")
    base_tr = base["train"]["avgR"] or 0.0
    base_vo = base["val+oos"]["avgR"] or 0.0
    results = []
    for label, keep in cuts:
        ev = evaluate_cut(rows, keep, bounds, args.costs, label)
        tr = ev["train"]["avgR"] or 0.0
        vo = ev["val+oos"]["avgR"] or 0.0
        verdict = ("PROMISING" if tr > base_tr and vo > base_vo
                   and ev["overall"]["n"] >= args.min_n else "")
        results.append((vo, tr, ev, verdict))
    for vo, tr, ev, verdict in sorted(results, key=lambda x: -x[0]):
        o = ev["overall"]
        print(f"  {ev['label']:<28} keep={o['n']:>5} (drop {ev['dropped']:>5}) "
              f"pf={o['pf']} avgR={o['avgR']} train={tr} val+oos={vo} {verdict}")


if __name__ == "__main__":
    main()
