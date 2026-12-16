import importlib.util, sys, unittest
from datetime import datetime, timedelta, timezone

def load(name):
    spec = importlib.util.spec_from_file_location(name, f"custom_components/vaillant_smartstyring/{name}.py")
    m = importlib.util.module_from_spec(spec); sys.modules[name] = m; spec.loader.exec_module(m); return m

# logic bruges af legionella; derived/metrics/schedule er selvstændige
L, M, S, D = load("logic"), load("metrics"), load("schedule"), load("derived")
UTC = timezone.utc

class Schedule(unittest.TestCase):
    def test_encode(self):
        self.assertEqual(S.encode([(360, 960), (1320, 1440)]), "06:00;16:00;22:00;-:-;-:-;-:-")
        self.assertEqual(S.encode([(1320, 0)]), "22:00;-:-;-:-;-:-;-:-;-:-")       # til 00:00 = midnat
        self.assertEqual(S.encode([(365, 600)]), "06:00;10:00;-:-;-:-;-:-;-:-")    # rundes til 10 min
        self.assertIsNone(S.encode([(600, 500)]))                                    # slutter før start
        self.assertIsNone(S.encode([(360, 700), (600, 800)]))                        # overlap
        self.assertIsNone(S.encode([(0, 60), (120, 180), (240, 300), (360, 420)]))   # >3 perioder
        self.assertEqual(S.encode([]), "-:-;-:-;-:-;-:-;-:-;-:-")

    def test_week_text(self):
        self.assertEqual(S.parse_week_text("06:00-16:00, 22:00–24:00"), [(360, 960), (1320, 1440)])
        self.assertEqual(S.parse_week_text(""), [])
        self.assertIsNone(S.parse_week_text("6-16"))
        self.assertEqual(S.format_periods([("06:00", "16:00"), ("22:00", "00:00"), ("-", "-")]), "06:00-16:00, 22:00-24:00")

    def test_days(self):
        self.assertEqual(S.target_days("Hverdage (man–fre)", "Monday"), S.DAYS_EN[:5])
        self.assertEqual(S.target_days("Kun valgt dag", "Friday"), ["Friday"])

class Metrics(unittest.TestCase):
    def test_integrator_left(self):
        i = M.Integrator()
        i.update(0, 2.0); i.update(1800, 4.0); i.update(3600, 0.0)
        self.assertAlmostEqual(i.total, 2.0 * 0.5 + 4.0 * 0.5)          # venstre: forrige værdi gælder
        j = M.Integrator(); j.load(i.dump()); self.assertAlmostEqual(j.total, i.total)

    def test_period_meter(self):
        p = M.PeriodMeter("daily")
        d1 = datetime(2026, 12, 14, 10, tzinfo=UTC)
        self.assertEqual(p.update(d1, 100.0), 0.0)
        self.assertEqual(p.update(d1 + timedelta(hours=3), 105.5), 5.5)
        self.assertEqual(p.update(d1 + timedelta(days=1), 107.0), 0.0)   # ny dag
        self.assertEqual(p.update(d1 + timedelta(days=1, hours=1), 110.0), 3.0)
        self.assertEqual(p.update(d1 + timedelta(days=1, hours=2), 5.0), 0.0)  # kilde nulstillet

    def test_window(self):
        w = M.Window(24)
        for h in range(0, 49):
            w.add(h * 3600, float(h))
        self.assertAlmostEqual(w.change(), 24.0)                         # kun seneste 24 t
        self.assertAlmostEqual(w.coverage(48 * 3600), 1.0)
        m = M.Window(1)
        m.add(0, 10.0); m.add(1800, 20.0)
        self.assertAlmostEqual(m.mean_step(3600), 15.0)                  # trinvist tidsvægtet
        self.assertIsNone(M.Window(1).change())

