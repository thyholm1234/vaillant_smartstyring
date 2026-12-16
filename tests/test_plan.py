import importlib, importlib.util, sys, types, unittest
from datetime import datetime, timedelta, timezone

PKG = "custom_components/vaillant_smartstyring"
pkg = types.ModuleType("vs"); pkg.__path__ = [PKG]; sys.modules["vs"] = pkg
P = importlib.import_module("vs.plan")
B = importlib.import_module("vs.backtest")
NOW = datetime(2026, 12, 14, 0, 0, tzinfo=timezone.utc)
KW = dict(lo=-2.0, hi=3.0, cap=8.0, a=0.3, qmax=9.0)


def hours(prices, cops=None, need=3.0):
    return [P.PlanHour(NOW + timedelta(hours=i), p, (cops[i] if cops else 3.5), need) for i, p in enumerate(prices)]


def cost(steps): return sum(s.cost for s in steps)


class PlanTests(unittest.TestCase):
    def test_flat_price_holds_setpoint(self):
        s = P.plan(hours([1.0] * 24), 0.0, **KW)
        self.assertLess(max(abs(x.x_end) for x in s), 0.5)
        self.assertAlmostEqual(sum(x.q for x in s), 24 * 3.0, delta=6.0)

    def test_preheats_before_expensive_block(self):
        pr = [1.0] * 6 + [4.0] * 4 + [1.0] * 14
        s = P.plan(hours(pr), 0.0, **KW)
        q_dear = sum(x.q for x in s[6:10]); q_pre = sum(x.q for x in s[2:6])
        self.assertLess(q_dear, 4 * 3.0 * 0.6)          # mindre varme i de dyre timer
        self.assertGreater(q_pre, 4 * 3.0)               # forvarmet før
        self.assertLess(cost(s), cost(P.plan(hours(pr), 0.0, **{**KW, "lo": -0.1, "hi": 0.1})))

    def test_respects_band(self):
        pr = [0.1] * 4 + [5.0] * 20
        s = P.plan(hours(pr), 0.0, **KW)
        for x in s:
            self.assertLessEqual(x.x_end, KW["hi"] + 1e-6); self.assertGreaterEqual(x.x_end, KW["lo"] - 1e-6)

    def test_prefers_high_cop_hours_at_equal_price(self):
        cops = [2.5] * 12 + [4.5] * 12
        s = P.plan(hours([1.0] * 24, cops), 0.0, **KW)
        self.assertGreater(sum(x.q for x in s[12:]), sum(x.q for x in s[:12]))

    def test_cheaper_than_baseline_and_negative_prices(self):
        pr = [1.5, 1.4, 0.2, 0.1, 0.1, 0.3, 1.2, 2.0, 2.5, 2.2, 1.8, 1.6] * 2
        s = P.plan(hours(pr), 0.0, **KW)
        base = sum(3.0 / 3.5 * p for p in pr)
        self.assertLess(cost(s), base)
        s2 = P.plan(hours([-1.0] * 3 + [1.0] * 21), 0.0, **KW)
        self.assertLessEqual(max(x.x_end for x in s2[:3]), KW["hi"] + 1e-6)

    def test_empty_and_bad_start(self):
        self.assertEqual(P.plan([], 0.0, **KW), [])
        s = P.plan(hours([1.0] * 6), 10.0, **KW)      # start uden for båndet klemmes
        self.assertLessEqual(s[0].x_start, KW["hi"])


class BacktestTests(unittest.TestCase):
    def rows(self, actual_shift=True):
        pr = [1.0] * 6 + [4.0] * 4 + [1.0] * 14
        out = []
        for i, p in enumerate(pr):
            q = 3.0
            if actual_shift:
                q = 4.5 if 3 <= i < 6 else (1.0 if 6 <= i < 10 else 3.0)
            out.append({"q": q, "need": 3.0, "cop": 3.5, "price": p, "start": NOW + timedelta(hours=i)})
        return out

    def test_savings_ordering(self):
        r = B.day_backtest(self.rows(True), **KW)
        self.assertGreater(r["base_kr"], r["actual_kr"])
        self.assertGreaterEqual(r["actual_kr"], r["ideal_kr"] - 0.01)
        n = B.day_backtest(self.rows(False), **KW)
        self.assertAlmostEqual(n["base_kr"], n["actual_kr"], places=2)

    def test_incomplete_day_rejected(self):
        self.assertIsNone(B.day_backtest(self.rows()[:10], **KW))

    def test_summary(self):
        d = [B.day_backtest(self.rows(True), **KW)] * 3
        s = B.summarize(d)
        self.assertEqual(s["days"], 3)
        self.assertGreater(s["achieved_kr"], 0)
        self.assertLessEqual(s["efficiency"], 100)
        self.assertEqual(B.summarize([])["days"], 0)


if __name__ == "__main__":
    unittest.main()


def test_load_factor_shape():
    assert P.load_factor(2.0, 9.0) == 1.0                    # under knækket: ingen straf
    assert P.load_factor(9.0, 9.0) < P.load_factor(6.0, 9.0) < 1.0
    assert abs(P.load_factor(9.0, 9.0) - 0.89) < 0.01        # ca. −11 % ved fuld last (feltdata)
    assert P.load_factor(9.0, 9.0, slope=0.0) == 1.0


def test_load_aware_plan_spreads_heat():
    """Med belastningsafhængig COP lægges varmen på flere timer i stedet for én spids."""
    from datetime import datetime, timedelta
    t0 = datetime(2026, 1, 10)
    prices = [2.0] * 8 + [0.5] * 3 + [2.0] * 13
    hours = [P.PlanHour(t0 + timedelta(hours=i), p, 3.5, 1.2) for i, p in enumerate(prices)]
    kw = dict(lo=-1.5, hi=2.5, cap=8, a=0.3, qmax=6.0)
    blind = P.plan(hours, 0.0, load_slope=0.0, **kw)
    aware = P.plan(hours, 0.0, **kw)
    assert max(s.q for s in aware) <= max(s.q for s in blind) + 1e-9


class BacktestRcTests(unittest.TestCase):
    def test_two_node_backtest_runs_and_is_bounded(self):
        prices = [0.5] * 6 + [2.0] * 6 + [0.6] * 6 + [1.5] * 6
        rows = [{"start": NOW + timedelta(hours=i), "q": 3.0, "need": 3.0, "cop": 3.5, "price": p}
                for i, p in enumerate(prices)]
        kw = dict(cap=8.0, a=0.3, qmax=9.0, lo=-2.0, hi=3.0)
        one = B.day_backtest(rows, **kw)
        two = B.day_backtest(rows, rc={"ca": 1.5, "h": 1.0, "cm": 8.0}, **kw)
        for r in (one, two):
            self.assertLessEqual(r["ideal_kr"], r["base_kr"])
            self.assertEqual(r["actual_kr"], r["base_kr"])
        self.assertLess(two["ideal_kr"], two["base_kr"])
