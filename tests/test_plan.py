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

    def test_stores_cheap_heat_above_base(self):
        """Med styring af rummålet må huset gå over basis i billige timer før dyre timer."""
        pr = [0.5] * 8 + [2.3] * 5 + [1.0] * 11
        kw = {**KW, "lo": -1.0, "hi": 1.0, "cap": 4.5, "comfort": 0.2, "act": P.Actuator(0.55, 2.0)}
        s = P.plan(hours(pr, need=4.5), 0.0, **kw)
        self.assertGreater(max(x.x_end for x in s), 0.15)
        self.assertLessEqual(max(x.x_end for x in s), 1.0 + 1e-6)
        # uden håndtag (NIBE) er straffen uændret
        self.assertEqual(P._discomfort(0.5, None), 0.25)

    def test_empty_and_bad_start(self):
        self.assertEqual(P.plan([], 0.0, **KW), [])
        s = P.plan(hours([1.0] * 6), 10.0, **KW)      # start uden for båndet klemmes
        self.assertLessEqual(s[0].x_start, KW["hi"])


class ActuatorTests(unittest.TestCase):
    """Planen vælger forskydning af VRC700's rummål i stedet for varme."""
    ACT = P.Actuator(gain=0.55, max_shift=2.0)
    PR = [1.0] * 6 + [4.0] * 4 + [1.0] * 14

    def test_only_reachable_heat_is_planned(self):
        for s in P.plan(hours(self.PR), 0.0, act=self.ACT, **KW):
            self.assertIn(s.shift, [i / 2 for i in range(-4, 5)])            # VRC700's opløsning er 0,5 K
            self.assertAlmostEqual(s.q, 3.0 + 0.55 * s.shift, places=2)

    def test_lowers_in_the_expensive_hours_and_raises_before(self):
        # fra bunden af båndet skal der lagres før de dyre timer
        for s in (P.plan(hours(self.PR), -2.0, act=self.ACT, **KW),
                  P.plan_rc(hours(self.PR), -2.0, -2.0, lo=-2.0, hi=3.0, a=0.3, ca=1.5, cm=8.0, h=1.0, qmax=9.0, act=self.ACT)):
            self.assertTrue(all(x.shift < 0 for x in s[6:10]))
            self.assertGreater(s[5].x_end, -1.9)

    def test_night_drop_lowers_only_the_lower_limit(self):
        """Natsænkning: huset må falde under min om natten, er oppe igen til dagen, og max er uændret."""
        pr = [2.0] * 5 + [1.9] * 3 + [0.5] * 4 + [1.5] * 12          # dyr aften og første del af natten
        night = [0.0] * 5 + [1.0] * 8 + [0.0] * 11                   # nat = time 5-12
        for run in (lambda **k: P.plan(hours(pr, need=4.5), 0.0, lo=-0.5, hi=1.0, cap=4.5, a=0.3, qmax=9.0, comfort=0.2, **k),
                    lambda **k: P.plan_rc(hours(pr, need=4.5), 0.0, 0.0, lo=-0.5, hi=1.0, a=0.3, ca=1.5, cm=5.0, h=2.0,
                                          qmax=9.0, comfort=0.2, **k)):
            base, low = run(act=self.ACT), run(act=self.ACT, drops=night)
            self.assertGreaterEqual(min(s.x_end for s in base), -0.75)
            self.assertLess(min(s.x_end for s in low[4:12]), min(s.x_end for s in base) - 0.1)
            self.assertGreaterEqual(min(s.x_end for s in low[12:]), -0.75)     # over dagens bund ved nattens slut
            self.assertLessEqual(max(s.x_end for s in low), 1.0 + 1e-6)
            self.assertEqual(run(act=self.ACT, drops=[0.0] * 24), base)

    def test_comfort_band_is_free_room(self):
        """Inden for min-max er der ingen straf, så komfortstraffen ændrer intet; grænserne holdes stadig."""
        kw = dict(lo=-1.0, hi=1.0, cap=4.5, a=0.3, qmax=9.0, act=self.ACT)
        a, b = (P.plan(hours(self.PR, need=4.5), 0.0, comfort=c, **kw) for c in (0.0, 3.0))
        self.assertEqual(a, b)
        self.assertEqual({P._discomfort(x, self.ACT) for x in (-1.0, 0.0, 1.0)}, {0.0})
        self.assertGreaterEqual(min(s.x_end for s in a), -1.05)
        self.assertLessEqual(max(s.x_end for s in a), 1.0 + 1e-6)

    def test_small_gains_do_not_move_the_target(self):
        """Et skift skal spare mindst ``keep``; ellers beholdes forskydningen, også den der gælder nu."""
        pr = [1.0, 1.03, 0.99, 1.02, 1.0, 1.04, 0.98, 1.01] * 3 + [4.0] * 4 + [1.0] * 4
        rc = dict(a=0.3, ca=1.5, cm=8.0, h=1.0, qmax=9.0, lo=-1.0, hi=1.0, act=self.ACT)
        for run in (lambda **k: P.plan(hours(pr), 0.3, act=self.ACT, **{**KW, "lo": -1.0, "hi": 1.0}, **k),
                    lambda **k: P.plan_rc(hours(pr), 0.3, 0.3, **rc, **k)):
            free, calm = run(keep=0.0), run()
            n = [sum(a.shift != b.shift for a, b in zip(s, s[1:])) for s in (free, calm)]
            self.assertLess(n[1], n[0])
            self.assertTrue(any(s.shift < 0 for s in calm[24:28]))        # de dyre timer spares stadig
            first = free[0].shift
            near = next(s for s in (first + 0.5, first - 0.5) if s in self.ACT.shifts())
            self.assertEqual(run(prev=near, keep=1e9)[0].shift, near)
            self.assertEqual(run(prev=near, keep=0.0)[0].shift, first)

    def test_night_starts_and_ends_on_time(self):
        self.assertEqual(P._night(5, [0, 1, 1, 1, 0]), [0, 1, 1, 0, 0])     # begge sider af natten holder dagens grænse
        self.assertEqual(P._night(3, None), [0.0, 0.0, 0.0])

    def test_flat_price_never_stores_heat(self):
        """Uden prisforskel er der intet at vinde ved at lagre: huset glider mod min og holdes der."""
        s = P.plan(hours([1.0] * 24), 0.0, act=self.ACT, **KW)
        self.assertLessEqual(max(x.x_end for x in s), 0.0)
        self.assertGreaterEqual(min(x.x_end for x in s), KW["lo"] - 0.05)

    def test_no_heat_need_gives_no_pointless_lowering(self):
        s = P.plan(hours([1.0, 3.0] * 6, need=0.0), 0.5, act=self.ACT, **KW)
        self.assertTrue(all(x.shift >= 0 for x in s))        # der er ingen varme at spare: -1 og -2 ændrer intet

    def test_backtest_ideal_is_what_the_target_can_reach(self):
        rows = [{"q": 3.0, "need": 3.0, "cop": 3.5, "price": p, "start": NOW + timedelta(hours=i)}
                for i, p in enumerate(self.PR)]
        free, real = B.day_backtest(rows, **KW), B.day_backtest(rows, act=self.ACT, **KW)
        self.assertLess(free["ideal_kr"], real["ideal_kr"])
        self.assertLess(real["ideal_kr"], real["base_kr"])


