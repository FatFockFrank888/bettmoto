"""Tester för etapp 3:s linjemodeller: NBA push-korrekta spread/total-sannolikheter och tennisens
exakta games-fördelning (src/models/tennis_lines.py). Verifieras mot OBEROENDE referenser:
den befintliga Markov-modellen, en oberoende bakåtrekursion och en seedad Monte Carlo-simulering
som spelar matcher poäng för poäng med explicit serveordning."""
from __future__ import annotations

import random
from functools import lru_cache

import pytest
from scipy.stats import norm

from src.models import nba_model as nba
from src.models.tennis_lines import (
    build_tennis_line_model,
    calibrate_serve_probabilities,
    match_outcome_distribution,
    set_score_distribution,
)
from src.models.tennis_model import game_win_probability, markov_match_win_probability, set_win_probability, tiebreak_win_probability


# ======================================================================= NBA
def test_side_spread_half_line_equals_existing_cover_probability():
    for margin in (-8.0, 0.0, 3.2, 12.5):
        for line in (-5.5, 2.5, 0.5):
            p_win, p_push = nba.side_spread_probs(margin, line)
            assert p_win == pytest.approx(nba.spread_cover_probability(margin, line), abs=1e-15)
            assert p_push == 0.0


def test_side_spread_integer_line_has_continuity_corrected_push():
    margin, line = 4.0, -5.0   # täcker om faktisk marginal >= 6, push om exakt 5
    p_win, p_push = nba.side_spread_probs(margin, line)
    assert p_win == pytest.approx(1 - norm.cdf((5.5 - 4.0) / nba.MARGIN_SD), abs=1e-12)
    assert p_push == pytest.approx(norm.cdf((5.5 - 4.0) / nba.MARGIN_SD) - norm.cdf((4.5 - 4.0) / nba.MARGIN_SD), abs=1e-12)
    # vinst + förlust + push = 1 och förlust motsvarar marginal <= 4
    p_loss = norm.cdf((4.5 - 4.0) / nba.MARGIN_SD)
    assert p_win + p_push + p_loss == pytest.approx(1.0, abs=1e-12)


def test_side_spread_away_side_is_mirror_of_home():
    """Bortalaget med +5.5 är exakt motsatsen till hemmalaget med -5.5 (halvpoäng, ingen push)."""
    margin = 3.0
    home_win, _ = nba.side_spread_probs(margin, -5.5)
    away_win, _ = nba.side_spread_probs(-margin, 5.5)
    assert home_win + away_win == pytest.approx(1.0, abs=1e-12)


def test_total_probs_half_and_integer_lines():
    over, push = nba.total_probs(220.0, 215.5, "over")
    under, _ = nba.total_probs(220.0, 215.5, "under")
    assert push == 0.0 and over + under == pytest.approx(1.0)
    assert over == pytest.approx(nba.over_probability(220.0, 215.5))
    o, p_push = nba.total_probs(220.0, 218.0, "over")
    u, p_push2 = nba.total_probs(220.0, 218.0, "under")
    assert p_push == p_push2 > 0
    assert o + u + p_push == pytest.approx(1.0, abs=1e-12)
    with pytest.raises(ValueError):
        nba.total_probs(220.0, 218.0, "sideways")


# ===================================================================== tennis
def _independent_set_distribution(pa: float, pb: float, a_first: bool) -> dict[tuple[int, int], float]:
    """OBEROENDE referens: bakåtrekursion som returnerar en fördelning per tillstånd (annan
    algoritm än modulens framåtpropagering)."""
    hold_a, hold_b = game_win_probability(pa), game_win_probability(pb)

    @lru_cache(maxsize=None)
    def rec(ga: int, gb: int) -> tuple[tuple[tuple[int, int], float], ...]:
        if (ga >= 6 and ga - gb >= 2) or (gb >= 6 and gb - ga >= 2):
            return (((ga, gb), 1.0),)
        if ga == 6 and gb == 6:
            p = tiebreak_win_probability(pa, pb, a_serves_first=a_first)
            return (((7, 6), p), ((6, 7), 1 - p))
        a_serving = ((ga + gb) % 2 == 0) == a_first
        pg = hold_a if a_serving else 1 - hold_b
        out: dict[tuple[int, int], float] = {}
        for k, v in rec(ga + 1, gb):
            out[k] = out.get(k, 0.0) + pg * v
        for k, v in rec(ga, gb + 1):
            out[k] = out.get(k, 0.0) + (1 - pg) * v
        return tuple(out.items())

    return dict(rec(0, 0))


