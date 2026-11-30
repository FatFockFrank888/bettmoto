"""Offline-tester för FAS 3: tennis-Markov, serve-justering, Elo/trötthet, NBA-modell samt
devigging och stealth-Kelly (math_utils). Riktiga numeriska assertions, inga nätverksanrop.

Där det går verifieras implementationen mot OBEROENDE beräkningar (brute-force-DP utan sluten
deuce-formel, scipy.stats.norm direkt i testet) så att testerna inte upprepar samma eventuella bugg.
"""
from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta, timezone
from math import comb

import pytest
from scipy.stats import norm

from src.models import nba_model as nba
from src.models import tennis_model as tm
from src.models.nba_model import NbaPlayerAvailability, NbaTeamInputs, predict_nba_game
from src.models.tennis_model import TennisPlayerInputs, predict_tennis_match
from src.utils.math_utils import calculate_stealth_kelly, devig_multiplicative

NOW = datetime(2026, 11, 29, 18, 0, tzinfo=timezone.utc)


# =========================================================== oberoende referenser
def _brute_game(p: float) -> float:
    """Poäng-för-poäng-DP, deuce-loop avkapad efter många varv (konvergerar geometriskt)."""
    from functools import lru_cache

    @lru_cache(maxsize=None)
    def r(a: int, b: int) -> float:
        if a >= 4 and a - b >= 2:
            return 1.0
        if b >= 4 and b - a >= 2:
            return 0.0
        if a + b > 400:
            return 0.5
        return p * r(a + 1, b) + (1 - p) * r(a, b + 1)

    return r(0, 0)