class RadiatorTests(unittest.TestCase):
    RAD = P.Radiator(0.13, 1.5, 20.0, 25.0, 4.0)

    def test_heat_and_flow_follow_the_radiators(self):
        self.assertAlmostEqual(self.RAD.heat(4.0, 0.0), 4.0)
        up = [self.RAD.heat(n, 2.0) - n for n in (2.0, 4.0, 8.0)]
        self.assertTrue(up[0] < up[1] < up[2])                    # samme mål giver mere, når vandet er varmt
        per_kw = [self.RAD.flow(q + 1) - self.RAD.flow(q) for q in (2.0, 4.0, 8.0)]
        self.assertTrue(per_kw[0] > per_kw[1] > per_kw[2])        # og en ekstra kW koster færre grader
        self.assertLess(self.RAD.heat(4.0, 0.0, 1.0), 4.0)        # varmere hus: mindre varme af samme vand

    def test_a_lower_target_cannot_go_below_the_minimum_flow(self):
        floor = 0.13 * 5 ** 1.3
        self.assertAlmostEqual(self.RAD.heat(2.0, -4.0), floor)
        self.assertAlmostEqual(self.RAD.heat(0.5, -4.0), 0.5)     # er behovet mindre, ændrer målet intet

    def test_more_heat_costs_cop_and_the_plan_uses_it(self):
        act = P.Actuator(0.55, 2.0, rad=self.RAD)
        self.assertAlmostEqual(act.cop_factor(4.0, 4.0, 5.0), 1.0)
        self.assertLess(act.cop_factor(6.0, 4.0, 5.0), 1.0)
        self.assertGreater(act.cop_factor(3.0, 4.0, 5.0), 1.0)
        self.assertAlmostEqual(act.cop_factor(6.0, 4.0, None), P.shift_factor(6.0, 4.0, 0.075))   # uden udetemperatur
        hs = [P.PlanHour(NOW + timedelta(hours=i), 0.5 if i < 6 else 2.0, 4.0, 4.0, 5.0) for i in range(24)]
        kw = dict(lo=-1.0, hi=1.0, cap=7.0, a=0.25, qmax=9.0, act=act)
        s = P.plan(hs, 0.0, **kw)
        self.assertGreater(s[0].shift, 0)
        for x in s:
            self.assertAlmostEqual(x.q, self.RAD.heat(4.0, x.shift), delta=0.01)
        rc = P.plan_rc(hs, 0.0, 0.0, lo=-1.0, hi=1.0, a=0.25, ca=1.5, cm=6.0, h=1.0, qmax=9.0, act=act)
        self.assertGreater(rc[0].shift, 0)

    def test_backtest_uses_the_profile(self):
        rows = [{"q": 4.0, "need": 4.0, "cop": 4.0, "price": 0.5 if i < 8 else 2.0, "to": 5.0,
                 "start": NOW + timedelta(hours=i)} for i in range(24)]
        r = B.day_backtest(rows, lo=-1.0, hi=1.0, cap=7.0, a=0.25, qmax=9.0, act=P.Actuator(0.55, 2.0, rad=self.RAD))
        self.assertLess(r["ideal_kr"], r["base_kr"])
        self.assertAlmostEqual(r["actual_kr"], r["base_kr"])