class Derived(unittest.TestCase):
    X = dict(power=1.0, **{"yield": 3.0}, pumpstate="on", flowtemp=35.0, ret=30.0, temp1=35.0, temp2=30.0, airinlet=2.0,
             hc1_desired=33.0, yieldhc=1000.0, yieldhwc=400.0, prhc=300.0, prhwc=150.0, totalenergy=500.0, starts=100.0,
             comp_hours=400.0, buildingflow=1300.0, systemflow=34.0, outside=2.0, hc1min=25.0, hc1max=55.0)
    P = dict(balancetemperatur=15.5, scop_eta=0.5, scop_radiatorskala=1.0, delta_t_maal=5, flow_maal=1400, flow_minimum=1200,
             konf_pumpe_varme=60, netabonnement=100, elaftale_abonnement=20, abonnement_fast_andel=50)

    def test_basic_and_derived(self):
        b = D.basic(self.X, 2.0, 1.5)
        self.assertEqual(b["varmeeffekt"], 4.0); self.assertEqual(b["cop"], 4.0); self.assertTrue(b["kompressor"])
        self.assertEqual(b["elomkostningsrate"], 2.0); self.assertEqual(b["varmeeffekt_rum"], 4.0)
        m = dict(el_i_dag=10, varme_i_dag=40, omkostning_i_dag=20, reference_i_dag=25, el_maned=100, varme_maned=380,
                 omkostning_maned=200, reference_maned=260, rumvarme_24t=60.0, rumvarme_24t_cov=1.0, udetemp_24t=2.0)
        ctx = dict(scop_start={"yh": 900, "eh": 250, "yw": 350, "ew": 130}, flow_type="Efter ΔT-mål", pump_card={20: 500, 60: 1300},
                   abon_fordeling="Fast andel", now=datetime(2026, 12, 14, tzinfo=UTC), kurve_sidst=datetime(2026, 12, 4, tzinfo=UTC),
                   install_years=3.0)
        d = D.derived(self.X, b, m, self.P, ctx)
        self.assertEqual(d["cop_i_dag"], 4.0); self.assertEqual(d["besparelse_i_dag"], 5.0)
        self.assertEqual(d["betalt_elpris_i_dag"], 2.0); self.assertEqual(d["varmepris_i_dag"], 0.5)
        self.assertAlmostEqual(d["scop_livstid"], (100 + 50 + 50 + 20) / (50 + 20), places=2)
        self.assertEqual(d["delta_t"], 5.0); self.assertEqual(d["varme_total"], 1900.0)
        self.assertEqual(d["kwh_pr_start"], 5.0); self.assertEqual(d["dage_siden_kurve"], 10.0)
        self.assertEqual(d["flow_maal_aktuelt"], 1200.0)                 # 4 kW/(5·1.163)=688 → minimum 1200
        self.assertEqual(d["malt_varmetab_pr_grad"], round(60 / 24 * 1000 / 13.5))
        self.assertEqual(d["abonnement_pr_dag"], round(120 * 12 / 365 * 0.5, 3))
        self.assertTrue(2.0 < d["scop_beregnet_rum"] < 6.0); self.assertTrue(2.0 < d["scop_beregnet_samlet"] < 6.0)
        self.assertIn("2 punkter", d["pumpe_flow_model"])

    def test_pump_fit(self):
        a, b, n, fit = D.pump_fit({20: 500, 60: 1300})
        self.assertTrue(fit); self.assertAlmostEqual(b, 20.0); self.assertAlmostEqual(a, 100.0)
        self.assertEqual(D.pump_card_update({50: 1000}, 50, 1200), {50: 1030})
        self.assertFalse(D.pump_fit({50: 1000})[3])

    def test_radiator_flow(self):
        self.assertEqual(D.radiator_flow(None, False, "2:0,16.5:1000"), 0)
        self.assertEqual(D.radiator_flow(9.25, True, "2:0,16.5:1000"), round(1000 * 7.25 / 14.5, -1))
        self.assertIsNone(D.radiator_flow(5, True, ""))

class Legionella(unittest.TestCase):
    def test_plan(self):
        now = datetime(2026, 12, 14, 12, tzinfo=UTC)
        P = dict(legionella_interval=7, legionella_vindue=1, legionella_blok_timer=1)
        def slots(h0, h1, price_fn):
            return [L.Slot(now + timedelta(minutes=15 * i), now + timedelta(minutes=15 * i + 15), price_fn(i)) for i in range(h0 * 4, h1 * 4)]
        known = slots(0, 24, lambda i: 0.2 if 20 <= i < 24 else 1.0)            # billig blok kl. 17-18
        p = dict(P)
        self.assertIsNone(L.legionella_plan(known, [], [], True, now, now - timedelta(days=3), p))   # før vinduet
        t = L.legionella_plan(known, [], [], True, now, now - timedelta(days=6, hours=12), p)
        self.assertEqual(t, now + timedelta(minutes=15 * 20))
        self.assertEqual(L.legionella_plan(known, [], [], True, now, now - timedelta(days=9), p), now)  # vindue udløbet → nu
        self.assertIsNone(L.legionella_plan(known, [], [], True, now, None, p))
        self.assertIsNone(L.legionella_plan(known, [], [], True, now, now - timedelta(days=7), p, enabled=False))

if __name__ == "__main__":
    unittest.main()


def test_period_meter_continues_carried_value():
    from datetime import datetime
    import importlib.util
    spec = importlib.util.spec_from_file_location("metrics", "custom_components/vaillant_smartstyring/metrics.py")
    m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)
    now = datetime(2026, 12, 16, 20, 0)
    pm = m.PeriodMeter("daily")
    pm.continue_from(now, 7.5)
    assert pm.update(now, 1000.0) == 7.5          # kilden står på 1000: base = 992,5
    assert pm.update(now, 1001.0) == 8.5
    assert pm.update(datetime(2026, 12, 17, 0, 1), 1002.0) == 0.0   # ny dag nulstiller
    pm2 = m.PeriodMeter("daily")
    pm2.continue_from(now, 3.0)
    assert pm2.update(datetime(2026, 12, 17, 0, 1), 50.0) == 0.0    # overtaget værdi hører til en anden dag
