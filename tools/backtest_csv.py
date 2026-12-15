#!/usr/bin/env python3
"""Backtest af planlæggeren mod en CSV med timedata.

Kolonner (én række pr. time): ``start`` (ISO eller epoch), ``q`` (faktisk rumvarme kWh), ``need``
(varme der skulle til for at holde basistemperaturen, kWh – brug q hvis ukendt), ``cop`` og ``price``
(kr/kWh el). Døgn med under 20 gyldige timer springes over.

    python3 tools/backtest_csv.py data.csv --cap 8 --lo -2 --hi 3 --qmax 9 [--comfort 0.4]
"""
import argparse, csv, importlib, sys, types
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

PKG = Path(__file__).resolve().parent.parent / "custom_components" / "vaillant_smartstyring"
pkg = types.ModuleType("vs"); pkg.__path__ = [str(PKG)]; sys.modules["vs"] = pkg
B = importlib.import_module("vs.backtest")


def ts(v):
    try:
        return datetime.fromtimestamp(float(v), timezone.utc)
    except ValueError:
        return datetime.fromisoformat(v)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("csv"); ap.add_argument("--cap", type=float, default=8); ap.add_argument("--a", type=float, default=0.3)
    ap.add_argument("--lo", type=float, default=-2); ap.add_argument("--hi", type=float, default=3)
    ap.add_argument("--qmax", type=float, default=9); ap.add_argument("--comfort", type=float, default=0.4)
    ap.add_argument("--kwh-pen", type=float, default=0.0)
    a = ap.parse_args()
    days = defaultdict(list)
    for r in csv.DictReader(open(a.csv)):
        t = ts(r["start"])
        row = {k: (float(r[k]) if r.get(k) not in (None, "") else None) for k in ("q", "need", "cop", "price")}
        if row["need"] is None:
            row["need"] = row["q"]
        row["start"] = t
        days[t.date()].append(row)
    res = []
    print(f"{'dag':12}{'behov kWh':>10}{'uden flyt':>11}{'faktisk':>10}{'ideel':>9}   (kr)")
    for d, rows in sorted(days.items()):
        r = B.day_backtest(sorted(rows, key=lambda x: x["start"]), cap=a.cap, a=a.a, qmax=a.qmax, lo=a.lo,
                           hi=a.hi, comfort=a.comfort, kwh_pen=a.kwh_pen)
        if r:
            res.append(r)
            print(f"{d!s:12}{r['need_kwh']:10.1f}{r['base_kr']:11.2f}{r['actual_kr']:10.2f}{r['ideal_kr']:9.2f}")
    s = B.summarize(res)
    print(f"\n{s['days']} døgn: uden flyt {s['base_kr']} kr · opnået {s['achieved_kr']} kr ({s['achieved_pct']} %) · "
          f"mulig {s['potential_kr']} kr · effektivitet {s['efficiency']} %")


if __name__ == "__main__":
    main()