class AwayPlanTests(unittest.TestCase):
    """Fravær: rummet må falde til fraværstemperaturen og skal være oppe igen ved hjemkomst."""
    L = None

    @classmethod
    def setUpClass(cls):
        spec = importlib.util.spec_from_file_location("logic_away", f"{PKG}/logic.py")
        cls.L = importlib.util.module_from_spec(spec); sys.modules["logic_away"] = cls.L; spec.loader.exec_module(cls.L)

    def _plan(self, prices, home_h, away_temp=15.0, base=18.0):
        hs = hours(prices)
        home = NOW + timedelta(hours=home_h)
        b = self.L.away_bounds([h.start for h in hs], [base] * len(hs), home, away_temp, -1.5, 3.0, 0.4)
        return P.plan(hs, 0.0, bounds=b, **{**KW, "lo": -1.5}), home

    def test_cools_then_warm_at_arrival(self):
        s, home = self._plan([1.0] * 36, 30)
        self.assertLess(min(x.x_end for x in s[:24]), -2.0)          # falder mod 15 °C (−3 K)
        arr = [x for x in s if x.start + timedelta(hours=1) > home - timedelta(hours=1)][0]
        self.assertGreaterEqual(arr.x_end, -0.5 - 0.05)               # varm ved ankomst
        self.assertGreaterEqual(min(x.x_end for x in s), -3.0 - 0.05)  # aldrig under fraværstemperaturen

    def test_reheat_uses_cheap_hours_before_arrival(self):
        pr = [2.0] * 18 + [0.2] * 4 + [3.0] * 8 + [2.0] * 6           # billigt 18–22, dyrt 22–30, hjem kl. 30
        s, home = self._plan(pr, 30)
        q_cheap, q_dear = sum(x.q for x in s[18:22]), sum(x.q for x in s[22:28])
        self.assertGreater(q_cheap, q_dear)
        arr = [x for x in s if x.start + timedelta(hours=1) > home - timedelta(hours=1)][0]
        self.assertGreaterEqual(arr.x_end, -0.55)

    def test_cheaper_than_holding_base(self):
        s, _ = self._plan([1.0] * 36, 30)
        hold = P.plan(hours([1.0] * 36), 0.0, **KW)
        self.assertLess(cost(s), cost(hold) * 0.9)

    def test_arrival_beyond_horizon_holds_away_temp(self):
        s, _ = self._plan([1.0] * 24, 60)
        self.assertLess(s[-1].x_end, -2.5)
        self.assertLess(max(x.q for x in s[12:]), 3.0)                # kun det der holder 15 °C

    def test_reheat_window_no_night_storage(self):
        """Med genopvarmningsvindue: ingen varme over fraværstemperaturen før vinduet, selv med billig nat."""
        pr = [2.4] * 14 + [1.7] * 6 + [2.5] * 10 + [2.8] * 6        # billig nat, dyr dag, hjem kl. 30
        hs = hours(pr, need=4.2)
        home = NOW + timedelta(hours=30)
        free = self.L.away_bounds([h.start for h in hs], [18.0] * len(hs), home, 15.0, -1.5, 3.0, 0.4)
        win = self.L.away_bounds([h.start for h in hs], [18.0] * len(hs), home, 15.0, -1.5, 3.0, 0.4,
                                 reheat_window=timedelta(hours=12))
        s = P.plan(hs, -0.5, bounds=win, **{**KW, "lo": -1.5})
        early = [x for x in s if x.start + timedelta(hours=1) <= home - timedelta(hours=13)]
        self.assertTrue(early)
        for x in early:                                            # køler af og holder 15 °C, ingen lagring
            self.assertLessEqual(x.x_end, max(x.x_start, -3.0) + 1e-6)
        arr = [x for x in s if x.start + timedelta(hours=1) > home - timedelta(hours=1)][0]
        self.assertGreaterEqual(arr.x_end, -0.55)
        f = P.plan(hs, -0.5, bounds=free, **{**KW, "lo": -1.5})
        self.assertLess(cost(s) - cost(f), 1.0)                    # koster højst få øre/kroner mere

    def test_reheat_through_the_room_target_is_warm_in_time(self):
        """Med rummålet som håndtag kan planen kun regne med den varme, målet giver, og må begynde før."""
        home, act = NOW + timedelta(hours=34), P.Actuator(0.55, 6.0, up=5.0, room=0.25)
        self.assertEqual((min(act.shifts()), max(act.shifts())), (-6.0, 5.0))
        hs = hours([1.0] * 40, need=4.0)
        b = self.L.away_bounds([h.start for h in hs], [20.0] * 40, home, 14.0, -1.0, 1.0, 0.4, arrival_drop=1.0)
        kw = dict(lo=-1.0, hi=1.0, cap=4.5, a=0.3, qmax=9.0, bounds=b)
        s, free = P.plan(hs, 0.0, act=act, **kw), P.plan(hs, 0.0, **kw)
        for x in s:
            self.assertLessEqual(x.q, 4.0 + 0.55 * 5 + 0.25 * 6 + 1e-6)
        self.assertLess(min(x.x_end for x in s), -5.0)
        self.assertGreaterEqual(s[33].x_end, -1.05)                       # varm ved hjemkomst
        start = [next(i for i in range(32, 0, -1) if p[i].x_end < -5.0) for p in (s, free)]
        self.assertLessEqual(start[0], start[1])

    def test_no_bounds_unchanged(self):
        a = P.plan(hours([1.0, 2.0, 0.5] * 8), 0.0, **KW)
        b = P.plan(hours([1.0, 2.0, 0.5] * 8), 0.0, bounds=None, **KW)
        self.assertEqual(a, b)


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
