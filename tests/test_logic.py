import importlib.util, sys, unittest
from datetime import datetime, timedelta, timezone
spec = importlib.util.spec_from_file_location("logic", "custom_components/vaillant_smartstyring/logic.py")
L = importlib.util.module_from_spec(spec); sys.modules["logic"] = L; spec.loader.exec_module(L)

P = dict(pris_altid_billig=-1, pris_altid_dyr=10, billigste_andel=25, dyreste_andel=25, min_varighed=30,
         bagud_graense=-300, boost_min_udetemp=-3, boost_max_el=3.5, forvarm_timer_for_dyr_periode=2,
         forvarm_min_prisforhold=1.25, vejr_fald=5, ude_min_rumtemp=15, max_rumtemp=24,
         min_rumtemp=19, rum_billig_tillaeg=1, rum_dyr_fradrag=1, forvarm_rumtillaeg=1, varmt_vand_basis=50,
         vand_hold_temp=38, vand_billig_tillaeg=5, vand_dyr_fradrag=5,
         vand_afkoling=0.4, vand_opvarmning=8.5, vand_kwh_pr_k=0.65, vand_soegevindue=10, vand_max_temp=55)
NOW = datetime(2026, 12, 14, 12, 0, tzinfo=timezone.utc)

def day(prices_by_hour):
    """4 kvarter pr. time fra NOW-12h."""
    s = []; t0 = NOW - timedelta(hours=12)
    for h, pr in enumerate(prices_by_hour):
        for q in range(4):
            a = t0 + timedelta(hours=h, minutes=15 * q)
            s.append(L.Slot(a, a + timedelta(minutes=15), pr))
    return s

class ShiftTests(unittest.TestCase):
    P = {"min_rumtemp": 19, "max_rumtemp": 21}

    def test_target_may_leave_the_comfort_band(self):
        self.assertEqual(L.shifted_target(20.5, 2, 20.4, self.P), 22.5)
        self.assertEqual(L.shifted_target(20.5, -2, None, self.P), 18.5)

    def test_measured_room_sets_the_limits(self):
        self.assertEqual(L.shifted_target(20.5, 2, 21.0, self.P), 20.5)     # over max: ingen hævning
        self.assertEqual(L.shifted_target(20.5, -2, 21.0, self.P), 18.5)
        self.assertEqual(L.shifted_target(20.5, -2, 18.9, self.P), 20.5)    # under min: ingen sænkning

    def test_correction_follows_the_plan_error(self):
        k = 8.0 / 0.5                                                        # 16 K rummål pr. K/t fejl
        self.assertEqual(L.correct_by_plan(-1.0, 0.03, k), (-1.0, 0.03))      # for lille til et trin
        corr, rest = L.correct_by_plan(-1.0, 0.05, k)                        # bliver varmere end planlagt
        self.assertEqual(corr, -1.5)
        self.assertAlmostEqual(rest, 0.05 - 0.5 / k)
        self.assertEqual(L.correct_by_plan(-1.0, -0.05, k)[0], -0.5)
        self.assertEqual(L.correct_by_plan(-4.0, 0.05, k), (-4.0, 0.05))      # ved grænsen


