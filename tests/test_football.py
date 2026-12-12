"""Fotbollsstudien: CSV-tolkning, resultatfördelning (Dixon-Coles), asiatiskt handikapp, devig."""
from __future__ import annotations

import numpy as np
import pytest

from src.backtest.football_walkforward import devig
from src.data_fetchers.football_data import parse_csv
from src.models.football_model import ScoreDist, ah_settle, score_matrix

CSV = ("Div,Date,HomeTeam,AwayTeam,FTHG,FTAG,HST,AST,PSCH,PSCD,PSCA,AvgCH,AvgCD,AvgCA,PC>2.5,PC<2.5,"
       "AvgC>2.5,AvgC<2.5,AHCh,PCAHH,PCAHA,AvgCAHH,AvgCAHA\n"
       "E0,16/08/2024,Man United,Fulham,1,0,5,2,1.60,4.20,5.50,1.58,4.10,5.30,1.80,2.10,1.75,2.05,-0.75,1.95,1.95,1.90,1.92\n"
       "E0,17/08/24,Ipswich,Liverpool,0,2,2,6,,,,7.00,4.50,1.45,,,1.70,2.10,1.25,1.90,2.00,1.88,1.98\n"
       "E0,18/08/2024,Arsenal,Wolves,,,,,,,,,,,,,,,,,,,\n")


def test_parse_csv_reads_results_closing_odds_and_two_date_formats():
    rows = parse_csv(CSV, "E0", "2425")
    assert len(rows) == 2                                            # rad utan resultat hoppas över
    a, b = rows
    assert (a["date"], a["hg"], a["ag"], a["hst"], a["ast"]) == ("2024-08-16", 1, 0, 5, 2)
    assert a["x_pin"] == (1.6, 4.2, 5.5) and a["ah_line"] == -0.75 and a["ou_avg"] == (1.75, 2.05)
    assert b["date"] == "2024-08-17" and b["x_pin"] is None and b["x_avg"] == (7.0, 4.5, 1.45)
    assert a["country"] == "ENG" and a["season"] == "2425"


def test_devig_follows_live_rule():
    from src.data_fetchers.references import devig_power
    p = devig((2.0, 3.5, 4.0))                      # three-way: power, like live 1X2
    assert abs(sum(p) - 1) < 1e-9 and p[0] > p[1] > p[2]
    assert all(abs(a - b) < 1e-12 for a, b in zip(p, devig_power([2.0, 3.5, 4.0])))
    q = devig((1.9, 2.0))                           # two-way: multiplicative
    assert abs(q[0] - (1 / 1.9) / (1 / 1.9 + 1 / 2.0)) < 1e-12


def test_score_matrix_and_markets_are_consistent():
    d = ScoreDist(score_matrix(1.6, 1.1, rho=-0.08), 1.6, 1.1)
    h, x, a = d.x12()
    assert abs(h + x + a - 1) < 1e-12 and h > a
    plain = ScoreDist(score_matrix(1.6, 1.1, rho=0.0), 1.6, 1.1)
    assert d.x12()[1] > plain.x12()[1]                               # negativt rho = fler oavgjorda
    assert abs(d.over(2.5) + (1 - d.over(2.5)) - 1) < 1e-12 and 0.3 < d.over(2.5) < 0.7
    w, p, l = d.ah_home(-0.5)                                        # halvlinje: inget push, = hemmavinst
    assert p == 0 and abs(w - h) < 1e-12
    w0, p0, l0 = d.ah_home(0.0)                                      # draw no bet
    assert abs(p0 - x) < 1e-12 and abs(w0 - h) < 1e-12


def test_quarter_line_splits_stake_in_two_halves():
    d = ScoreDist(score_matrix(1.5, 1.2), 1.5, 1.2)
    w, p, l = d.ah_home(-0.25)                                       # halva på 0, halva på -0.5
    w0, p0, _ = d.ah_home(0.0)
    w5, _, _ = d.ah_home(-0.5)
    assert abs(w - (w0 + w5) / 2) < 1e-12 and abs(p - p0 / 2) < 1e-12
    assert abs(w + p + l - 1) < 1e-12


@pytest.mark.parametrize("hg,ag,line,want", [
    (1, 0, -0.75, 0.5),     # vinner med ett: halva vinner (-0.5), halva push (-1)
    (2, 0, -0.75, 1.0),
    (1, 1, -0.25, -0.5),    # oavgjort: halva push (0), halva förlorar (-0.5)
    (0, 1, 0.25, -1.0),     # förlorar med ett på +0.25: båda halvorna (0 och +0.5) förlorar
    (0, 1, 0.75, -0.5),     # förlorar med ett på +0.75: halva förlorar (+0.5), halva push (+1)
    (1, 1, 0.0, 0.0),       # draw no bet
    (0, 1, 1.5, 1.0),
])
def test_ah_settle(hg, ag, line, want):
    assert ah_settle(hg, ag, line) == pytest.approx(want)
