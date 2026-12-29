"""Natlig læring på hele døgn (learning.fit_days)."""
import importlib
import unittest

import tests.test_plan  # noqa: F401  (opretter pakken "vs" uden Home Assistant)

L = importlib.import_module("vs.learning")


def rows(days, a=0.3, gain=1.0, noise=0.0, start=1000 * 24):
    out = []
    for i in range(days * 24):
        to = 4 + 5 * ((i // 24) % 4 - 1.5) + 2 * (i % 24) / 24
        q = max(a * (20.0 - to) - gain, 0.0)
        cyc = 2 if i % 2 else 0                       # pumpen kører hver anden time: stor fejl pr. time, ingen pr. døgn
        out.append({"i": start + i, "qr": q * cyc + noise * ((i // 24) % 2), "t": 20.0, "to": to, "w": 3.0, "s": 0.0})
    return out


class DayLearningTests(unittest.TestCase):
    def test_finds_loss_and_free_heat(self):
        d = L.fit_days(rows(20), 4.5)
        self.assertTrue(d["use"])
        self.assertLess(d["err"], d["err_hourly"])
        need = d["theta"][0] * 15 + d["theta"][1] * 3 * 15 - d["gain"]         # ved 5 °C ude
        self.assertAlmostEqual(need, 0.3 * 15 - 1.0, delta=0.15)
        self.assertGreater(d["gain"], 0.6)

    def test_needs_enough_whole_days(self):
        self.assertIsNone(L.fit_days(rows(4), 4.5))
        self.assertIsNone(L.fit_days([{**r, "qr": None if r["i"] % 24 == 5 else r["qr"]} for r in rows(20)], 4.5))
        self.assertIsNone(L.fit_days([], 4.5))
        self.assertIsNone(L.fit_days([{"i": 1, "q": 1.0, "to": 3.0}] * 500, 4.5))       # gammel historik

    def test_is_only_used_when_it_predicts_better(self):
        m = L.DemandLearner()
        m.day = {**L.fit_days(rows(20), 4.5), "use": False}
        self.assertEqual(m.theta(), m.hourly_theta())
        self.assertEqual(m.gain(), 0.0)

    def test_used_in_need_and_saved(self):
        m = L.DemandLearner()
        m.day = L.fit_days(rows(20), 4.5)
        n = L.DemandLearner()
        n.load(m.dump())
        self.assertAlmostEqual(n.predict(20.0, 5.0, 3.0, 0.0), 3.5, delta=0.15)
        self.assertAlmostEqual(n.effective_outdoor(20.0, 5.0, 0.0, 0.0), 5.0, places=6)
        self.assertEqual(n.method(), "hele døgn")