class CopTests(unittest.TestCase):
    def test_cop_falls_with_cold_and_high_flow(self):
        self.assertAlmostEqual(L.cop_at(7, 45), 4.1 * 0.96 / 0.96, delta=0.2)
        self.assertGreater(L.cop_at(10, 35), L.cop_at(-5, 35))
        self.assertGreater(L.cop_at(7, 35), L.cop_at(7, 55))

    def test_flow_curve(self):
        self.assertEqual(L.flow_temp_for(15.5, 25, 55, 15.5), 25)
        self.assertEqual(L.flow_temp_for(-12, 25, 55, 15.5), 55)
        self.assertEqual(L.flow_temp_for(-30, 25, 55, 15.5), 55)

    def test_heat_adjust_prefers_warm_hours_at_equal_price(self):
        s = day([1.0] * 24)
        temps = [(NOW - timedelta(hours=12) + timedelta(hours=h), -5.0 if h < 12 else 8.0) for h in range(25)]
        a = L.heat_adjust(s, temps, NOW, lambda t: L.flow_temp_for(t, 25, 55, 15.5))
        self.assertGreater(a[0].price, a[-1].price)       # koldt = dyrere varme
        self.assertEqual(L.price_level(a, NOW, P), "billig")  # NOW er i den varme halvdel

    def test_cold_cheap_vs_warm_pricier(self):
        # 10 % billigere el i kulden opvejes ikke af COP-tabet
        s = [L.Slot(NOW, NOW + timedelta(minutes=15), 0.90), L.Slot(NOW + timedelta(minutes=15), NOW + timedelta(minutes=30), 1.00)]
        temps = [(NOW, -8.0), (NOW + timedelta(minutes=30), 10.0)]
        a = L.heat_adjust(s, temps, NOW, lambda t: 45.0)
        self.assertGreater(a[0].price, a[1].price)

    def test_negative_price_untouched_and_weight_zero(self):
        s = [L.Slot(NOW, NOW + timedelta(minutes=15), -0.5)]
        self.assertEqual(L.heat_adjust(s, [(NOW, -5.0)], NOW, lambda t: 45.0)[0].price, -0.5)
        s = day([1.0] * 4)
        self.assertEqual(L.heat_adjust(s, [(NOW, -5.0)], NOW, lambda t: 45.0, 0), s)

    def test_cheapest_block_contiguous(self):
        a = L.Slot(NOW, NOW + timedelta(minutes=15), 0.1)
        b = L.Slot(NOW + timedelta(hours=3), NOW + timedelta(hours=3, minutes=15), 0.1)
        c = L.Slot(NOW + timedelta(minutes=15), NOW + timedelta(minutes=30), 1.0)
        d = L.Slot(NOW + timedelta(minutes=30), NOW + timedelta(minutes=45), 1.0)
        self.assertEqual(L.cheapest_block([a, b, c, d], NOW, 0.5), NOW)  # ikke a+b (hul)