def _brute_tiebreak(pa: float, pb: float, a_first: bool) -> float:
    """Tiebreak utan sluten form vid lika läge: explicit 1-2-2-2-serve, avkapad djup rekursion."""
    import sys
    from functools import lru_cache
    sys.setrecursionlimit(10000)

    @lru_cache(maxsize=None)
    def r(a: int, b: int) -> float:
        if a >= 7 and a - b >= 2:
            return 1.0
        if b >= 7 and b - a >= 2:
            return 0.0
        if a + b > 600:
            return 0.5
        n = a + b
        first = ((n + 1) // 2) % 2 == 0
        a_srv = first if a_first else not first
        pp = pa if a_srv else 1 - pb
        return pp * r(a + 1, b) + (1 - pp) * r(a, b + 1)

    return r(0, 0)


def _player(**kw) -> TennisPlayerInputs:
    base = dict(spw_pct=0.64, rpw_pct=0.38, overall_win_pct=0.60, win_vs_lefty_pct=0.55,
                win_vs_tall_pct=0.58, win_vs_short_pct=0.65, hand="R", height_cm=186,
                elo_hard=1800.0, elo_clay=1750.0, elo_grass=1700.0)
    base.update(kw)
    return TennisPlayerInputs(**base)


# ===================================================================== GAME
def test_game_formula_exact_points():
    assert tm.game_win_probability(0.5) == 0.5
    assert tm.game_win_probability(0.6) == pytest.approx(0.7357, abs=0.001)
    assert tm.game_win_probability(0.0) == 0.0
    assert tm.game_win_probability(1.0) == 1.0


def test_game_formula_matches_point_recursion():
    for p in (0.3, 0.55, 0.62, 0.7, 0.85):
        assert tm.game_win_probability(p) == pytest.approx(_brute_game(p), abs=1e-12)


def test_game_formula_rejects_out_of_range():
    with pytest.raises(ValueError):
        tm.game_win_probability(1.2)


# ================================================================= TIEBREAK
def test_tiebreak_server_pattern_1_2_2_2():
    pattern = [tm._tiebreak_server_is_first(n) for n in range(9)]
    assert pattern == [True, False, False, True, True, False, False, True, True]


@pytest.mark.parametrize("pa,pb,first", [(0.65, 0.60, True), (0.65, 0.60, False), (0.55, 0.72, True)])
def test_tiebreak_matches_bruteforce(pa, pb, first):
    assert tm.tiebreak_win_probability(pa, pb, first) == pytest.approx(_brute_tiebreak(pa, pb, first), abs=1e-12)


def test_tiebreak_symmetric_and_favours_better_server():
    assert tm.tiebreak_win_probability(0.63, 0.63, True) == pytest.approx(0.5, abs=1e-12)
    assert tm.tiebreak_win_probability(0.63, 0.63, False) == pytest.approx(0.5, abs=1e-12)
    assert tm.tiebreak_win_probability(0.70, 0.60, True) > 0.5


# ====================================================================== SET
def test_set_symmetric_equal_players():
    for p in (0.55, 0.62, 0.75):
        assert tm.set_win_probability(p, p) == pytest.approx(0.5, abs=1e-12)


def test_set_matches_independent_game_level_bruteforce():
    pa, pb = 0.66, 0.61
    ga, gb = tm.game_win_probability(pa), 1 - tm.game_win_probability(pb)
    tb = _brute_tiebreak(pa, pb, True)   # vid 6-6: game 13 är A:s (jämnt index 12)
    from functools import lru_cache

    @lru_cache(maxsize=None)
    def r(x: int, y: int) -> float:
        if x >= 6 and x - y >= 2:
            return 1.0
        if y >= 6 and y - x >= 2:
            return 0.0
        if x == 6 and y == 6:
            return tb
        g = ga if (x + y) % 2 == 0 else gb
        return g * r(x + 1, y) + (1 - g) * r(x, y + 1)

    assert tm.set_win_probability(pa, pb) == pytest.approx(r(0, 0), abs=1e-12)


# ==================================================================== MATCH
@pytest.mark.parametrize("best_of", [3, 5])
@pytest.mark.parametrize("p", [0.55, 0.64, 0.72])
def test_match_symmetric_gives_half(best_of, p):
    assert tm.markov_match_win_probability(p, p, best_of) == pytest.approx(0.5, abs=1e-12)


def test_match_combinatorics_against_set_probability():
    s = tm.set_win_probability(0.67, 0.62)
    assert tm.markov_match_win_probability(0.67, 0.62, 3) == pytest.approx(s**2 * (1 + 2 * (1 - s)), abs=1e-14)
    expected_bo5 = sum(comb(2 + k, k) * s**3 * (1 - s) ** k for k in range(3))
    assert tm.markov_match_win_probability(0.67, 0.62, 5) == pytest.approx(expected_bo5, abs=1e-14)


@pytest.mark.parametrize("best_of", [3, 5])
def test_match_strictly_monotone_in_p_serve_a(best_of):
    probs = [tm.markov_match_win_probability(p, 0.62, best_of) for p in (0.55, 0.60, 0.62, 0.65, 0.70, 0.80)]
    assert all(b > a for a, b in zip(probs, probs[1:]))


def test_best_of_5_more_extreme_than_best_of_3():
    bo3 = tm.markov_match_win_probability(0.68, 0.62, 3)
    bo5 = tm.markov_match_win_probability(0.68, 0.62, 5)
    assert bo3 > 0.5 and bo5 > bo3
    assert abs(bo5 - 0.5) > abs(bo3 - 0.5)


def test_match_validation():
    with pytest.raises(ValueError):
        tm.markov_match_win_probability(0.0, 0.6, 3)
    with pytest.raises(ValueError):
        tm.markov_match_win_probability(0.6, 1.0, 3)
    with pytest.raises(ValueError):
        tm.markov_match_win_probability(0.6, 0.6, 4)


# ======================================================== SERVE-JUSTERING
def test_adjusted_serve_lefty_opponent_atp():
    a = _player(spw_pct=0.66, rpw_pct=0.40, overall_win_pct=0.70, win_vs_lefty_pct=0.60, height_cm=188)
    b = _player(spw_pct=0.64, rpw_pct=0.36, hand="L", height_cm=185)
    # A: 0.66 - (0.36 - 0.38) + 0.15*(0.60 - 0.70) = 0.66 + 0.02 - 0.015 = 0.665
    assert tm.adjusted_serve_probability(a, b, "ATP") == pytest.approx(0.665, abs=1e-12)
    # B (A högerhänt, 188 cm -> inga termer): 0.64 - (0.40 - 0.38) = 0.62
    assert tm.adjusted_serve_probability(b, a, "ATP") == pytest.approx(0.62, abs=1e-12)


def test_adjusted_serve_tall_opponent_wta():
    a = _player(spw_pct=0.58, rpw_pct=0.45, overall_win_pct=0.60, win_vs_tall_pct=0.50)
    b = _player(rpw_pct=0.40, hand="R", height_cm=195)
    # 0.58 - (0.40 - 0.43) + 0.15*(0.50 - 0.60) = 0.58 + 0.03 - 0.015 = 0.595
    assert tm.adjusted_serve_probability(a, b, "WTA") == pytest.approx(0.595, abs=1e-12)


def test_adjusted_serve_short_and_lefty_combined():
    a = _player(spw_pct=0.62, overall_win_pct=0.60, win_vs_lefty_pct=0.70, win_vs_short_pct=0.68)
    b = _player(rpw_pct=0.41, hand="L", height_cm=178)
    # 0.62 - 0.03 + 0.15*0.10 + 0.15*0.08 = 0.617
    assert tm.adjusted_serve_probability(a, b, "ATP") == pytest.approx(0.617, abs=1e-12)


def test_adjusted_serve_missing_modifier_contributes_zero():
    a = _player(spw_pct=0.66, win_vs_lefty_pct=None, win_vs_tall_pct=None)
    b = _player(rpw_pct=0.38, hand="L", height_cm=200)
    assert tm.adjusted_serve_probability(a, b, "ATP") == pytest.approx(0.66, abs=1e-12)
    b_unknown_height = _player(rpw_pct=0.38, hand="U", height_cm=None)
    assert tm.adjusted_serve_probability(a, b_unknown_height, "ATP") == pytest.approx(0.66, abs=1e-12)


def test_adjusted_serve_clipped():
    assert tm.adjusted_serve_probability(_player(spw_pct=0.97), _player(rpw_pct=0.30), "ATP") == 0.95
    assert tm.adjusted_serve_probability(_player(spw_pct=0.10), _player(rpw_pct=0.60), "ATP") == 0.05


# ===================================================== INSUFFICIENT_DATA
def test_missing_spw_gives_insufficient_data():
    r = predict_tennis_match(_player(spw_pct=None), _player(), "ATP", "hard", 3, NOW)
    assert r.status == "INSUFFICIENT_DATA"
    assert r.model_prob_a is None and r.markov_prob_a is None and r.elo_prob_a is None
    assert r.missing_fields == ["player_a.spw_pct"]


def test_missing_surface_elo_gives_insufficient_data_without_overall_fallback():
    b = replace(_player(), elo_clay=None)
    r = predict_tennis_match(_player(), b, "ATP", "clay", 3, NOW)
    assert r.status == "INSUFFICIENT_DATA" and r.model_prob_a is None
    assert r.missing_fields == ["player_b.elo_clay"]
    # samma spelare på hardcourt (elo_hard finns) -> OK
    assert predict_tennis_match(_player(), b, "ATP", "hard", 3, NOW).status == "OK"


def test_missing_fields_lists_all():
    r = predict_tennis_match(_player(rpw_pct=None, elo_grass=None), _player(spw_pct=None), "WTA", "grass", 3, NOW)
    assert r.missing_fields == ["player_a.rpw_pct", "player_a.elo_grass", "player_b.spw_pct"]


def test_naive_match_time_rejected():
    with pytest.raises(ValueError):
        predict_tennis_match(_player(), _player(), "ATP", "hard", 3, datetime(2026, 11, 29, 18, 0))


def test_nan_core_field_treated_as_missing_not_as_valid_zero():
    """En NaN (t.ex. läckt in via en pandas-beräkning innan skrivning till DB) ska ge
    INSUFFICIENT_DATA precis som None - ALDRIG tyst accepteras som ett giltigt tal."""
    r = predict_tennis_match(_player(spw_pct=float("nan")), _player(), "ATP", "hard", 3, NOW)
    assert r.status == "INSUFFICIENT_DATA" and r.missing_fields == ["player_a.spw_pct"]
    r2 = predict_tennis_match(_player(), _player(elo_hard=float("nan")), "ATP", "hard", 3, NOW)
    assert r2.status == "INSUFFICIENT_DATA" and r2.missing_fields == ["player_b.elo_hard"]


def test_count_fatigue_factors_rejects_naive_match_time_directly():
    """Skydd i djupet, inte bara via predict_tennis_match: ett direktanrop med naiv match_time
    ska också kastas, inte ge ett TypeError vid subtraktionen längre ner."""
    with pytest.raises(ValueError):
        tm.count_fatigue_factors(_player(), datetime(2026, 11, 29, 18, 0))


# =========================================================== Elo-blend
def test_full_blend_formula():
    a, b = _player(spw_pct=0.67, elo_hard=1900.0), _player(spw_pct=0.63, elo_hard=1800.0)
    r = predict_tennis_match(a, b, "ATP", "hard", 3, NOW)
    p_a, p_b = 0.67 - (0.38 - 0.38), 0.63 - (0.38 - 0.38)
    markov = tm.markov_match_win_probability(p_a, p_b, 3)
    elo = 1 / (1 + 10 ** ((1800 - 1900) / 400))
    assert r.status == "OK" and r.missing_fields == []
    assert r.markov_prob_a == pytest.approx(markov, abs=1e-14)
    assert r.elo_prob_a == pytest.approx(elo, abs=1e-14)
    assert r.elo_prob_a == pytest.approx(0.640065, abs=1e-6)
    assert r.model_prob_a == pytest.approx(0.65 * markov + 0.35 * elo, abs=1e-14)


def test_extreme_elo_pulls_towards_elo_favourite():
    # A är något sämre servare men enorm Elo-favorit
    a, b = _player(spw_pct=0.62, elo_hard=1800.0), _player(spw_pct=0.64, elo_hard=1200.0)
    r = predict_tennis_match(a, b, "ATP", "hard", 3, NOW)
    assert r.markov_prob_a < 0.5
    assert r.elo_prob_a == pytest.approx(1 / (1 + 10 ** (-1.5)), abs=1e-12)   # ~0.9693
    assert r.model_prob_a > r.markov_prob_a + 0.15
    assert r.model_prob_a > 0.5


def test_swap_players_is_complementary():
    a, b = _player(spw_pct=0.68, elo_hard=1850.0, hand="L"), _player(spw_pct=0.63, height_cm=196)
    ab = predict_tennis_match(a, b, "ATP", "hard", 5, NOW)
    ba = predict_tennis_match(b, a, "ATP", "hard", 5, NOW)
    assert ab.model_prob_a + ba.model_prob_a == pytest.approx(1.0, abs=1e-9)


# ============================================================ TRÖTTHET
def test_fatigue_minutes_lowers_probability_by_0_015():
    a, b = _player(), _player(spw_pct=0.63)
    base = predict_tennis_match(a, b, "ATP", "hard", 3, NOW)
    tired = predict_tennis_match(replace(a, minutes_played_7d=350), b, "ATP", "hard", 3, NOW)
    assert tired.fatigue_factors_a == 1 and tired.fatigue_factors_b == 0
    assert tired.model_prob_a < base.model_prob_a
    assert base.model_prob_a - tired.model_prob_a == pytest.approx(0.015, abs=1e-12)


def test_fatigue_threshold_is_strictly_above_300():
    assert tm.count_fatigue_factors(_player(minutes_played_7d=300), NOW) == 0
    assert tm.count_fatigue_factors(_player(minutes_played_7d=301), NOW) == 1
    assert tm.count_fatigue_factors(_player(minutes_played_7d=None), NOW) == 0


def test_fatigue_long_match_rule():
    yday = NOW - timedelta(days=1)
    assert tm.count_fatigue_factors(_player(last_match_date=yday, last_match_sets_played=5), NOW) == 1
    assert tm.count_fatigue_factors(_player(last_match_date=yday, last_match_sets_played=3,
                                            last_match_total_games=26), NOW) == 1
    assert tm.count_fatigue_factors(_player(last_match_date=yday, last_match_sets_played=3,
                                            last_match_total_games=25), NOW) == 0
    assert tm.count_fatigue_factors(_player(last_match_date=NOW - timedelta(days=2, minutes=1),
                                            last_match_sets_played=5), NOW) == 0
    assert tm.count_fatigue_factors(_player(last_match_date=None, last_match_sets_played=5), NOW) == 0
    assert tm.count_fatigue_factors(_player(last_match_date=yday, last_match_sets_played=None,
                                            last_match_total_games=None), NOW) == 0
    both = _player(minutes_played_7d=420, last_match_date=yday, last_match_total_games=30)
    assert tm.count_fatigue_factors(both, NOW) == 2


def test_fatigue_net_adjustment_preserves_normalisation():
    yday = NOW - timedelta(hours=20)
    a = _player(minutes_played_7d=420, last_match_date=yday, last_match_total_games=30)   # 2 faktorer
    b = _player(spw_pct=0.62, minutes_played_7d=310)                                     # 1 faktor
    base = predict_tennis_match(replace(a, minutes_played_7d=None, last_match_date=None),
                                replace(b, minutes_played_7d=None), "ATP", "hard", 3, NOW)
    r = predict_tennis_match(a, b, "ATP", "hard", 3, NOW)
    assert (r.fatigue_factors_a, r.fatigue_factors_b) == (2, 1)
    assert r.model_prob_a == pytest.approx(base.model_prob_a - 0.015, abs=1e-12)
    assert r.model_prob_a + r.model_prob_b == 1.0
    # lika många faktorer -> ingen nettoeffekt
    even = predict_tennis_match(a, replace(b, last_match_date=yday, last_match_sets_played=5), "ATP", "hard", 3, NOW)
    assert even.model_prob_a == pytest.approx(base.model_prob_a, abs=1e-12)
    assert even.model_prob_a + even.model_prob_b == 1.0


# ===================================================================== NBA
HOME = NbaTeamInputs(pace_last10=100.0, pace_season=98.0, ortg=118.0, drtg=112.0, is_back_to_back=False)
AWAY = NbaTeamInputs(pace_last10=96.0, pace_season=97.0, ortg=114.0, drtg=115.0, is_back_to_back=False)
LG_PACE, LG_ORTG = 98.0, 115.0
EVEN = NbaTeamInputs(pace_last10=98.0, pace_season=98.0, ortg=115.0, drtg=115.0, is_back_to_back=False)


def _game(home=HOME, away=AWAY, hp=(), ap=(), city="Boston"):
    return predict_nba_game(home, away, list(hp), list(ap), city, LG_PACE, LG_ORTG)


def test_nba_pace_ortg_points_manual():
    assert nba.team_pace(HOME) == pytest.approx(99.2, abs=1e-12)
    assert nba.team_pace(AWAY) == pytest.approx(96.4, abs=1e-12)
    exp_pace = 99.2 * 96.4 / 98.0                       # 97.580408...
    assert exp_pace == pytest.approx(97.5804, abs=1e-4)
    exp_ortg_h = 118.0 + (115.0 - 115.0)                # 118
    exp_ortg_a = 114.0 + (112.0 - 115.0)                # 111
    pts_h, pts_a = exp_ortg_h * exp_pace / 100.0, exp_ortg_a * exp_pace / 100.0
    assert pts_h == pytest.approx(115.1449, abs=1e-4) and pts_a == pytest.approx(108.3143, abs=1e-4)
    r = _game()
    assert r.exp_total_points == pytest.approx(pts_h + pts_a, abs=1e-12)   # 223.459...
    assert r.margin == pytest.approx(pts_h - pts_a + 2.3, abs=1e-12)        # 6.8306 + 2.3
    assert r.margin == pytest.approx(9.1306, abs=1e-4)
    assert r.blowout_risk is False and r.redistributed_usage_notes == []


def test_nba_home_court_advantage():
    assert _game(EVEN, EVEN).margin == pytest.approx(2.3, abs=1e-12)


def test_nba_away_back_to_back():
    assert _game(EVEN, replace(EVEN, is_back_to_back=True)).margin == pytest.approx(2.3 - 2.2, abs=1e-12)


def test_nba_home_back_to_back():
    assert _game(replace(EVEN, is_back_to_back=True), EVEN).margin == pytest.approx(2.3 - 1.4, abs=1e-12)


def test_nba_denver_altitude_penalises_away_team():
    base = _game(EVEN, EVEN, city="Boston").margin
    denver = _game(EVEN, EVEN, city="Denver").margin
    assert denver - base == pytest.approx(1.5, abs=1e-12)
    assert _game(EVEN, EVEN, city=" denver ").margin == pytest.approx(denver, abs=1e-12)
    # realistiskt ESPN-liknande venue-fält ("Stad, delstat/land") ska också matcha, inte missas tyst
    assert _game(EVEN, EVEN, city="Denver, CO").margin == pytest.approx(denver, abs=1e-12)
    assert _game(EVEN, EVEN, city="Ball Arena, Denver, Colorado").margin == pytest.approx(denver, abs=1e-12)


def test_nba_unknown_player_status_raises_instead_of_silently_ignored():
    """En felstavad/fel-casead status (t.ex. 'OUT' eller 'confirmed_out') ska INTE tyst behandlas
    som frisk/närvarande - det vore en tyst gissning att spelaren inte påverkar matchen."""
    bad = NbaPlayerAvailability(usage_rate_pct=25.0, on_off_net_rating_diff=6.0, avg_minutes=32.0,
                                status="OUT")  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        _game(hp=[bad])
    bad_case = replace(bad, status="confirmed_out")  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        _game(hp=[bad_case])


def test_nba_confirmed_out_player_lowers_own_team_margin_exactly():
    star = NbaPlayerAvailability(usage_rate_pct=31.5, on_off_net_rating_diff=8.0, avg_minutes=36.0,
                                 status="CONFIRMED_OUT", name="Star")
    base = _game()
    home_out = _game(hp=[star])
    assert home_out.margin - base.margin == pytest.approx(-8.0 * 36.0 / 48.0, abs=1e-12)   # -6.0
    away_out = _game(ap=[replace(star, status="DOUBTFUL")])
    assert away_out.margin - base.margin == pytest.approx(+6.0, abs=1e-12)
    assert home_out.exp_total_points == pytest.approx(base.exp_total_points, abs=1e-12)
    assert len(home_out.redistributed_usage_notes) == 1
    assert "usage_rate_pct=31.5" in home_out.redistributed_usage_notes[0]
    assert "Star" in home_out.redistributed_usage_notes[0]


def test_nba_healthy_questionable_probable_do_not_affect_margin():
    base = _game()
    for status in ("HEALTHY", "QUESTIONABLE", "PROBABLE"):
        p = NbaPlayerAvailability(usage_rate_pct=28.0, on_off_net_rating_diff=12.0, avg_minutes=34.0, status=status)
        r = _game(hp=[p], ap=[p])
        assert r.margin == base.margin and r.redistributed_usage_notes == []


def test_nba_multiple_absent_players_sum():
    p1 = NbaPlayerAvailability(25.0, 6.0, 32.0, "CONFIRMED_OUT")
    p2 = NbaPlayerAvailability(18.0, -2.0, 24.0, "DOUBTFUL")
    delta = _game(hp=[p1, p2]).margin - _game().margin
    assert delta == pytest.approx(-6.0 * 32 / 48 + 2.0 * 24 / 48, abs=1e-12)   # -4.0 + 1.0


def test_nba_absent_player_missing_data_raises():
    bad = NbaPlayerAvailability(25.0, None, 32.0, "CONFIRMED_OUT")  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        _game(hp=[bad])


def test_nba_missing_team_data_raises():
    with pytest.raises(ValueError):
        _game(home=replace(HOME, ortg=None))  # type: ignore[arg-type]


def _absent(diff: float) -> NbaPlayerAvailability:
    return NbaPlayerAvailability(usage_rate_pct=20.0, on_off_net_rating_diff=diff, avg_minutes=48.0,
                                 status="CONFIRMED_OUT")


def test_nba_blowout_threshold():
    # Lika lag: margin = 2.3 + diff (bortaspelare borta med 48 min)
    under = _game(EVEN, EVEN, ap=[_absent(9.19)])
    over = _game(EVEN, EVEN, ap=[_absent(9.21)])
    assert under.margin == pytest.approx(11.49, abs=1e-9) and under.blowout_risk is False
    assert over.margin == pytest.approx(11.51, abs=1e-9) and over.blowout_risk is True
    neutral_total = 2 * 115.0 * 98.0 / 100.0
    assert under.exp_total_points == pytest.approx(neutral_total, abs=1e-12)
    assert over.exp_total_points == pytest.approx(neutral_total - 2.5, abs=1e-12)
    # negativ blowout (bortalaget stort favoritlag)
    neg = _game(EVEN, EVEN, hp=[_absent(14.0)])
    assert neg.margin == pytest.approx(-11.7, abs=1e-9) and neg.blowout_risk is True


def test_nba_probabilities_against_scipy():
    r = _game()
    assert r.h2h_win_prob_home == pytest.approx(norm.cdf(r.margin / 11.5), abs=1e-15)
    assert r.h2h_win_prob_home == pytest.approx(0.7864, abs=1e-3)
    # Bookmaker-konvention: -5.5 = hemmafavorit med 5.5 -> täcker om marginal > 5.5
    assert nba.spread_cover_probability(9.0, -5.5) == pytest.approx(norm.cdf((9.0 - 5.5) / 11.5), abs=1e-15)
    assert nba.spread_cover_probability(9.0, +3.5) == pytest.approx(norm.cdf((9.0 + 3.5) / 11.5), abs=1e-15)
    assert nba.spread_cover_probability(5.5, -5.5) == pytest.approx(0.5, abs=1e-15)
    assert nba.spread_cover_probability(r.margin, 0.0) == pytest.approx(r.h2h_win_prob_home, abs=1e-15)
    assert nba.over_probability(228.0, 224.5) == pytest.approx(norm.cdf(3.5 / 13.5), abs=1e-15)
    assert nba.over_probability(220.0, 220.0) == 0.5


# ============================================================ math_utils
def test_devig_multiplicative():
    p = devig_multiplicative([1.90, 1.90])
    assert p == pytest.approx([0.5, 0.5], abs=1e-15)
    p = devig_multiplicative([1.50, 2.70])
    imp = [1 / 1.5, 1 / 2.7]
    assert p == pytest.approx([imp[0] / sum(imp), imp[1] / sum(imp)], abs=1e-15)
    assert p[0] == pytest.approx(0.642857, abs=1e-6)
    assert sum(devig_multiplicative([2.2, 3.4, 3.3])) == pytest.approx(1.0, abs=1e-15)
    with pytest.raises(ValueError):
        devig_multiplicative([1.0, 2.0])
    with pytest.raises(ValueError):
        devig_multiplicative([2.0])


def test_stealth_kelly_pass_and_rounding():
    # E = 0.55*2.0 - 1 = 0.10; f* = 0.10/1.0 = 0.10; 0.2*f* = 0.02 (< 2.5%) -> 0.02*10000 = 200
    r = calculate_stealth_kelly(0.55, 2.0, 10_000)
    assert r["status"] == "PASS"
    assert r["edge_pct"] == pytest.approx(10.0, abs=1e-9)
    assert r["full_kelly_fraction"] == pytest.approx(0.10, abs=1e-12)
    assert r["applied_fraction"] == pytest.approx(0.02, abs=1e-12)
    assert r["stake_sek"] == 200.0
    # E = 0.5*2.1 - 1 = 0.05; f* = 0.05/1.1; 0.2*f* = 0.0090909 -> 909.09 SEK -> 900
    r = calculate_stealth_kelly(0.5, 2.1, 100_000)
    assert r["status"] == "PASS" and r["stake_sek"] == 900.0
    # minimiinsats 100 SEK
    assert calculate_stealth_kelly(0.5, 2.1, 1_000)["stake_sek"] == 100.0


def test_stealth_kelly_cap_at_2_5_pct():
    # E = 0.735*1.5 - 1 = 0.1025; f* = 0.1025/0.5 = 0.205; 0.2*f* = 0.041 > 0.025 -> taket slår till
    r = calculate_stealth_kelly(0.735, 1.5, 100_000)
    assert r["edge_pct"] == pytest.approx(10.25, abs=1e-9)
    assert r["full_kelly_fraction"] == pytest.approx(0.205, abs=1e-12)
    assert r["status"] == "PASS"
    assert r["applied_fraction"] == pytest.approx(0.025, abs=1e-12)
    assert r["stake_sek"] == 2500.0


def test_stealth_kelly_edge_window_rejects():
    low = calculate_stealth_kelly(0.51, 2.0, 10_000)      # E = 2%
    assert low["status"] == "REJECT_LOW_EDGE" and low["stake_sek"] == 0.0
    high = calculate_stealth_kelly(0.60, 2.0, 10_000)     # E = 20%
    assert high["status"] == "REJECT_ANOMALY" and high["stake_sek"] == 0.0 and high["applied_fraction"] == 0.0
    with pytest.raises(ValueError):
        calculate_stealth_kelly(1.2, 2.0, 10_000)


def test_pipeline_tennis_prob_into_kelly():
    """Modellsannolikhet -> devig av marknad -> Kelly: kedjan fungerar end-to-end med giltiga typer."""
    r = predict_tennis_match(_player(spw_pct=0.67, elo_hard=1880.0), _player(spw_pct=0.63), "ATP", "hard", 3, NOW)
    market = devig_multiplicative([1.80, 2.05])
    k = calculate_stealth_kelly(r.model_prob_a, 1.80, 50_000)
    assert 0.0 < r.model_prob_a < 1.0 and sum(market) == pytest.approx(1.0)
    assert k["edge_pct"] == pytest.approx((r.model_prob_a * 1.80 - 1) * 100, abs=1e-9)
    assert k["status"] in ("PASS", "REJECT_LOW_EDGE", "REJECT_ANOMALY")
