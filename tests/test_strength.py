"""Styrkepoäng 1-10 (consensus_engine.strength): hjälpmedel som inte filtrerar något."""
from src.agents import consensus_engine as ce


def _s(**kw):
    base = dict(value=0.045, odds=2.2, fairs={"pinnacle": 0.50, "smarkets": 0.502, "draftkings": 0.499},
                pin_limit=3000.0, open_fairs={"pinnacle": 0.48, "smarkets": 0.48, "draftkings": 0.48},
                kambi_prices=[2.20, 2.20], hours_left=4.0)
    base.update(kw)
    return ce.strength(**base)


def test_best_case_high_and_range():
    r = _s()
    assert 9 <= r["score"] <= 10
    assert all(1 <= v <= 10 for v in r["parts"].values())


def test_weak_case_low():
    r = ce.strength(0.099, 5.8, {"pinnacle": 0.18}, 500.0, {"pinnacle": 0.21}, [5.8, 4.6], 23.0)
    assert r["score"] <= 4


def test_missing_info_is_neutral_not_bonus():
    r = ce.strength(0.045, 2.2, {"pinnacle": 0.5, "smarkets": 0.5}, None, None, None, None)
    assert r["parts"]["move"] == r["parts"]["price"] == r["parts"]["time"] == 6   # 0.5 -> 1+9*0.5 = 5.5 -> 6
    assert 1 <= r["score"] <= 10


def test_edge_plateau_and_penalty_near_cap():
    assert _s(value=0.045)["parts"]["edge"] > _s(value=0.02)["parts"]["edge"]
    assert _s(value=0.045)["parts"]["edge"] > _s(value=0.099)["parts"]["edge"]


def test_reference_moving_against_us_lowers_score():
    toward = _s(open_fairs={"pinnacle": 0.47})["parts"]["move"]
    against = _s(open_fairs={"pinnacle": 0.53})["parts"]["move"]
    assert toward > against


def test_lone_kambi_outlier_price_lowers_price_part():
    assert _s(kambi_prices=[2.20, 2.20])["parts"]["price"] > _s(kambi_prices=[2.40, 2.00])["parts"]["price"]


def test_more_agreeing_sources_and_liquidity_help():
    solo = _s(fairs={"pinnacle": 0.50}, pin_limit=500.0)["parts"]["sources"]
    trio = _s()["parts"]["sources"]
    assert trio > solo


def test_closer_to_kickoff_not_worse():
    assert _s(hours_left=3.0)["parts"]["time"] >= _s(hours_left=20.0)["parts"]["time"]


def test_weights_sum_to_one():
    assert abs(sum(ce.STRENGTH_WEIGHTS.values()) - 1.0) < 1e-9


def test_soccer_profile_unchanged_and_other_sports_differ():
    soccer = _s()                                    # standardprofil = fotboll, samma värden som före sportprofilerna
    assert soccer == _s(sport="soccer")
    # 8 h före start: fotboll full tidspoäng; tennis (4 h) har redan börjat tappa
    assert _s(hours_left=8.0, sport="soccer")["parts"]["time"] == 10
    assert _s(hours_left=8.0, sport="tennis")["parts"]["time"] < 10
    # tennis-favorit (odds 1.25) är inte straffad som i fotboll (där ligger intervallet 1.40-6.00)
    assert _s(odds=1.25, sport="tennis")["parts"]["odds"] > _s(odds=1.25, sport="soccer")["parts"]["odds"]
    # värde 13 %: inom andra sporters tak (15 %), men fortfarande lågt poängsatt
    assert _s(value=0.13, sport="nba")["parts"]["edge"] <= 3
