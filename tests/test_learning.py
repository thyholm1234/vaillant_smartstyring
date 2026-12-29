import importlib.util, random, sys, unittest
from datetime import datetime, timedelta, timezone

def _load(name):
    spec = importlib.util.spec_from_file_location(name, f"custom_components/vaillant_smartstyring/{name}.py")
    m = importlib.util.module_from_spec(spec); sys.modules[name] = m; spec.loader.exec_module(m); return m

LG, LR = _load("logic"), _load("learning")


class CopTests(unittest.TestCase):
    def test_starts_at_model_and_learns_ratio(self):
        c = LR.CopLearner()
        self.assertEqual(c.global_ratio(), 1.0)
        model = LG.cop_at(0, 40)
        for _ in range(600):   # 600 min ved COP = 1,1 × model
            c.observe(60, 2.0, 2.0 * model * 1.1, 0, 40, model)
        self.assertAlmostEqual(c.global_ratio(), 1.1, delta=0.03)
        self.assertAlmostEqual(c.cop(0, 40, LG.cop_at), model * 1.1, delta=0.15)
        self.assertGreater(c.confidence(), 0.3)

    def test_unseen_bin_falls_back_to_global(self):
        c = LR.CopLearner()
        for _ in range(600):
            c.observe(60, 2.0, 2.0 * LG.cop_at(0, 40) * 1.2, 0, 40, LG.cop_at(0, 40))
        self.assertAlmostEqual(c.ratio(8, 30), c.global_ratio(), places=6)

    def test_bins_differ_by_flow(self):
        c = LR.CopLearner()
        for _ in range(900):
            c.observe(60, 2.0, 2.0 * LG.cop_at(0, 35) * 1.0, 0, 35, LG.cop_at(0, 35))
            c.observe(60, 2.0, 2.0 * LG.cop_at(0, 50) * 1.2, 0, 50, LG.cop_at(0, 50))
        self.assertGreater(c.ratio(0, 50), c.ratio(0, 35) + 0.1)

    def test_rejects_bad_samples(self):
        c = LR.CopLearner()
        self.assertFalse(c.observe(60, 0.1, 0.5, 0, 40, 3))      # for lidt effekt
        self.assertFalse(c.observe(60, 2.0, 0.5, 0, 40, 3))      # afrimning (COP < 1)
        self.assertFalse(c.observe(1200, 2.0, 8, 0, 40, 3))      # for stort hul
        self.assertFalse(c.observe(60, None, 8, 0, 40, 3))
        self.assertEqual(c.kwh, 0)

    def test_dump_load(self):
        c = LR.CopLearner()
        for _ in range(100):
            c.observe(60, 2.0, 7.0, 0, 40, 3.0)
        d = LR.CopLearner(); d.load(c.dump())
        self.assertAlmostEqual(d.global_ratio(), c.global_ratio(), places=3)


class DemandTests(unittest.TestCase):
    def _truth(self, to, wind, sun):
        return 0.40 * max(21 - to, 0) + 0.006 * wind * max(21 - to, 0) - 1.8 * sun

    def test_learns_house(self):
        rnd = random.Random(1)
        d = LR.DemandLearner()
        for _ in range(500):
            to, wind, sun = rnd.uniform(-5, 10), rnd.uniform(0, 12), rnd.uniform(0, 0.8)
            q = self._truth(to, wind, sun) + rnd.gauss(0, 0.3)
            d.observe(q, 21, to, wind, sun)
        a, b, c, _ = d.theta()
        self.assertAlmostEqual(a, 0.40, delta=0.04)
        self.assertAlmostEqual(b, 0.006, delta=0.002)
        self.assertAlmostEqual(c, 1.8, delta=0.4)
        self.assertGreater(d.confidence(), 0.7)
        # kold blæsende dag føles koldere end termometeret; solrig føles varmere
        self.assertLess(d.effective_outdoor(21, 0, 10, 0), 0)
        self.assertGreater(d.effective_outdoor(21, 0, 0, 0.8), 3)

    def test_room_capacity_learned_with_room_sensor(self):
        rnd = random.Random(2)
        d = LR.DemandLearner()
        for _ in range(800):
            to, droom = rnd.uniform(-3, 8), rnd.uniform(-0.4, 0.4)
            q = 0.3 * (21 - to) + 9.0 * droom + rnd.gauss(0, 0.2)
            d.observe(q, 21, to, 0, 0, droom)
        self.assertAlmostEqual(d.theta()[3], 9.0, delta=2.0)

    def test_no_room_data_keeps_capacity_prior(self):
        d = LR.DemandLearner()
        for to in range(-5, 10):
            d.observe(0.3 * (21 - to), 21, to, 0, 0)
        self.assertAlmostEqual(d.theta()[3], d.PRIOR[3], places=6)

    def test_prior_dominates_without_data_and_ignores_warm_hours(self):
        d = LR.DemandLearner()
        self.assertAlmostEqual(d.theta()[0], 0.30, places=6)
        self.assertFalse(d.observe(0.0, 21, 19, 0, 0))     # ingen varmebehov
        self.assertEqual(d.confidence(), 0)
        self.assertAlmostEqual(d.effective_outdoor(21, 5, 0, 0), 5, delta=0.01)

    def test_stopped_pump_counts_when_the_house_needs_heat(self):
        """Pumpen kører til/fra: læres der kun af timerne med varme på, bliver behovet gættet dobbelt så højt."""
        d = LR.DemandLearner()
        for k in range(600):
            to = -3 + k % 11
            self.assertTrue(d.observe(0.25 * (21 - to) * (2 if k % 2 else 0), 21, to, 0, 0))
        self.assertAlmostEqual(d.predict(21, 2, 0, 0), 0.25 * 19, delta=0.4)

    def test_dump_load(self):
        d = LR.DemandLearner()
        for to in range(-5, 10):
            d.observe(0.35 * (21 - to), 21, to, 1, 0.2)
        e = LR.DemandLearner(); e.load(d.dump())
        self.assertEqual(e.theta(), d.theta())