class T(unittest.TestCase):
    def test_levels(self):
        # NOW (idx 48) ligger i en billig blok på 6 t
        s = day([1.0 + 0.01 * h for h in range(12)] + [0.2] * 6 + [1.5 + 0.01 * h for h in range(6)])
        self.assertEqual(L.price_level(s, NOW, P), "billig")
        # normal nu, dyr blok om 2 t
        s2 = day([1.0 + 0.01 * h for h in range(12)] + [1.2, 1.21] + [5.0 + 0.01 * h for h in range(4)] + [1.3] * 6)
        s2 = [L.Slot(x.start, x.end, x.price + 0.0001 * i) for i, x in enumerate(s2)]
        self.assertEqual(L.price_level(s2, NOW, P), "normal")
        nd = L.next_expensive(s2, NOW, P)
        self.assertEqual(nd[0], NOW + timedelta(hours=2)); self.assertGreater(nd[1], 5.0)

    def test_short_run_is_normal(self):
        s = [L.Slot(x.start, x.end, 1.0 + 0.001 * i) for i, x in enumerate(day([1.0] * 24))]
        s[48] = L.Slot(s[48].start, s[48].end, 0.1)     # ét kvarter billigt < 30 min
        self.assertEqual(L.price_level(s, NOW, P), "normal")

    def test_protection_hysteresis(self):
        kw = dict(ebus_ok=True, price_ok=True, energyintegral=0, outside=5, status="heat_x", power=1, p=P)
        self.assertEqual(L.protection("ok", **kw), "ok")
        self.assertEqual(L.protection("ok", **{**kw, "outside": -4}), "kulde")
        self.assertEqual(L.protection("kulde", **{**kw, "outside": -2.5}), "kulde")   # hysterese
        self.assertEqual(L.protection("kulde", **{**kw, "outside": -1}), "ok")
        self.assertEqual(L.protection("ok", **{**kw, "energyintegral": -400}), "bagud")
        self.assertEqual(L.protection("ok", **{**kw, "ebus_ok": False}), "failsafe")
        self.assertEqual(L.protection("ok", **{**kw, "power": 4}), "hoej_last")

    def test_wanted_and_hold(self):
        base = dict(level="billig", prot="ok", ude=False, smart=True, paused=False, outside=5, forecast_min=None,
                    next_dear=None, forvarm_ratio=0, now=NOW, p=P, price_forvarm=False, weather_forvarm=False)
        self.assertEqual(L.wanted_state(**base), "billig")
        self.assertEqual(L.wanted_state(**{**base, "smart": False}), "fra")
        self.assertEqual(L.wanted_state(**{**base, "paused": True}), "pause")
        self.assertEqual(L.wanted_state(**{**base, "prot": "kulde"}), "normal")      # ingen billig-boost i kulde
        self.assertEqual(L.wanted_state(**{**base, "level": "dyr", "prot": "bagud"}), "normal")
        self.assertEqual(L.wanted_state(**{**base, "level": "normal", "weather_forvarm": True, "forecast_min": -3}), "forvarm")
        self.assertEqual(L.wanted_state(**{**base, "level": "normal", "price_forvarm": True,
                                           "next_dear": NOW + timedelta(hours=1), "forvarm_ratio": 1.5}), "forvarm")
        self.assertEqual(L.effective_state("dyr", "billig", 600, 3600, "ok"), "billig")   # minimumstid
        self.assertEqual(L.effective_state("dyr", "billig", 4000, 3600, "ok"), "dyr")
        self.assertEqual(L.effective_state("normal", "billig", 600, 3600, "kulde"), "normal")  # beskyttelse bryder hold

    def test_targets(self):
        self.assertEqual(L.room_target("billig", 21, None, P), 22)
        self.assertEqual(L.room_target("billig", 21, 24.5, P), 21)       # rum over max
        self.assertEqual(L.room_target("dyr", 21, 18, P), 21)           # rum under min
        self.assertEqual(L.room_target("dyr", 21, 21, P), 20)
        self.assertEqual(L.room_target("ude", 21, None, P), 15)
        self.assertEqual(L.room_target("ude", 14, None, P), 14)   # aldrig over basis
        self.assertEqual(L.water_target("billig", False, None, 0, NOW, P), 55)
        self.assertEqual(L.water_target("dyr", False, None, 0, NOW, P), 45)
        self.assertEqual(L.water_target("normal", True, None, 0, NOW, P), 38)
        self.assertEqual(L.water_target("normal", True, NOW + timedelta(hours=1), 52, NOW, P), 52)
        self.assertEqual(L.water_target("ude", False, None, 0, NOW, P), 50)   # basis; brugsvandet er slukket
        self.assertEqual(L.water_target("ude", False, NOW + timedelta(hours=1), 60, NOW, P), 60)   # opladning før hjemkomst

    def test_water_plan(self):
        s = day([2.0] * 14 + [0.5] * 4 + [2.0] * 6)   # billigt kl. 02-06 lokal-ish (t 14..18 fra start)
        # alt ok når beholder varm nok
        plan = L.water_plan(s, NOW, 55, [(23, 0, 45)], P)
        self.assertEqual(plan[0].status, "ok")
        # kold beholder -> plan i den billige blok, ikke lige nu
        s2 = day([2.0] * 24) + [L.Slot(NOW + timedelta(hours=h, minutes=15*q), NOW + timedelta(hours=h, minutes=15*q+15), 0.3 if 3 <= h < 6 else 2.0)
                                 for h in range(0, 24) for q in range(4)]
        plan = L.water_plan(s2, NOW, 40, [(23, 0, 50)], P)
        self.assertEqual(plan[0].status, "plan")
        b = plan[0]
        self.assertTrue(NOW.timestamp() + 3 * 3600 - 1 <= b.start or b.end <= NOW.timestamp() + 6 * 3600 + 900)
        self.assertGreaterEqual(b.target, 50); self.assertLessEqual(b.target, 55)
        # umulig frist -> 'nu'
        plan = L.water_plan(s2, NOW, 20, [(13, 0, 55)], P)
        self.assertEqual(plan[0].status, "nu")

    def test_water_plan_respects_charge_hysteresis(self):
        """VRC700 lader kun, når beholderen er mindst en hysterese under målet (29/12: 44 °C mod mål 46 °C)."""
        s = day([2.0] * 48)
        p = {**P, "vand_ladehysterese": 5, "vand_max_temp": 55}
        dl = [(NOW + timedelta(hours=1)).hour, 0, 48]
        old = L.water_plan(s, NOW, 44, [tuple(dl)], P)[0]
        b = L.water_plan(s, NOW, 44, [tuple(dl)], p)[0]
        self.assertIn(b.status, ("plan", "nu"))
        self.assertGreaterEqual(b.target - 44, 5.5)
        self.assertLess(old.target, b.target)
        self.assertLessEqual(b.target, 55)
        # stort løft i forvejen: uændret
        self.assertEqual(L.water_plan(s, NOW, 30, [(23, 0, 50)], P), L.water_plan(s, NOW, 30, [(23, 0, 50)], p))
        # varm nok: stadig ingen opladning
        self.assertEqual(L.water_plan(s, NOW, 52, [tuple(dl)], p)[0].status, "ok")
        # for varm til at kunne lade uden at overskride maks: ingen opladning, der alligevel ikke starter
        self.assertEqual(L.water_plan(s, NOW, 52, [(dl[0], 0, 54)], p)[0].start, 0)
        self.assertEqual(L.water_lift(0), 0)

    # kr/kWh kl. 17 den 29/12 til kl. 04 den 31/12, som anlægget så dem
    PRICES_2912 = [1.555, 1.583, 1.563, 1.434, .852, .868, .773, .445, .517, .529, .515, .545, .551, .684, .899, 1.112,
                   1.275, 1.281, 1.247, 1.264, 1.317, 1.517, 1.6, 1.731, 2.292, 2.303, 2.246, 2.134, 1.559, 1.529, 1.336,
                   1.031, 1.017, .997, .974, .978]

    def test_water_never_charges_in_dear_hours(self):
        """29/12 kl. 16:58: 43 °C, frist 45 °C kl. 17 -> ladede straks til 1,5 kr i stedet for at vente til natten."""
        t0 = datetime(2026, 12, 29, 16, 0, tzinfo=timezone.utc)
        s = [L.Slot(t0 + timedelta(minutes=15 * i), t0 + timedelta(minutes=15 * i + 15), pr)
             for i, pr in enumerate(x for h in [1.508] + self.PRICES_2912 for x in [h] * 4)]
        p = {**P, "vand_ladehysterese": 5}
        dear = L.dear_slots(s, p)
        dl = [(7, 0, 50), (17, 0, 45)]
        plan = L.water_plan(s, t0 + timedelta(minutes=58), 43, dl, p)
        self.assertEqual((plan[0].status, plan[0].start), ("udskudt", 0))
        self.assertIsNone(L.active_water_block(plan, t0 + timedelta(minutes=58)))
        self.assertEqual(plan[1].status, "plan")
        self.assertIn(datetime.fromtimestamp(plan[1].start, timezone.utc).hour, range(0, 6))
        # uanset tidspunkt og beholdertemperatur: aldrig en blok i et dyrt kvarter
        for m in range(0, 24 * 60, 60):
            for tank in (25, 34, 38, 41, 43, 46, 50):
                now = t0 + timedelta(minutes=m)
                for b in L.water_plan(s, now, tank, dl, p):
                    used = [t for t in dear if b.start and t + 900 > b.start and t < b.end]
                    self.assertFalse(used, (now, tank, b))
        # koldt vand om aftenen: vent, til det ikke er dyrt længere
        b = next(b for b in L.water_plan(s, t0 + timedelta(minutes=58), 34, dl, p) if b.start)
        self.assertGreaterEqual(b.start, (t0 + timedelta(hours=5)).timestamp())
        # ens priser: intet er dyrt, og en frist der ikke kan nås, lades straks
        flat = [L.Slot(x.start, x.end, 1.0) for x in s]
        self.assertEqual(L.dear_slots(flat, p), set())
        self.assertEqual(L.water_plan(flat, t0 + timedelta(minutes=58), 36, dl, p)[0].status, "nu")

    def test_water_charges_high_when_cheap(self):
        """Billig nat, dyrere dag: én opladning om natten, høj nok til også at dække fristen kl. 17."""
        t0 = datetime(2026, 12, 29, 0, 0, tzinfo=timezone.utc)
        h = [.31, .37, .33, .35, .39, .44, .65, .75, .75, .73, .73, .7, .71, .69, .85, 1.02, 1.04] + self.PRICES_2912
        s = [L.Slot(t0 + timedelta(minutes=15 * i), t0 + timedelta(minutes=15 * i + 15), x)
             for i, x in enumerate(x for y in h for x in [y] * 4)]
        p = {**P, "vand_ladehysterese": 5, "vand_afkoling": 0.454, "vand_opvarmning": 13.61}
        b = [b for b in L.water_plan(s, t0, 49, [(7, 0, 50), (17, 0, 45)], p)
             if b.start and b.start < (t0 + timedelta(hours=17)).timestamp()]
        self.assertEqual(len(b), 1)
        self.assertLess(b[0].start, (t0 + timedelta(hours=6)).timestamp())
        self.assertGreaterEqual(b[0].target, 54)
        # koldt vejr om natten giver lavere COP og dermed højere varmepris: så flyttes opladningen til dagen
        cold = [L.Slot(x.start, x.end, 1.2 if x.start.hour < 7 else x.price) for x in s]
        b2 = [b for b in L.water_plan(cold, t0, 46, [(17, 0, 45)], p) if b.start]
        self.assertGreaterEqual(b2[0].start, (t0 + timedelta(hours=7)).timestamp())

    def test_cheapest_block(self):
        s = day([2.0] * 12 + [1.0] * 2 + [0.1] * 3 + [2.0] * 7)
        self.assertEqual(L.cheapest_block(s, NOW, 2), NOW + timedelta(hours=2))

