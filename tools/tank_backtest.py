#!/usr/bin/env python3
"""Walk-forward backtest af varmtvandsmotoren (``TankLearner``) på åbne data fra HeatpumpMonitor.org.

Hent først data (minutopløsning, højst 45 dage pr. kald pga. grænsen på 70.000 punkter pr. feed), fx:

    python tools/tank_backtest.py fetch 75 01-10-2026 15-11-2026 data/

Kør derefter backtesten:

    python tools/tank_backtest.py run data/ 75 17 32

For hver opvarmning forudsiges varighed og el-forbrug FØR motoren har set resultatet (motoren lærer løbende).
Sammenlignes med integrationens faste standardværdier. Kun anlæg med feedet ``heatpump_dhwT`` kan bruges.
Data er åbne og må ikke committes (store filer).
"""
from __future__ import annotations

import importlib.util
import json
import statistics as st
import sys
import time
import urllib.request
from pathlib import Path

LEARNING = Path(__file__).resolve().parent.parent / "custom_components/vaillant_smartstyring/learning.py"
FEEDS = "heatpump_dhwT,heatpump_dhw,heatpump_elec"
PRIOR = dict(loss=0.4, rate=8.5, kwh=0.65)        # integrationens standardværdier
BURN_IN_DAYS = 7


def fetch(sid: int, start: str, end: str, out: Path) -> None:
    url = (f"https://heatpumpmonitor.org/timeseries/data?id={sid}&feeds={FEEDS}&start={start}&end={end}"
           "&interval=60&average=1&timeformat=notime")
    raw = urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "curl/8"}), timeout=180).read()
    out.mkdir(parents=True, exist_ok=True)
    (out / f"sys{sid}.json").write_bytes(raw)
    time.sleep(2)


def load(path: Path, sid: int):
    d = json.loads((path / f"sys{sid}.json").read_text())
    return [(k * 60.0, t if (t is not None and 15 <= t <= 70) else None, bool(f and f > 0.5), (e or 0) / 1000.0)
            for k, (t, f, e) in enumerate(zip(d["heatpump_dhwT"], d["heatpump_dhw"], d["heatpump_elec"]))]


def cycles(rows):
    out, i, n = [], 0, len(rows)
    while i < n:
        if rows[i][2] and (i == 0 or not rows[i - 1][2]):
            j = i
            while j < n and rows[j][2]:
                j += 1
            t0 = rows[i][1]
            te = max((r[1] for r in rows[i:j + 1] if r[1] is not None), default=None)
            if t0 and te and j - i >= 10 and te - t0 >= 2:
                out.append((i, t0, te, j - i, sum(r[3] for r in rows[i:j]) / 60))
            i = j
        else:
            i += 1
    return out


def evaluate(rows, learner_cls):
    m = learner_cls() if learner_cls else None
    cs = {c[0]: c for c in cycles(rows)}
    dur_e, el_e = [], []
    for k, (ts, temp, heat, kw) in enumerate(rows):
        if k in cs and ts / 86400 >= BURN_IN_DAYS:
            _, t0, te, dur, el = cs[k]
            d_t = te - t0
            if m:
                dp, ep = m.charge(d_t, PRIOR["rate"], PRIOR["loss"], PRIOR["kwh"])
            else:
                dp, ep = d_t / (PRIOR["rate"] - PRIOR["loss"]) * 60, PRIOR["kwh"] * d_t
            dur_e.append(abs(dp - dur))
            el_e.append(abs(ep - el) / max(el, 0.2))
        if m:
            m.observe(ts, temp, heat, kw)
    return (st.mean(dur_e), 100 * st.mean(el_e), len(dur_e)) if dur_e else (float("nan"),) * 2 + (0,)


def main(argv: list[str]) -> None:
    if len(argv) >= 6 and argv[0] == "fetch":
        fetch(int(argv[1]), argv[2], argv[3], Path(argv[4]))
        return
    if len(argv) >= 3 and argv[0] == "run":
        spec = importlib.util.spec_from_file_location("learning", LEARNING)
        lr = importlib.util.module_from_spec(spec)
        sys.modules["learning"] = lr
        spec.loader.exec_module(lr)
        print(f"{'anlæg':>6s} {'variant':22s} {'varighed MAE [min]':>19s} {'el-fejl [%]':>12s} {'opvarmninger':>13s}")
        for sid in argv[2:]:
            rows = load(Path(argv[1]), int(sid))
            for name, cls in (("faste standardværdier", None), ("lært (TankLearner)", lr.TankLearner)):
                d, e, n = evaluate(rows, cls)
                print(f"{sid:>6s} {name:22s} {d:19.1f} {e:12.0f} {n:13d}")
        return
    print(__doc__)


if __name__ == "__main__":
    main(sys.argv[1:])
