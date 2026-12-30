import importlib, importlib.util, math, random, sys, types, unittest
from datetime import datetime, timedelta, timezone

PKG = "custom_components/vaillant_smartstyring"
pkg = sys.modules.get("vs") or types.ModuleType("vs")
pkg.__path__ = [PKG]; sys.modules["vs"] = pkg
H = importlib.import_module("vs.house")
P = importlib.import_module("vs.plan")
sys.modules.setdefault("house", H)
spec = importlib.util.spec_from_file_location("learning_t", f"{PKG}/learning.py")
LR = importlib.util.module_from_spec(spec); sys.modules["learning_t"] = LR; spec.loader.exec_module(LR)
NOW = datetime(2026, 12, 14, 0, 0, tzinfo=timezone.utc)


def rows_from(ca, h, cm, a, n=300, noise=0.03, seed=1):
    """Syntetiske timedata fra en kendt 2-knude model med varierende varmetilførsel."""
    rnd = random.Random(seed)
    phi, gam = H.matrices(ca, cm, h, a)
    xa = xm = 0.0
    rows = []
    for i in range(n):
        u = 2.0 * math.sin(i / 3.0) + rnd.uniform(-1, 1)          # Q − behov [kW]
        xa_new = H.simulate(phi, gam, xa, xm, [u])[0]
        f00, f01, f10, f11 = phi
        xm = f10 * xa + f11 * xm + gam[1] * u
        rows.append({"i": i, "q": 3.0 + u, "need": 3.0, "x": xa + rnd.gauss(0, noise)})
        xa = xa_new
    return rows


class HouseTests(unittest.TestCase):
    def test_steady_state_is_zero(self):
        phi, gam = H.matrices(1.5, 8.0, 1.0, 0.3)
        self.assertEqual(H.simulate(phi, gam, 0.0, 0.0, [0.0] * 5), [0.0] * 5)

    def test_step_response_lags_and_conserves_energy(self):
        phi, gam = H.matrices(1.5, 8.0, 1.0, 0.3)
        xs = H.simulate(phi, gam, 0.0, 0.0, [2.0] * 12)
        self.assertTrue(all(b > a for a, b in zip(xs, xs[1:])))
        # kort efter trinnet er luften bagud i forhold til en enkelt kapacitet (2/8 = 0,25 K i første time)
        self.assertLess(xs[0], 0.25)

    def test_stable_for_stiff_parameters(self):
        phi, gam = H.matrices(0.8, 8.0, 4.0, 0.5)
        xs = H.simulate(phi, gam, 1.0, 1.0, [0.0] * 48)
        self.assertTrue(all(abs(x) < 1.5 for x in xs))

    def test_fit_picks_two_node_when_data_has_lag(self):
        fit = H.fit(rows_from(1.5, 1.0, 8.0, 0.3), a=0.3, cap=8.0)
        self.assertTrue(fit["two"])
        self.assertGreater(fit["gain"], H.MIN_GAIN)

    def test_fit_keeps_single_node_for_single_node_data(self):
        rnd = random.Random(2)
        x, rows = 0.0, []
        for i in range(300):
            u = 2.0 * math.sin(i / 3.0) + rnd.uniform(-1, 1)
            rows.append({"i": i, "q": 3.0 + u, "need": 3.0, "x": x + rnd.gauss(0, 0.03)})
            x = x + (u - 0.3 * x) / 8.0
        fit = H.fit(rows, a=0.3, cap=8.0)
        self.assertFalse(fit["two"])

    def test_fit_needs_enough_data(self):
        self.assertIsNone(H.fit(rows_from(1.5, 1.0, 8.0, 0.3, n=20), a=0.3, cap=8.0))


def shift_rows(cap, gain, n=24 * 21, a=0.3, noise=0.05, seed=4):
    """Hus med én kapacitet, hvor rummålet flyttes i trin og varmen følger med ``gain`` kW pr. K."""
    rnd = random.Random(seed)
    x, sp, rows = 0.0, 20.0, []
    for i in range(n):
        if i % 5 == 0:
            sp = 20.0 + rnd.choice((-2, -1, 0, 0, 1, 2))
        to = 4 + 4 * math.sin(i / 60)
        need = a * (20.5 - to)
        q = max(need + gain * (sp - 20.0) + rnd.gauss(0, 0.4), 0)
        rows.append({"i": i, "q": q, "need": need, "x": round(x + rnd.gauss(0, noise), 2), "sp": sp, "to": to})
        x += (q - need - a * x) / cap
    return rows