class SunWindTests(unittest.TestCase):
    def test_solar_elevation_denmark(self):
        noon_jun = datetime(2026, 6, 21, 11, 20, tzinfo=timezone.utc)   # solar middag ved 10°Ø
        noon_dec = datetime(2026, 12, 21, 11, 20, tzinfo=timezone.utc)
        self.assertAlmostEqual(LR.solar_elevation(56.0, 10.0, noon_jun), 57.5, delta=2.5)
        self.assertAlmostEqual(LR.solar_elevation(56.0, 10.0, noon_dec), 10.5, delta=2.5)
        self.assertLess(LR.solar_elevation(56.0, 10.0, datetime(2026, 12, 21, 23, 0, tzinfo=timezone.utc)), 0)

    def test_solar_index(self):
        self.assertEqual(LR.solar_index(-5, 0), 0)
        self.assertGreater(LR.solar_index(30, 0), LR.solar_index(30, 80))
        self.assertGreater(LR.solar_index(50, 100), 0)

    def test_wind_units(self):
        self.assertAlmostEqual(LR.wind_ms(36, "km/h"), 10)
        self.assertAlmostEqual(LR.wind_ms(5, "m/s"), 5)
        self.assertIsNone(LR.wind_ms(None))


class HourTests(unittest.TestCase):
    def test_weighted_mean_and_rollover(self):
        h = LR.HourAccumulator()
        for _ in range(60):
            self.assertIsNone(h.add("1", 60, {"q": 2.0, "x": None}))
        done = h.add("2", 60, {"q": 9.0})
        self.assertAlmostEqual(done["q"], 2.0)
        self.assertNotIn("x", done)
        self.assertAlmostEqual(done["coverage"], 1.0)

    def test_value_missing_most_of_the_hour_is_left_out(self):
        h = LR.HourAccumulator()
        for m in range(60):
            h.add("1", 60, {"to": 5.0, "q": 9.0 if m < 10 else None})
        done = h.add("2", 60, {})
        self.assertEqual(done["to"], 5.0)
        self.assertNotIn("q", done)

    def test_short_hour_discarded(self):
        h = LR.HourAccumulator()
        for _ in range(10):
            h.add("1", 60, {"q": 1.0})
        self.assertIsNone(h.add("2", 60, {"q": 1.0}))


class HeatAdjustWithLearnedCop(unittest.TestCase):
    def test_cop_fn_overrides_model(self):
        now = datetime(2026, 12, 14, 12, 0, tzinfo=timezone.utc)
        s = [LG.Slot(now, now + timedelta(minutes=15), 1.0), LG.Slot(now + timedelta(minutes=15), now + timedelta(minutes=30), 1.0)]
        temps = [(now, 0.0), (now + timedelta(minutes=30), 0.0)]
        cop = lambda to, tf: 4.0 if to == 0 else 2.0  # noqa: E731
        a = LG.heat_adjust(s, temps, now, lambda t: 40.0, cop_fn=cop)
        self.assertEqual(a[0].price, a[1].price)


if __name__ == "__main__":
    unittest.main()


class PriceProfileTests(unittest.TestCase):
    def _day(self, d, f):
        return {d: [(h, f(h)) for h in range(24) for _ in range(4)]}

    def test_learns_shape_and_predicts_with_decay(self):
        from datetime import date
        pp = LR.PriceProfile()
        for i in range(1, 6):
            pp.observe(self._day(date(2026, 12, i), lambda h: 1.0 + (0.5 if 17 <= h <= 20 else -0.2 if h < 6 else 0)))
        peak_near = pp.predict(date(2026, 12, 7), 18, 1.0, 1)
        peak_far = pp.predict(date(2026, 12, 7), 18, 1.0, 30)
        night = pp.predict(date(2026, 12, 7), 3, 1.0, 1)
        self.assertGreater(peak_near, 1.15)
        self.assertGreater(peak_near, peak_far)
        self.assertLess(night, 1.0)

    def test_incomplete_or_repeated_days_ignored(self):
        from datetime import date
        pp = LR.PriceProfile()
        pp.observe({date(2026, 12, 1): [(h, 1.0) for h in range(10)]})
        self.assertEqual(pp.n["wd"], 0)
        full = self._day(date(2026, 12, 2), lambda h: float(h))
        pp.observe(full)
        pp.observe(full)
        self.assertEqual(pp.n["wd"], 1)

    def test_roundtrip(self):
        from datetime import date
        pp = LR.PriceProfile()
        pp.observe(self._day(date(2026, 12, 2), lambda h: float(h)))
        q = LR.PriceProfile()
        q.load(pp.dump())
        self.assertEqual(q.dump(), pp.dump())