if __name__ == "__main__":
    unittest.main()


class TestGentle(unittest.TestCase):
    def test_ramp(self):
        self.assertEqual(L.ramp_factor(0, 0, 21), 0.25)
        self.assertEqual(L.ramp_factor(21, 0, 21), 1.0)
        self.assertEqual(L.ramp_factor(0, 0.75, 21), 1.0)      # sikker model -> fuld styrke før tid
        self.assertEqual(L.ramp_factor(0, 0, 0), 1.0)          # indkøring slået fra
        self.assertTrue(0.25 < L.ramp_factor(7, 0.1, 21) < 1)

    def test_soften(self):
        self.assertEqual(L.soften(22, 21, 0.25, 0.5), 21)
        self.assertEqual(L.soften(23, 21, 0.5, 0.5), 22)
        self.assertEqual(L.soften(19, 21, 0.4, 0.5), 20.5)
        self.assertEqual(L.soften(55, 50, 0.25, 1), 51)
        # planens skift på 1 K må ikke halveres af afrundingen sidst i indkøringen
        self.assertEqual(L.soften(21, 20, 0.92, 0.5), 20.5)
        self.assertEqual(L.soften(21, 20, 0.92, 0.5, nearest=True), 21)
        self.assertEqual(L.soften(18, 20, 0.92, 0.5, nearest=True), 18)
        self.assertEqual(L.soften(21, 20, 0.0, 0.5, nearest=True), 20)

    def test_limit_step(self):
        now = datetime(2026, 1, 1, 12, 0)
        self.assertEqual(L.limit_step(22, 20, None, now, 0.5, timedelta(minutes=30)), 20.5)
        self.assertEqual(L.limit_step(22, 20.5, now - timedelta(minutes=10), now, 0.5, timedelta(minutes=30)), 20.5)
        self.assertEqual(L.limit_step(22, 20.5, now - timedelta(minutes=30), now, 0.5, timedelta(minutes=30)), 21)
        self.assertEqual(L.limit_step(19, 20, None, now, 0.5, timedelta(minutes=30)), 19.5)
        self.assertEqual(L.limit_step(21, None, None, now, 0.5, timedelta(minutes=30)), 21)

    def test_recover_to_base_after_away(self):
        # Hjemkomst fra fravær (14,5) ved normal pris: straks til basis 18
        self.assertEqual(L.recover_to_base("normal", 18, 18, 14.5), 18)
        # Billig pris (mål 19): straks til basis 18; resten (+1) dæmpes bagefter
        self.assertEqual(L.recover_to_base("billig", 19, 18, 14.5), 18)
        # Nattemperatur efter fravær
        self.assertEqual(L.recover_to_base("normal", 16.5, 16.5, 14.5), 16.5)

    def test_recover_to_base_keeps_gentle_cases(self):
        # Dyr pris og forvarm: ingen spring, almindelig dæmpning
        self.assertIsNone(L.recover_to_base("dyr", 17, 18, 14.5))
        self.assertIsNone(L.recover_to_base("forvarm", 19, 18, 14.5))
        # Allerede på eller over basis: billig +1 dæmpes som før
        self.assertIsNone(L.recover_to_base("billig", 19, 18, 18))
        # Sænkning (billig -> normal, 19 -> 18) dæmpes som før
        self.assertIsNone(L.recover_to_base("normal", 18, 18, 19))
        # Ukendt forrige værdi: lad limit_step tage over
        self.assertIsNone(L.recover_to_base("normal", 18, 18, None))
        # Mål under basis (indkøring/MPC): spring kun op til målet, ikke basis
        self.assertEqual(L.recover_to_base("normal", 17.5, 18, 14.5), 17.5)


