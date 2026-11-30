"""NBA-modell (FAS 3): pace/ORtg-baserad förväntad poäng, spelartillgänglighet (on/off),
schemajustering, blowout-flagga och normalfördelad sannolikhetskonvertering.

Rena funktioner: inga nätverks- eller databasanrop. Ligakonstanter (league_avg_pace,
league_avg_ortg) tas emot som argument från anroparen - de är säsongsberoende och hårdkodas
INTE här (ett påhittat standardvärde vore en gissning, CLAUDE.md NOLL-HALLUCINATION).

Teckenkonvention: margin = hemmalagets poäng - bortalagets poäng.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field, fields
from typing import Literal

from scipy.stats import norm

PlayerStatus = Literal["CONFIRMED_OUT", "DOUBTFUL", "QUESTIONABLE", "PROBABLE", "HEALTHY"]

# Deklarerade modellkonstanter (master-specen)
PACE_WEIGHT_LAST10: float = 0.6
PACE_WEIGHT_SEASON: float = 0.4
MINUTES_PER_GAME: float = 48.0
VALID_STATUSES: frozenset[str] = frozenset(
    {"CONFIRMED_OUT", "DOUBTFUL", "QUESTIONABLE", "PROBABLE", "HEALTHY"}
)
ABSENT_STATUSES: frozenset[str] = frozenset({"CONFIRMED_OUT", "DOUBTFUL"})

HOME_COURT_ADV: float = 2.3
AWAY_B2B_PENALTY: float = 2.2
HOME_B2B_PENALTY: float = 1.4
DENVER_ALTITUDE_PENALTY: float = 1.5   # höjdstraff för bortalaget i Denver
DENVER_CITY: str = "denver"

BLOWOUT_MARGIN: float = 11.5           # abs(margin) > 11.5 -> blowout_risk
BLOWOUT_TOTAL_REDUCTION: float = 2.5

MARGIN_SD: float = 11.5                # standardavvikelse för marginal (h2h/spread)
TOTAL_SD: float = 13.5                 # standardavvikelse för totalpoäng


# ------------------------------------------------------------------ kontrakt
@dataclass(frozen=True)
class NbaTeamInputs:
    pace_last10: float
    pace_season: float
    ortg: float              # säsongssnitt, poäng per 100 possessions
    drtg: float              # säsongssnitt, insläppta poäng per 100 possessions
    is_back_to_back: bool


@dataclass(frozen=True)
class NbaPlayerAvailability:
    usage_rate_pct: float
    on_off_net_rating_diff: float
    avg_minutes: float
    status: PlayerStatus
    name: str = ""           # tillägg: identifierar spelaren i redistributed_usage_notes


@dataclass(frozen=True)
class NbaModelResult:
    margin: float                       # hemmalag - bortalag, efter alla justeringar
    exp_total_points: float
    blowout_risk: bool
    h2h_win_prob_home: float
    redistributed_usage_notes: list[str] = field(default_factory=list)
    # Standardavvikelser för just den här matchen: bas (11.5 / 13.5) plus osäkerheten i en
    # skattad skadejustering (nba_injuries.py) - en osäker justering ger en bredare fördelning.
    margin_sd: float = MARGIN_SD
    total_sd: float = TOTAL_SD


# --------------------------------------------------------------- hjälp
def _require_finite(obj: object, label: str) -> None:
    """Kärnindata får inte saknas (None) eller vara NaN - ValueError istället för gissning."""
    bad = []
    for f in fields(obj):  # type: ignore[arg-type]
        v = getattr(obj, f.name)
        if f.name in ("status", "name", "is_back_to_back"):
            continue
        if v is None or not isinstance(v, (int, float)) or isinstance(v, bool) or math.isnan(v):
            bad.append(f"{label}.{f.name}")
    if bad:
        raise ValueError(f"Kärndata saknas/ogiltig: {', '.join(bad)}")


def team_pace(team: NbaTeamInputs) -> float:
    """pace_team = 0.6 * pace_last10 + 0.4 * pace_season."""
    return PACE_WEIGHT_LAST10 * team.pace_last10 + PACE_WEIGHT_SEASON * team.pace_season


def availability_adjustment(players: list[NbaPlayerAvailability], team_label: str) -> tuple[float, list[str]]:
    """Summerar -on_off_net_rating_diff * (avg_minutes / 48) över CONFIRMED_OUT/DOUBTFUL-spelare.

    Returnerar (justering av lagets EGEN marginal, noteringar om frånvarande spelares usage rate).
    Ingen numerisk usage-omfördelning görs (specen ger ingen formel; det vore en gissning) -
    noteringarna överlämnas till Fas 5:s kvalitativa analys.
    """
    adj = 0.0
    notes: list[str] = []
    for i, p in enumerate(players):
        if p.status not in VALID_STATUSES:
            raise ValueError(
                f"{team_label}: okänd spelarstatus {p.status!r} (förväntade en av {sorted(VALID_STATUSES)})."
            )
        if p.status not in ABSENT_STATUSES:
            continue
        who = p.name or f"spelare #{i + 1}"
        _require_finite(p, f"{team_label}.{who}")
        adj += -p.on_off_net_rating_diff * (p.avg_minutes / MINUTES_PER_GAME)
        notes.append(
            f"{team_label}: {who} ({p.status}) borta - usage_rate_pct={p.usage_rate_pct:.1f}, "
            f"avg_minutes={p.avg_minutes:.1f}, on_off_net_rating_diff={p.on_off_net_rating_diff:+.1f}"
        )
    return adj, notes


# ------------------------------------------------------- sannolikheter
def spread_cover_probability(margin: float, line: float, sd: float = MARGIN_SD) -> float:
    """P(hemmalaget täcker spreaden). line i bookmaker-konvention (som The Odds API):
    line = -5.5 betyder hemmalaget favorit med 5.5 och täcker om faktisk marginal > 5.5.
    Täckning <=> margin_faktisk + line > 0  =>  P = Phi((margin + line) / 11.5).
    (Avvikelse från specens skrivning "(margin - line)", som motsäger dess egen konvention.)
    """
    return float(norm.cdf((margin + line) / sd))


def over_probability(exp_total_points: float, total_line: float, sd: float = TOTAL_SD) -> float:
    """P(över totalslinjen) = Phi((exp_total_points - total_line) / 13.5)."""
    return float(norm.cdf((exp_total_points - total_line) / sd))


def _is_integer_line(line: float) -> bool:
    return abs(line - round(line)) < 1e-9


def side_spread_probs(side_margin: float, line: float, sd: float = MARGIN_SD) -> tuple[float, float]:
    """(P(vinst), P(push)) för ETT LAG med handikapp `line` (bookmaker-konvention: laget täcker om
    sin egen faktiska marginal + line > 0). `side_margin` = förväntad marginal SETT FRÅN DET LAGET
    (hemmalag: margin; bortalag: -margin - normalfördelningen är symmetrisk, så samma formel gäller).

    Faktiska NBA-marginaler är heltal, och modellen är kontinuerlig (N(side_margin, 11.5)):
      * halvpoängslinje (t.ex. -5.5): push omöjlig; P(vinst) är EXAKT spread_cover_probability,
        som redan motsvarar kontinuitetskorrigeringen P(marginal >= 6) = P(X > 5.5).
      * heltalslinje (alt-linjer som -5): push när faktisk marginal == 5 - kontinuitetskorrigerat
        P(4.5 < X < 5.5), P(vinst) = P(X > 5.5). Annars hade halva push-massan tyst räknats som
        vinst och edgen blivit för hög på just heltalslinjer."""
    if _is_integer_line(line):
        k = -line
        upper = float(norm.cdf((k + 0.5 - side_margin) / sd))
        lower = float(norm.cdf((k - 0.5 - side_margin) / sd))
        return 1.0 - upper, upper - lower
    return spread_cover_probability(side_margin, line, sd), 0.0


def total_probs(exp_total_points: float, line: float, side: Literal["over", "under"],
                sd: float = TOTAL_SD) -> tuple[float, float]:
    """(P(vinst), P(push)) för över/under på totalpoäng. Halvpoängslinje -> exakt
    over_probability / 1 - over_probability; heltalslinje -> kontinuitetskorrigerad push
    P(line - 0.5 < X < line + 0.5) (samma resonemang som side_spread_probs)."""
    if side not in ("over", "under"):
        raise ValueError(f"side måste vara 'over' eller 'under', fick {side!r}.")
    if _is_integer_line(line):
        upper = float(norm.cdf((line + 0.5 - exp_total_points) / sd))
        lower = float(norm.cdf((line - 0.5 - exp_total_points) / sd))
        return (1.0 - upper, upper - lower) if side == "over" else (lower, upper - lower)
    p_over = over_probability(exp_total_points, line, sd)
    return (p_over, 0.0) if side == "over" else (1.0 - p_over, 0.0)


# ------------------------------------------------------------ huvudfunktion
def predict_nba_game(
    home: NbaTeamInputs,
    away: NbaTeamInputs,
    home_players: list[NbaPlayerAvailability],
    away_players: list[NbaPlayerAvailability],
    venue_city: str,
    league_avg_pace: float,
    league_avg_ortg: float,
    extra_margin_var: float = 0.0,
    extra_total_var: float = 0.0,
    base_margin_sd: float = MARGIN_SD,
    base_total_sd: float = TOTAL_SD,
) -> NbaModelResult:
    """exp_pace = pace_h * pace_a / league_avg_pace; exp_ortg_h = ortg_h + (drtg_a - league_avg_ortg);
    exp_points = exp_ortg * exp_pace / 100. Marginal justeras för frånvaro, hemmaplan, B2B och
    Denver-höjd; blowout-flagga vid |margin| > 11.5 sänker totalen med 2.5.

    Tillgänglighetsjusteringen ändrar endast marginalen, inte exp_total_points (specen anger
    justeringen enbart som marginal-justering).
    """
    _require_finite(home, "home")
    _require_finite(away, "away")
    if not (league_avg_pace > 0 and league_avg_ortg > 0):
        raise ValueError("league_avg_pace och league_avg_ortg måste vara > 0.")

    exp_pace = (team_pace(home) * team_pace(away)) / league_avg_pace
    exp_ortg_home = home.ortg + (away.drtg - league_avg_ortg)
    exp_ortg_away = away.ortg + (home.drtg - league_avg_ortg)
    exp_points_home = exp_ortg_home * exp_pace / 100.0
    exp_points_away = exp_ortg_away * exp_pace / 100.0

    margin = exp_points_home - exp_points_away
    exp_total = exp_points_home + exp_points_away

    home_adj, home_notes = availability_adjustment(home_players, "HOME")
    away_adj, away_notes = availability_adjustment(away_players, "AWAY")
    margin += home_adj - away_adj   # bortalagets egen marginal-justering speglas i hemmamarginalen

    margin += HOME_COURT_ADV
    if away.is_back_to_back:
        margin -= AWAY_B2B_PENALTY
    if home.is_back_to_back:
        margin -= HOME_B2B_PENALTY
    if DENVER_CITY in venue_city.strip().casefold():
        # Höjdstraff för BORTAlaget (hemmalaget i Denver är Nuggets per definition). Ett straff för
        # bortalaget ÖKAR marginalen hemma - bortalag. Specens skrivning "margin -= 1.5" motsäger dess
        # egen kommentar (den skulle straffa Nuggets); avsikten implementeras. Flaggat i Fas 3-rapporten.
        margin += DENVER_ALTITUDE_PENALTY

    blowout = abs(margin) > BLOWOUT_MARGIN
    if blowout:
        exp_total -= BLOWOUT_TOTAL_REDUCTION

    if extra_margin_var < 0 or extra_total_var < 0:
        raise ValueError("extra_margin_var/extra_total_var får inte vara negativa.")
    # base_*_sd: modellens UPPMÄTTA felspridning (src/backtest/nba_walkforward.py) när den finns -
    # de hårdkodade 11.5/13.5 visade sig för små (för säker modell) i backtest 2026-11-30.
    margin_sd = math.sqrt(base_margin_sd ** 2 + extra_margin_var)
    total_sd = math.sqrt(base_total_sd ** 2 + extra_total_var)
    return NbaModelResult(
        margin=margin,
        exp_total_points=exp_total,
        blowout_risk=blowout,
        h2h_win_prob_home=float(norm.cdf(margin / margin_sd)),
        redistributed_usage_notes=home_notes + away_notes,
        margin_sd=margin_sd,
        total_sd=total_sd,
    )