class FitTests(unittest.TestCase):
    def test_capacity_is_not_biased_low_by_sensor_noise(self):
        for cap in (5.0, 10.0):
            est, n = H.fit_capacity(shift_rows(cap, 0.55), 0.3, 6.0)
            self.assertGreaterEqual(n, 30)
            self.assertAlmostEqual(est, cap, delta=0.25 * cap)

    def test_capacity_is_not_fooled_by_a_wrong_need(self):
        """Et varmebehov, der rammer 0,5 kW skævt hele tiden, må ikke ligne et mindre varmelager."""
        rows = [{**r, "need": r["need"] + 0.5} for r in shift_rows(10.0, 0.55)]
        self.assertAlmostEqual(H.fit_capacity(rows, 0.3, 6.0)[0], 10.0, delta=2.5)

    def test_hot_water_every_day_does_not_stop_the_learning(self):
        """Timer med varmt vand er 0 kW rumvarme; som huller bryder de alle hele døgn."""
        rnd, x, u, rows = random.Random(3), 0.0, 0.0, []
        for i in range(20 * 24):
            u = rnd.choice((-1.1, 0.0, 1.1)) if i % 4 == 0 else u
            q = 0.0 if i % 24 == 2 else 4.5 + u
            rows.append({"i": i, "q": q, "need": 4.5, "x": x + rnd.gauss(0, 0.03)})
            x += (q - 4.5 - 0.3 * x) / 9.0
        self.assertAlmostEqual(H.fit_capacity(rows, 0.3, 4.5)[0], 9.0, delta=1.5)
        holes = [{**r, "q": None} if r["i"] % 24 == 2 else r for r in rows]
        self.assertEqual(H.fit_capacity(holes, 0.3, 4.5), (4.5, 0))

    def test_daily_airing_does_not_shrink_or_stop_the_capacity(self):
        rnd, x, u, rows = random.Random(5), 0.0, 0.0, []
        for i in range(20 * 24):
            u = rnd.choice((-1.1, 0.0, 1.1)) if i % 4 == 0 else u
            air = i % 24 == 19
            rows.append({"i": i, "q": 4.5 + u, "need": 4.5, "x": x - (0.6 if air else 0), **({"air": 1} if air else {})})
            x += (u - 0.3 * x) / 9.0 - (0.5 if air else 0.0)
        with_air = H.fit_capacity(rows, 0.3, 4.5)
        blind = H.fit_capacity([{k: v for k, v in r.items() if k != "air"} for r in rows], 0.3, 4.5)
        self.assertAlmostEqual(with_air[0], 9.0, delta=1.5)
        self.assertGreater(with_air[1], 30)
        self.assertLess(abs(with_air[0] - 9.0), abs(blind[0] - 9.0))
        self.assertTrue(H.windows(rows))
        self.assertLess(len(H.windows(rows)), len(H.windows([{k: v for k, v in r.items() if k != "air"} for r in rows])))

    def radiator_house(self, k=0.13, cap=7.0, loss=0.25, n=10 * 24, noise=0.02):
        """Hus med radiatorer: pumpen kører i ryk ind i en beholder, vandet derfra varmer huset."""
        rnd, t, tank, rows = random.Random(7), 20.0, 34.0, []
        for i in range(n):
            to, q = 5 + 3 * ((i // 24) % 3 - 1), (9.0 if (i // 3) % 2 else 0.0) + rnd.choice((-1, 0, 1)) * 0.5
            q, pushes, t0 = max(q, 0.0), 0.0, 0.0
            for _ in range(20):
                push = H.water_push(tank, t)
                pushes, t0 = pushes + push / 20, t0 + t / 20
                tank += (q - k * push) / 0.4 / 20
                t += (k * push - loss * (t - to)) / cap / 20
            rows.append({"i": i, "t": t0 + rnd.gauss(0, noise), "to": to, "q": q, "rad": pushes,
                         **({"ft": tank + 4} if q > 0 else {})})
        return rows

    def test_radiators_are_learned_from_the_water_and_the_room(self):
        rows = self.radiator_house()
        f = H.fit_radiators(rows, 4.5)
        self.assertTrue(f["use"])
        self.assertLess(f["err"], f["err_pump"])
        self.assertAlmostEqual(f["k"], 0.13, delta=0.01)
        self.assertAlmostEqual(f["cap"], 7.0, delta=1.0)
        self.assertAlmostEqual(f["loss"], 0.25, delta=0.04)

    def test_radiators_need_enough_hours_and_skip_airing(self):
        rows = self.radiator_house()
        self.assertIsNone(H.fit_radiators(rows[:48], 4.5))
        self.assertIsNone(H.fit_radiators([{k: v for k, v in r.items() if k != "rad"} for r in rows], 4.5))
        aired = [{**r, "t": r["t"] - (0.7 if r["i"] % 24 == 19 else 0), **({"air": 1} if r["i"] % 24 == 19 else {})} for r in rows]
        self.assertAlmostEqual(H.fit_radiators(aired, 4.5)["cap"], 7.0, delta=1.2)
        self.assertLess(H.fit_radiators(aired, 4.5)["n"], H.fit_radiators(rows, 4.5)["n"])

    def test_capacity_falls_back_to_the_setting(self):
        self.assertEqual(H.fit_capacity(shift_rows(8.0, 0.55, n=30), 0.3, 6.0)[0], 6.0)
        flat = [{**r, "x": 0.0} for r in shift_rows(8.0, 0.55)]          # rumføler der står stille
        self.assertEqual(H.fit_capacity(flat, 0.3, 6.0)[0], 6.0)

    def test_gain_is_learned_only_when_the_target_has_moved(self):
        for g in (0.4, 0.8):
            est, _n = H.fit_gain(shift_rows(8.0, g))
            self.assertAlmostEqual(est, g, delta=0.12)
        still = [{**r, "sp": 20.0} for r in shift_rows(8.0, 0.8)]
        self.assertEqual(H.fit_gain(still)[0], H.GAIN_PRIOR)
        old = [{k: v for k, v in r.items() if k not in ("sp", "to")} for r in shift_rows(8.0, 0.8)]
        self.assertEqual(H.fit_gain(old), (H.GAIN_PRIOR, 0))             # historik fra før 'sp' blev gemt


def hrs(prices, need=3.0, cop=3.5):
    return [P.PlanHour(NOW + timedelta(hours=i), p, cop, need) for i, p in enumerate(prices)]


KW = dict(lo=-2.0, hi=3.0, a=0.3, ca=1.5, cm=8.0, h=1.0, qmax=9.0)


class PlanRcTests(unittest.TestCase):
    def test_flat_price_holds_and_stays_in_band(self):
        st = P.plan_rc(hrs([1.0] * 24), 0.0, 0.0, **KW)
        self.assertEqual(len(st), 24)
        self.assertTrue(all(-2.0 - 1e-6 <= s.x_end <= 3.0 + 1e-6 for s in st))
        self.assertLess(abs(st[-1].x_end), 1.0)

    def test_preheats_before_price_spike(self):
        prices = [0.5] * 10 + [3.0] * 4 + [0.5] * 10
        st = P.plan_rc(hrs(prices), 0.0, 0.0, **KW)
        spike = sum(s.q for s in st[10:14])
        flat = sum(s.need for s in st[10:14])
        self.assertLess(spike, flat)                      # skruer ned i toppen
        stored = max(1.5 * s.x_end + 8.0 * s.xm_end for s in st[:10])   # lagret varme i luft + masse [kWh]
        self.assertGreater(stored, 3.0)                # og forvarmer før

    def test_cost_not_worse_than_holding(self):
        prices = [1.0, 0.4, 0.4, 0.4, 1.6, 1.8, 1.6, 0.5] * 3
        st = P.plan_rc(hrs(prices), 0.0, 0.0, **KW)
        hold = sum(s.need / s.cop * s.price for s in st)
        self.assertLess(sum(s.cost for s in st), hold)

    def test_xm_reported(self):
        st = P.plan_rc(hrs([0.5] * 6 + [2.0] * 6), 0.0, 0.0, **KW)
        self.assertTrue(any(abs(s.xm_end) > 0.01 for s in st))


class TankTests(unittest.TestCase):
    def _run(self, k=0.012, rate=9.0, kwh_k=0.5, hours=48):
        t = LR.TankLearner()
        ts, T = 0.0, 50.0
        for m in range(hours * 60):
            ts += 60
            heating = (m % 600) < 40 and T < 54
            dT = (rate if heating else 0.0) * 60 / 3600 - k * (T - 18) * 60 / 3600
            T += dT
            t.observe(ts, round(T * 2) / 2, heating, (kwh_k * rate) if heating else 0.0)
        return t

    def test_learns_loss_rate_and_el(self):
        t = self._run()
        self.assertAlmostEqual(t.k(0.4), 0.012, delta=0.003)
        self.assertAlmostEqual(t.loss(0.4, 48.0), 0.012 * 30, delta=0.1)
        self.assertAlmostEqual(t.rate(8.5, 0.4), 9.0, delta=2.0)
        self.assertAlmostEqual(t.kwh_per_k(0.65, 8.5, 0.4), 0.5, delta=0.12)
        mins, kwh = t.charge(8.0, 8.5, 0.4, 0.65)
        self.assertAlmostEqual(kwh / 8.0, 0.5, delta=0.12)
        self.assertGreater(mins, 3.0)
        self.assertGreater(t.confidence(), 0.5)

    def test_learns_with_frequent_updates(self):
        """Koordinatoren kalder ofte flere gange i minuttet; tætte kald må ikke nulstille målingerne."""
        k, rate, kwh_k = 0.012, 9.0, 0.5
        t = LR.TankLearner()
        ts, T = 0.0, 50.0
        for m in range(48 * 60):
            heating = (m % 600) < 40 and T < 54
            T += (rate if heating else 0.0) / 60 - k * (T - 18) / 60
            for sub in range(6):                       # 6 kald pr. minut (hvert 10. s)
                ts += 10
                t.observe(ts, round(T * 2) / 2, heating, (kwh_k * rate) if heating else 0.0)
        self.assertGreater(t.n_idle, 10)
        self.assertGreater(t.n_cyc, 1)
        self.assertGreater(t.confidence(), 0.5)
        self.assertAlmostEqual(t.k(0.4), 0.012, delta=0.003)
        self.assertAlmostEqual(t.kwh_per_k(0.65, 8.5, 0.4), 0.5, delta=0.12)

    def test_prior_without_data(self):
        t = LR.TankLearner()
        self.assertAlmostEqual(t.loss(0.4, 48.0), 0.4, places=2)
        self.assertAlmostEqual(t.rate(8.5, 0.4), 8.5 - 0.4, delta=0.1)
        self.assertAlmostEqual(t.kwh_per_k(0.65, 8.5, 0.4), 0.65, places=3)
        self.assertEqual(t.confidence(), 0.0)

    def test_draw_events_ignored(self):
        t = LR.TankLearner()
        ts = 0.0
        for T in (50, 44, 40, 38):          # tapning: >2,5 K/h
            ts += 60
            t.observe(ts, T, False, 0.0)
        self.assertEqual(t.n_idle, 0.0 + t.n_idle * 0)   # ingen hvilemåling bogført
        self.assertEqual(t.idle[0], 0.0)

    def test_cycle_regression_learns_fixed_overhead(self):
        """Hver opvarmning har et fast tillæg (opstart): 0,15 kWh og 6 min + pr. K."""
        t = LR.TankLearner()
        ts, T = 0.0, 45.0
        for cyc in range(30):
            dT = 3.0 + (cyc % 5) * 1.5
            dur_min, el = 6 + dT * 4.0, 0.15 + 0.4 * dT
            n = int(dur_min)
            for m in range(n):
                ts += 60
                T += dT / n
                t.observe(ts, T, True, el / (dur_min / 60))
            for m in range(30):                   # hvile mellem opvarmninger
                ts += 60
                t.observe(ts, T, False, 0.0)
        mins, kwh = t.charge(6.0, 8.5, 0.4, 0.65)
        self.assertAlmostEqual(mins, 6 + 6 * 4.0, delta=4)
        self.assertAlmostEqual(kwh, 0.15 + 0.4 * 6, delta=0.3)

    def test_roundtrip(self):
        t = self._run(hours=6)
        u = LR.TankLearner()
        u.load(t.dump())
        self.assertEqual(u.dump(), t.dump())