class AwayTests(unittest.TestCase):
    def test_bounds(self):
        home = NOW + timedelta(hours=10)
        starts = [NOW + timedelta(hours=i) for i in range(14)]
        b = L.away_bounds(starts, [18.0] * 14, home, 15.0, -1.5, 3.0, 0.4)
        self.assertEqual(b[0], (-3.0, 0.0, 0.0))            # fravær: 15 °C–basis, ingen komfortstraf
        self.assertEqual(b[8], (-3.0, 0.0, 0.0))            # 08–09 slutter senest 1 t før ankomst kl. 10
        self.assertEqual(b[9], (-0.5, 3.0, 0.4))            # 09–10: varm fra kl. 10 − 1 t
        self.assertEqual(b[11], (-0.5, 3.0, 0.4))           # første 2 t efter hjemkomst
        self.assertEqual(b[12], (-1.5, 3.0, 0.4))           # derefter normalt bånd
        bw = L.away_bounds(starts, [18.0] * 14, home, 15.0, -1.5, 3.0, 0.4, reheat_window=timedelta(hours=4))
        self.assertEqual(bw[4], (-3.0, -3.0, 0.0))          # 04–05 slutter ≤ 10 − 1 − 4: hold 15 °C
        self.assertEqual(bw[5], (-3.0, 0.0, 0.0))           # 05–06: i genopvarmningsvinduet
        bd = L.away_bounds(starts, [18.0] * 14, home, 15.0, -1.5, 3.0, 0.4, arrival_drop=1.5)
        self.assertEqual(bd[9], (-1.5, 3.0, 0.4))           # må være 1,5 K under basis ved ankomst
        self.assertEqual(L.away_bounds(starts, [18.0] * 14, home, 17.0, -2.0, 3.0, 0.4, arrival_drop=3)[9][0], -1.0)
        b2 = L.away_bounds(starts[:1], [16.5], home, 17.0, -1.5, 3.0, 0.4)
        self.assertEqual(b2[0][0], 0.0)                     # fraværstemp over basis: ingen sænkning

    def test_reheat_hours(self):
        self.assertEqual(L.reheat_hours(0, 8, 0.3, 9, 18, 0), 0.0)
        h = L.reheat_hours(3, 8, 0.3, 9, 18, 0)             # 24 kWh ekstra, 9−5,4 = 3,6 kW til overs
        self.assertAlmostEqual(h, 24 / 3.6 * 1.25 + 0.5, delta=0.1)
        self.assertGreater(L.reheat_hours(3, 8, 0.3, 9, 18, -10), h)

    def test_water_until_arrival(self):
        slots = [L.Slot(NOW + timedelta(minutes=15 * i), NOW + timedelta(minutes=15 * (i + 1)),
                        0.2 if 16 <= i < 32 else 2.0) for i in range(96)]   # billigt 04–08
        home = NOW + timedelta(hours=9)
        self.assertEqual(L.water_plan_until(slots, NOW - timedelta(hours=10), 25, home, 50, P), [])  # for tidligt
        b = L.water_plan_until(slots, NOW, 25, home, 50, P)
        self.assertEqual(len(b), 1)
        self.assertEqual(b[0].status, "plan")
        st = datetime.fromtimestamp(b[0].start, timezone.utc)
        self.assertTrue(NOW + timedelta(hours=4) <= st < NOW + timedelta(hours=8))   # i de billige timer
        self.assertLessEqual(b[0].end, home.timestamp())
        self.assertGreaterEqual(b[0].target, 50)
        leg = L.water_plan_until(slots, NOW, 25, home, 60, P)          # legionella over vand_max_temp (55)
        self.assertGreaterEqual(leg[0].target, 60)
        self.assertEqual(L.water_plan_until(slots, NOW, 25, NOW - timedelta(hours=1), 50, P), [])