@pytest.mark.parametrize("pa,pb", [(0.65, 0.60), (0.72, 0.55), (0.58, 0.63), (0.80, 0.78)])
@pytest.mark.parametrize("a_first", [True, False])
def test_set_distribution_matches_independent_backward_recursion(pa, pb, a_first):
    dp = {(a, b): p for a, b, p in set_score_distribution(pa, pb, a_first)}
    ref = _independent_set_distribution(pa, pb, a_first)
    assert set(dp) == set(ref)
    for k in ref:
        assert dp[k] == pytest.approx(ref[k], abs=1e-13)
    assert sum(dp.values()) == pytest.approx(1.0, abs=1e-12)


@pytest.mark.parametrize("pa,pb", [(0.65, 0.60), (0.58, 0.63)])
def test_set_win_probability_independent_of_first_server_newton_keller(pa, pb):
    for a_first in (True, False):
        swin = sum(p for a, b, p in set_score_distribution(pa, pb, a_first) if a > b)
        assert swin == pytest.approx(set_win_probability(pa, pb), abs=1e-14)


@pytest.mark.parametrize("best_of", [3, 5])
@pytest.mark.parametrize("pa,pb", [(0.65, 0.60), (0.72, 0.55), (0.80, 0.78)])
def test_match_distribution_win_prob_equals_existing_markov(pa, pb, best_of):
    dist = match_outcome_distribution(pa, pb, best_of)
    assert sum(dist.values()) == pytest.approx(1.0, abs=1e-12)
    p_a = sum(p for (_, _, won), p in dist.items() if won)
    assert p_a == pytest.approx(markov_match_win_probability(pa, pb, best_of), abs=1e-13)


def test_match_distribution_support_is_physically_valid():
    """Best-of-3: minst 12 games (6-0 6-0), högst 39 (7-6 6-7 7-6), vinnaren har alltid
    exakt 2 set och kan ha FÄRRE games än förloraren (t.ex. 7-6 0-6 7-6)."""
    dist = match_outcome_distribution(0.62, 0.62, 3)
    totals = [ga + gb for ga, gb, _ in dist]
    assert min(totals) == 12 and max(totals) == 39
    assert any(won and ga < gb for (ga, gb, won) in dist)


