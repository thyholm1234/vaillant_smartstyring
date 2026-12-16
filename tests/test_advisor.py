import importlib, random, sys, types

from pathlib import Path

PKG = Path(__file__).resolve().parent.parent / "custom_components" / "vaillant_smartstyring"
if "vs" not in sys.modules:
    pkg = types.ModuleType("vs"); pkg.__path__ = [str(PKG)]; sys.modules["vs"] = pkg
A = importlib.import_module("vs.advisor")
L = importlib.import_module("vs.learning")
G = importlib.import_module("vs.logic")


def test_required_flow_monotone_and_hits_design():
    f = [A.required_flow(t, 21.0, 0.2, 45.0) for t in (-12, -5, 0, 5, 10)]
    assert f == sorted(f, reverse=True)                      # kolde dage kræver højere fremløb
    assert abs(f[0] - (45.0 + A.MARGIN)) < 0.01              # ved dimensionerende udetemp = designfremløb + margin
    assert A.required_flow(25, 21.0, 0.2, 45.0) < 25         # ingen varmebehov → lavt fremløb


def _cop(t_out, t_flow):
    return G.cop_at(t_out, t_flow)


def test_advise_saves_when_curve_too_high_and_not_when_tight():
    high = lambda t: G.flow_temp_for(t, 30, 55, 17)
    res = A.advise(a=0.2, t_in=21, design_flow=45, curve=high, cop=_cop, price=2.0, fmin=30, fmax=55, balance=17)
    assert res["overskud_k"] > 3 and res["besparelse_kr"] > 0 and res["anbefalet_fmax"] < 55
    tight = lambda t: A.required_flow(t, 21, 0.2, 45)
    res2 = A.advise(a=0.2, t_in=21, design_flow=45, curve=tight, cop=_cop, price=2.0, fmin=30, fmax=46, balance=17)
    assert res2["besparelse_kr"] == 0 and res2["overskud_k"] == 0


def test_advise_invalid_inputs():
    assert A.advise(a=0.0, t_in=21, design_flow=45, curve=lambda t: 35, cop=_cop, price=1, fmin=30, fmax=50, balance=17) is None
    assert A.advise(a=0.2, t_in=21, design_flow=20, curve=lambda t: 35, cop=_cop, price=1, fmin=30, fmax=50, balance=17) is None


def _feed(true_slope, n=4000, seed=1):
    rnd = random.Random(seed)
    c = L.CopLearner()
    for _ in range(n):
        t_out = rnd.choice([-2, 0, 2, 4, 6]); t_flow = 35.0
        load = rnd.uniform(0.3, 1.0)
        model = G.cop_at(t_out, t_flow)
        factor = 1 - true_slope * max(0.0, load - c.LOAD_KNEE)
        cop = model * factor * rnd.gauss(1, 0.02)
        el = 1.0 + 4 * load
        c.observe(600, el, el * cop, t_out, t_flow, model, load)
    return c


def test_learner_recovers_load_slope():
    assert abs(_feed(0.35).load_slope() - 0.35) < 0.07
    assert _feed(0.0).load_slope() < 0.1


def test_learner_slope_persists_and_defaults():
    assert L.CopLearner().load_slope() == L.CopLearner.SLOPE_PRIOR
    c = _feed(0.35); d = L.CopLearner(); d.load(c.dump())
    assert d.load_slope() == c.load_slope()