class AwaySavingsTests(unittest.TestCase):
    def hours(self, n, t_out=2.0, price=1.8, cop=3.2, a=0.316):
        out = []
        for i in range(n):
            hr = (10 + i) % 24
            base = 18.0 if 6 <= hr < 22 else 16.5
            out.append(L.SavingHour(base, t_out, a * (base - t_out), cop, price))
        return out

    KW = dict(away_temp=15.0, a=0.316, cap=8.0, qmax=9.0, tank_temp=55, tank_target=50, tank_loss_kh=0.45, tank_kwh_k=0.65)

    def test_saves_and_grows_with_duration(self):
        s1, s3, s7 = (L.away_savings(self.hours(h), **self.KW) for h in (24, 72, 168))
        self.assertGreater(s3["kr"], 0)
        self.assertLess(s1["kr"], s3["kr"]); self.assertLess(s3["kr"], s7["kr"])
        self.assertEqual(s3["laveste_temp"], 15.0)
        self.assertLess(s7["pct"], 60)                           # gulvet er 15 °C, ikke ude

    def test_short_absence_small_or_none(self):
        s = L.away_savings(self.hours(3), **self.KW)
        self.assertLess(abs(s["rum_kr"]), 1.0)                  # 3 t: næsten intet at spare (genopvarmning æder det)

    def test_lower_away_temp_saves_more(self):
        hi = L.away_savings(self.hours(120), **{**self.KW, "away_temp": 16.5})
        lo = L.away_savings(self.hours(120), **{**self.KW, "away_temp": 12.0})
        self.assertGreater(lo["varme_kwh"], hi["varme_kwh"])
        self.assertEqual(hi["vand_kwh_el"], lo["vand_kwh_el"])  # brugsvandet afhænger ikke af rummet

    def test_energy_balance(self):
        # varme sparet = normal − (hold 15 + genopvarmning); aldrig mere end normal drift
        s = L.away_savings(self.hours(168), **self.KW)
        normal = sum(h.need for h in self.hours(168))
        self.assertLess(s["varme_kwh"], normal)
        self.assertGreater(s["varme_kwh"], 0)

    def test_empty(self):
        self.assertIsNone(L.away_savings([], **self.KW))

    def _air(self, temps, floor=19.0, air=None):
        air = air or L.Airing()
        return [air.observe(60.0 * i, t, floor) for i, t in enumerate(temps)], air

    def test_airing_holds_the_temperature_from_before(self):
        drop = [20.55] * 15 + [20.3, 20.0, 19.84, 19.6, 19.3, 19.2]
        out, air = self._air(drop + [19.2] * 60)
        self.assertEqual(out[16], 20.55)                                   # 0,55 K under: holdt
        self.assertTrue(all(v == 20.55 for v in out[16:61]))
        self.assertEqual(out[61:], [19.2] * (len(out) - 61))               # efter 45 min. bruges målingen
        self.assertFalse(air.active)

    def test_airing_ends_when_warm_again_or_below_the_floor(self):
        out, _ = self._air([20.5] * 15 + [19.8, 19.6, 20.1, 20.45, 20.3])
        self.assertEqual(out[15:], [20.5, 20.5, 20.5, 20.45, 20.3])
        out, air = self._air([20.5] * 15 + [19.8, 18.9, 18.9])
        self.assertEqual(out[15:], [20.5, 18.9, 18.9])
        self.assertFalse(air.active)

    def test_airing_is_not_seen_in_normal_cooling_or_a_missing_sensor(self):
        temps = [21.0 - 0.01 * i for i in range(180)]                      # 0,6 K i timen
        self.assertEqual(self._air(temps)[0], temps)
        out, air = self._air([20.5] * 15 + [19.8, None, 19.8])
        self.assertEqual(out[15:], [20.5, None, 19.8])
        one = [20.5] * 7 + [21.3] + [20.5] * 10                            # én skæv måling opad
        self.assertEqual(self._air(one)[0], one)

    def test_away_low_uses_the_room_correction(self):
        self.assertEqual(L.away_low(14.0, -3.0, 18.0, 14.0), 11.0)        # VRC700 giver for meget: bed om mindre
        self.assertEqual(L.away_low(14.0, -3.0, 13.5, 14.0), 14.0)        # for koldt: ingen sænkning
        self.assertEqual(L.away_low(14.0, -3.0, None, 14.0), 14.0)        # ingen føler: ingen sænkning
        self.assertEqual(L.away_low(14.0, 0.5, 18.0, 14.0), 14.0)

    def test_reheat_by_target(self):
        self.assertEqual(L.reheat_by_target(-1.0, -1.0, 5.0, 4.5, 0.55), 0.0)
        a, b = (L.reheat_by_target(-6.0, -1.0, 5.0, cap, 0.55) for cap in (4.5, 9.0))
        self.assertTrue(5 < a < 8 and 1.8 * a < b < 2 * a)
        self.assertTrue(L.reheat_by_target(-6.0, -1.0, -1.0, 4.5, 0.55) < 60)     # mål lig ankomst: endeligt

    def test_away_room_target(self):
        self.assertEqual(L.away_room_target(17.49, 0.0, 15.0, 24), 15.0)     # køler frit: skriv fraværstemp.
        self.assertEqual(L.away_room_target(17.49, 0.2, 15.0, 24), 15.0)
        self.assertEqual(L.away_room_target(16.39, 6.75, 15.0, 24), 16.5)    # varmer: planens temperatur
        self.assertEqual(L.away_room_target(15.02, 3.3, 15.0, 24), 15.0)     # holder bunden
        self.assertEqual(L.away_room_target(30, 9, 15.0, 24), 24)

    def test_arrival_drop_saves_more(self):
        s0 = L.away_savings(self.hours(72), **self.KW)
        s15 = L.away_savings(self.hours(72), **self.KW, arrival_drop=1.5)
        self.assertGreater(s15["varme_kwh"], s0["varme_kwh"])


class RoomCorrectionTests(unittest.TestCase):
    def test_steps_down_when_too_warm_and_up_when_too_cold(self):
        self.assertEqual(L.room_correction(0.0, 22.2, 20.0, 20.0), -0.5)
        self.assertEqual(L.room_correction(-1.0, 19.0, 20.0, 20.0), -0.5)
        self.assertEqual(L.room_correction(-1.0, 20.2, 20.0, 20.0), -1.0)

    def test_price_shifting_is_not_counted_as_error(self):
        self.assertEqual(L.room_correction(0.0, 21.5, 22.0, 20.0), 0.0)     # forvarmning
        self.assertEqual(L.room_correction(0.0, 19.4, 19.0, 20.0), 0.0)     # sænkning

    def test_bounded(self):
        self.assertEqual(L.room_correction(-4.0, 25.0, 20.0, 20.0), -4.0)
        self.assertEqual(L.room_correction(1.0, 15.0, 20.0, 20.0), 1.0)