def _simulate_match(pa: float, pb: float, best_of: int, rng: random.Random) -> tuple[int, int, bool]:
    """Spelar en hel match poäng för poäng: lottad förste server, servebyte varje game även över
    setgränser, 1-2-2-2-tiebreak vid 6-6 som räknas som ett game."""
    def game(p: float) -> bool:
        a = b = 0
        while True:
            if rng.random() < p:
                a += 1
            else:
                b += 1
            if a >= 4 and a - b >= 2:
                return True
            if b >= 4 and b - a >= 2:
                return False

    need, sa, sb, ga, gb = (best_of + 1) // 2, 0, 0, 0, 0
    a_serves = rng.random() < 0.5
    while sa < need and sb < need:
        x = y = 0
        while True:
            if x == 6 and y == 6:
                first, ta, tb, n = a_serves, 0, 0, 0
                while True:
                    first_serves = ((n + 1) // 2) % 2 == 0
                    a_srv = first_serves if first else not first_serves
                    won = (rng.random() < pa) if a_srv else not (rng.random() < pb)
                    ta, tb, n = ta + won, tb + (not won), n + 1
                    if ta >= 7 and ta - tb >= 2:
                        x += 1
                        break
                    if tb >= 7 and tb - ta >= 2:
                        y += 1
                        break
                a_serves = not first
                break
            won = game(pa) if a_serves else not game(pb)
            x, y = x + won, y + (not won)
            a_serves = not a_serves
            if (x >= 6 and x - y >= 2) or (y >= 6 and y - x >= 2):
                break
        ga, gb = ga + x, gb + y
        sa, sb = sa + (x > y), sb + (y > x)
    return ga, gb, sa == need


def test_line_probabilities_agree_with_point_by_point_monte_carlo():
    pa, pb, best_of, n = 0.66, 0.61, 3, 30000
    model = build_tennis_line_model(pa, pb, best_of, markov_match_win_probability(pa, pb, best_of))
    rng = random.Random(20261130)
    sims = [_simulate_match(pa, pb, best_of, rng) for _ in range(n)]
    checks = {
        "over 20.5": (sum((a + b) > 20.5 for a, b, _ in sims) / n, model.total_probs("over", 20.5)[0]),
        "A -3.5": (sum((a - b) - 3.5 > 0 for a, b, _ in sims) / n, model.handicap_probs("a", -3.5)[0]),
        "B +3.5": (sum((b - a) + 3.5 > 0 for a, b, _ in sims) / n, model.handicap_probs("b", 3.5)[0]),
        "A vinner": (sum(w for *_, w in sims) / n, model.p_match_a),
    }
    for name, (mc, exact) in checks.items():
        se = (exact * (1 - exact) / n) ** 0.5
        assert abs(mc - exact) < 5 * se, f"{name}: MC {mc:.4f} vs exakt {exact:.4f} (5 SE = {5 * se:.4f})"


def test_handicap_and_total_probabilities_sum_with_push():
    model = build_tennis_line_model(0.64, 0.60, 3, 0.62)
    for line in (-4.0, 3.0, 21.0):   # heltalslinjer -> push möjlig
        if line > 10:
            o, push = model.total_probs("over", line)
            u, push2 = model.total_probs("under", line)
        else:
            o, push = model.handicap_probs("a", line)
            u, push2 = model.handicap_probs("b", -line)
        assert push == pytest.approx(push2) and push > 0
        assert o + u + push == pytest.approx(1.0, abs=1e-12)
    a, _ = model.handicap_probs("a", -2.5)
    b, _ = model.handicap_probs("b", 2.5)
    assert a + b == pytest.approx(1.0, abs=1e-12)   # halvlinje: exakt komplement


def test_calibration_hits_target_and_preserves_serve_sum():
    pa, pb = 0.64, 0.61
    for target in (0.30, 0.55, 0.80):
        ca, cb = calibrate_serve_probabilities(pa, pb, 3, target)
        assert markov_match_win_probability(ca, cb, 3) == pytest.approx(target, abs=1e-9)
        assert ca + cb == pytest.approx(pa + pb, abs=1e-12)   # bara relativ styrka ändras


def test_calibration_moves_handicap_in_the_direction_of_h2h():
    """Starkare h2h-mål => A täcker -2.5 oftare. Inget annat ändras än den relativa styrkan."""
    weak = build_tennis_line_model(0.64, 0.61, 3, 0.50).handicap_probs("a", -2.5)[0]
    strong = build_tennis_line_model(0.64, 0.61, 3, 0.75).handicap_probs("a", -2.5)[0]
    assert strong > weak


def test_calibration_unreachable_target_clamps_to_bounds_without_crashing():
    ca, cb = calibrate_serve_probabilities(0.90, 0.10, 3, 0.999999)
    assert 0.05 <= cb <= 0.95 and 0.05 <= ca <= 0.95


# ================================================================ dagsform (tennis)
def test_day_form_preserves_h2h_exactly_and_sums_to_one():
    from src.models.tennis_lines import TOUR_FORM_SD
    for best_of, target in ((3, 0.62), (5, 0.71), (3, 0.35)):
        m = build_tennis_line_model(0.66, 0.62, best_of, target, form_sd=TOUR_FORM_SD["atp"])
        assert m.p_match_a == pytest.approx(target, abs=1e-6)
        assert sum(m.distribution.values()) == pytest.approx(1.0, abs=1e-12)


def test_day_form_makes_matches_less_even_fewer_games_more_straight_sets():
    """Walk-forward-fyndet: i.i.d.-modellen ger för många tresetare och games. Mer dagsform ->
    monotont färre förväntade games (och lägre P(över)), vid oförändrad matchvinst."""
    games = [build_tennis_line_model(0.64, 0.61, 3, 0.58, form_sd=s).expected_total_games
             for s in (0.0, 0.02, 0.04, 0.06)]
    assert games == sorted(games, reverse=True) and games[0] - games[-1] > 1.0
    m0 = build_tennis_line_model(0.64, 0.61, 3, 0.58)
    m1 = build_tennis_line_model(0.64, 0.61, 3, 0.58, form_sd=0.05)
    assert m1.total_probs("over", 21.5)[0] < m0.total_probs("over", 21.5)[0]


def test_tour_form_sd_values_are_the_validated_ones():
    from src.models.tennis_lines import TOUR_FORM_SD
    assert TOUR_FORM_SD == {"atp": 0.0502, "wta": 0.0423}
