"""Tennismodell (FAS 3): exakt Markov-kedja poäng -> game -> tiebreak -> set -> match,
matchup-justerad serve-sannolikhet, underlags-Elo-viktning och trötthetsjustering.

Rena funktioner: inga nätverks- eller databasanrop. Indata är redan hämtad spelardata
(fältnamn matchar tennis_players i src/database/db_manager.py).

Principer (CLAUDE.md NOLL-HALLUCINATION):
  * Saknas en KÄRNfaktor (spw_pct/rpw_pct för någon spelare, eller underlagsspecifik Elo) returneras
    TennisModelResult(status="INSUFFICIENT_DATA", model_prob_a=None, ...) med exakt lista över
    saknade fält. Ingen fallback (t.ex. elo_overall) väljs tyst av modellen.
  * Modifierare (lefty/tall/short-termer, trötthetsfaktorer) bidrar med 0 / "ej utlöst" när deras data
    saknas - en dokumenterad säker default, inte ett gissat tal.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from functools import lru_cache
from math import comb, isnan
from typing import Literal, Optional

Tour = Literal["ATP", "WTA"]
Surface = Literal["hard", "clay", "grass"]

# Tour-snitt för andel vunna returpoäng (deklarerade modellkonstanter enligt master-specen).
TOUR_AVG_RPW: dict[str, float] = {"ATP": 0.38, "WTA": 0.43}

# Matchup-justering. Specen anger koefficienten 0.15 explicit endast för vänsterhänt-termen; samma
# vikt återanvänds för längd-termerna (tall/short) av konsekvens, eftersom specen skriver dem i samma
# uttryck utan egen koefficient. ANTAGANDE (uppdragsgivarens tolkning), inte härlett ur data.
# OBS: win_vs_*_pct och overall_win_pct är ANDELAR AV MATCHER vunna, inte poängsannolikheter.
# Termerna är avsiktligt heuristiska justeringar av poäng-sannolikheten, inte en härledd omräkning.
MATCHUP_COEF: float = 0.15
TALL_CM: int = 193   # samma gränser som Fas 2 (tennis_biometrics_loader.TALL_CM/SHORT_CM)
SHORT_CM: int = 180

P_SERVE_MIN: float = 0.05   # klippning av justerad serve-sannolikhet (skydd mot extrema summor)
P_SERVE_MAX: float = 0.95

MARKOV_WEIGHT: float = 0.65
ELO_WEIGHT: float = 0.35
ELO_SCALE: float = 400.0

# Trötthet
FATIGUE_PER_FACTOR: float = 0.015
FATIGUE_MINUTES_7D: float = 300.0          # faktor (a): minutes_played_7d > 300
FATIGUE_RECENT_WINDOW: timedelta = timedelta(days=2)   # faktor (b): senaste matchen inom 2 dagar
FATIGUE_LONG_MATCH_SETS: int = 5           # 5 set = otvetydigt full best-of-5
FATIGUE_LONG_MATCH_GAMES: int = 26         # deklarerad proxy-tröskel för utdragen match (ej datadriven)


# ------------------------------------------------------------------ kontrakt
@dataclass(frozen=True)
class TennisPlayerInputs:
    """Spelardata för en match. Fältnamn = kolumnnamn i tennis_players. None = saknas."""
    spw_pct: Optional[float]
    rpw_pct: Optional[float]
    overall_win_pct: Optional[float] = None
    win_vs_lefty_pct: Optional[float] = None
    win_vs_tall_pct: Optional[float] = None
    win_vs_short_pct: Optional[float] = None
    hand: str = "U"                            # 'R' / 'L' / 'U'
    height_cm: Optional[float] = None
    elo_hard: Optional[float] = None
    elo_clay: Optional[float] = None
    elo_grass: Optional[float] = None
    minutes_played_7d: Optional[float] = None
    last_match_date: Optional[datetime] = None   # måste vara tidszonsmedveten (UTC)
    last_match_sets_played: Optional[int] = None
    last_match_total_games: Optional[int] = None


@dataclass(frozen=True)
class TennisModelResult:
    status: Literal["OK", "INSUFFICIENT_DATA"]
    model_prob_a: Optional[float]
    markov_prob_a: Optional[float]
    elo_prob_a: Optional[float]
    missing_fields: list[str] = field(default_factory=list)
    # Diagnostik (tillägg utöver minimikontraktet, för spårbarhet i Fas 5):
    model_prob_b: Optional[float] = None
    p_serve_a: Optional[float] = None
    p_serve_b: Optional[float] = None
    fatigue_factors_a: int = 0
    fatigue_factors_b: int = 0


# ------------------------------------------------------------- Markov: game
def game_win_probability(p: float) -> float:
    """P(servern vinner gamet) givet p = P(servern vinner en poäng). Sluten formel (verifierad mot
    litteraturen, p=0.6 -> ~0.7357):  p^4 (1 + 4q + 10q^2) + 20 p^5 q^3 / (p^2 + q^2).
    Första termen = vinst 4-0/4-1/4-2; andra = nå 3-3 (20 p^3 q^3) * vinst från deuce p^2/(p^2+q^2).
    """
    if not (0.0 <= p <= 1.0):
        raise ValueError(f"p måste ligga i [0, 1], fick {p}.")
    q = 1.0 - p
    return p**4 * (1.0 + 4.0 * q + 10.0 * q**2) + (20.0 * p**5 * q**3) / (p**2 + q**2)


# --------------------------------------------------------- Markov: tiebreak
def _tiebreak_server_is_first(point_index: int) -> bool:
    """1-2-2-2-mönster: poäng 0 = förste servern, 1-2 = den andre, 3-4 = förste, ...
    (0-indexerat: förste servern serverar om ((n + 1) // 2) är jämnt)."""
    return ((point_index + 1) // 2) % 2 == 0


def tiebreak_win_probability(p_serve_a: float, p_serve_b: float, a_serves_first: bool) -> float:
    """P(A vinner tiebreaken), först till 7 med 2 poängs marginal.

    p_serve_a/p_serve_b = respektive spelares EGEN poäng-sannolikhet på serve. A vinner en poäng
    med p_serve_a när A serverar och med 1 - p_serve_b när B serverar.

    Oändligheten vid X-X (X >= 6) löses exakt, inte genom avkapad rekursion: från ett lika läge
    2X poäng in serverar A exakt en och B exakt en av de två följande poängen (1-2-2-2-mönstret har
    period 4 och varje par (2X, 2X+1) innehåller en serve var). Alltså är
      w = p_a * (1 - p_b)   (A vinner båda -> vinst),  l = (1 - p_a) * p_b   (B vinner båda),
    annars tillbaka till lika läge => P(lika) = w / (w + l) (geometrisk serie, härledd exakt).
    """
    _validate_open_prob(p_serve_a, "p_serve_a")
    _validate_open_prob(p_serve_b, "p_serve_b")
    w = p_serve_a * (1.0 - p_serve_b)
    l = (1.0 - p_serve_a) * p_serve_b
    p_from_tie = w / (w + l)   # w + l > 0 eftersom båda p ligger strikt i (0, 1)

    @lru_cache(maxsize=None)
    def rec(a: int, b: int) -> float:
        if a >= 7 and a - b >= 2:
            return 1.0
        if b >= 7 and b - a >= 2:
            return 0.0
        if a == b and a >= 6:
            return p_from_tie
        first_serves = _tiebreak_server_is_first(a + b)
        a_is_server = first_serves if a_serves_first else not first_serves
        p_point = p_serve_a if a_is_server else 1.0 - p_serve_b
        return p_point * rec(a + 1, b) + (1.0 - p_point) * rec(a, b + 1)

    return rec(0, 0)


# -------------------------------------------------------------- Markov: set
def set_win_probability(p_serve_a: float, p_serve_b: float) -> float:
    """P(A vinner setet): först till 6 games, 2 games marginal, tiebreak vid 6-6.

    MEDVETNA FÖRENKLINGAR (inte buggar):
      * A serverar första gamet i VARJE set. Verklig serveordning mellan set beror på föregående
        sets längd; effekten på setsannolikheten är marginell (i den i.i.d.-poängmodellen är
        resultatet dessutom teoretiskt oberoende av vem som börjar serva, jfr Newton & Keller 2005).
      * Vid 6-6 serverar den spelare som stått på tur att serva game 13 först i tiebreaken.
    Vem som serverar nästa game härleds ur games_a + games_b (A serverar jämna gamenummer).
    """
    _validate_open_prob(p_serve_a, "p_serve_a")
    _validate_open_prob(p_serve_b, "p_serve_b")
    g_a_hold = game_win_probability(p_serve_a)          # P(A vinner game där A serverar)
    g_a_break = 1.0 - game_win_probability(p_serve_b)   # P(A vinner game där B serverar)

    @lru_cache(maxsize=None)
    def rec(ga: int, gb: int) -> float:
        if ga >= 6 and ga - gb >= 2:
            return 1.0
        if gb >= 6 and gb - ga >= 2:
            return 0.0
        a_serves_next = (ga + gb) % 2 == 0
        if ga == 6 and gb == 6:
            return tiebreak_win_probability(p_serve_a, p_serve_b, a_serves_first=a_serves_next)
        p_game = g_a_hold if a_serves_next else g_a_break
        return p_game * rec(ga + 1, gb) + (1.0 - p_game) * rec(ga, gb + 1)

    return rec(0, 0)


# ------------------------------------------------------------ Markov: match
def markov_match_win_probability(p_serve_a: float, p_serve_b: float, best_of: int) -> float:
    """P(A vinner matchen) i best-of-3 eller best-of-5. Set behandlas som i.i.d. med
    s = set_win_probability (ingen set-till-set-trötthet inom matchen modelleras).
    P = sum_{k=0}^{n-1} C(n-1+k, k) * s^n * (1-s)^k, n = antal set som krävs (2 resp. 3)."""
    _validate_open_prob(p_serve_a, "p_serve_a")
    _validate_open_prob(p_serve_b, "p_serve_b")
    if best_of not in (3, 5):
        raise ValueError(f"best_of måste vara 3 eller 5, fick {best_of}.")
    n = (best_of + 1) // 2
    s = set_win_probability(p_serve_a, p_serve_b)
    return sum(comb(n - 1 + k, k) * s**n * (1.0 - s) ** k for k in range(n))


def _validate_open_prob(p: float, name: str) -> None:
    if not (0.0 < p < 1.0):
        raise ValueError(f"{name} måste ligga strikt i (0, 1), fick {p}.")


# ------------------------------------------------- serve-sannolikhetsjustering
def _matchup_term(own_pct: Optional[float], overall: Optional[float]) -> float:
    """0.15 * (win_vs_X - overall). Saknas någon av andelarna -> 0 (modifierare, ej kärnfaktor)."""
    if own_pct is None or overall is None:
        return 0.0
    return MATCHUP_COEF * (own_pct - overall)


def adjusted_serve_probability(server: TennisPlayerInputs, returner: TennisPlayerInputs, tour: Tour) -> float:
    """p_serve = SPW_server - (RPW_returner - TOUR_AVG_RPW[tour]) + matchup-termer, klippt till [0.05, 0.95].

    Matchup-termer (beroende på returnerarens biometri):
      + 0.15 * (win_vs_lefty_pct - overall_win_pct)  om returner.hand == 'L'
      + 0.15 * (win_vs_tall_pct  - overall_win_pct)  om returner.height_cm >= 193
      + 0.15 * (win_vs_short_pct - overall_win_pct)  om returner.height_cm <= 180
    Okänd längd (None) eller okänd hand ('U') utlöser ingen term.
    Kräver spw_pct (server) och rpw_pct (returner) - annars ValueError (anroparen ska ha kontrollerat
    kärndata; predict_tennis_match gör det och returnerar INSUFFICIENT_DATA istället).
    """
    if tour not in TOUR_AVG_RPW:
        raise ValueError(f"Okänd tour: {tour!r} (förväntade 'ATP' eller 'WTA').")
    if server.spw_pct is None or returner.rpw_pct is None:
        raise ValueError("spw_pct (server) och rpw_pct (returner) krävs för serve-justering.")
    p = server.spw_pct - (returner.rpw_pct - TOUR_AVG_RPW[tour])
    if returner.hand == "L":
        p += _matchup_term(server.win_vs_lefty_pct, server.overall_win_pct)
    if returner.height_cm is not None:
        if returner.height_cm >= TALL_CM:
            p += _matchup_term(server.win_vs_tall_pct, server.overall_win_pct)
        if returner.height_cm <= SHORT_CM:
            p += _matchup_term(server.win_vs_short_pct, server.overall_win_pct)
    return min(P_SERVE_MAX, max(P_SERVE_MIN, p))


# ------------------------------------------------------------------ Elo
def elo_win_probability(elo_a: float, elo_b: float) -> float:
    """Standard-Elo: P(A) = 1 / (1 + 10^((elo_b - elo_a) / 400))."""
    return 1.0 / (1.0 + 10.0 ** ((elo_b - elo_a) / ELO_SCALE))


# ---------------------------------------------------------------- trötthet
def count_fatigue_factors(player: TennisPlayerInputs, match_time: datetime) -> int:
    """Antal utlösta trötthetsfaktorer (0-2).
      (a) minutes_played_7d > 300 (None -> ej utlöst).
      (b) senaste matchen inom 2 dagar före match_time OCH (5 set ELLER >= 26 games).
          last_match_date None -> ej utlöst. sets/games None -> respektive villkor ej uppfyllt.
          En senaste match daterad EFTER match_time (inkonsistent data) räknas ej som utlöst.
    "Gick till avgörande set" avgörs här via 5-set-villkoret: 5 set förekommer endast i en
    fullt spelad best-of-5 (otvetydigt); >= 26 games är en deklarerad proxy-tröskel.
    """
    _require_aware(match_time, "match_time")
    factors = 0
    if not _is_missing(player.minutes_played_7d) and player.minutes_played_7d > FATIGUE_MINUTES_7D:
        factors += 1
    if player.last_match_date is not None:
        _require_aware(player.last_match_date, "last_match_date")
        delta = match_time - player.last_match_date
        recent = timedelta(0) <= delta <= FATIGUE_RECENT_WINDOW
        long_match = (
            player.last_match_sets_played == FATIGUE_LONG_MATCH_SETS
            or (player.last_match_total_games is not None
                and player.last_match_total_games >= FATIGUE_LONG_MATCH_GAMES)
        )
        if recent and long_match:
            factors += 1
    return factors


def _is_missing(value: Optional[float]) -> bool:
    """None ELLER NaN räknas som saknad kärndata - skydd mot att en tyst NaN (t.ex. läckt in via en
    pandas-beräkning innan den nådde databasen) passerar `is None`-kontrollen och sedan tyst
    korrumperar all nedströms matematik istället för att ge INSUFFICIENT_DATA."""
    return value is None or (isinstance(value, float) and isnan(value))


def _require_aware(dt: datetime, name: str) -> None:
    if dt.tzinfo is None or dt.utcoffset() is None:
        raise ValueError(f"{name} måste vara tidszonsmedveten (UTC enligt CLAUDE.md), fick naiv datetime.")


# ------------------------------------------------------------ huvudfunktion
def predict_tennis_match(
    player_a: TennisPlayerInputs,
    player_b: TennisPlayerInputs,
    tour: Tour,
    surface: Surface,
    best_of: int,
    match_time: datetime,
) -> TennisModelResult:
    """P(A vinner) = clip(0.65 * P_markov + 0.35 * P_elo(underlag) + 0.015 * (trött_B - trött_A), 0, 1).

    Trötthet som NETTO-justering: specen säger bara "dra av 0.015 per trötthetsfaktor" utan att ange
    från vad. Uppdragsgivarens tolkning: justeringen appliceras på skillnaden i antal faktorer så att
    P_A + P_B = 1 bevaras (oavgjort finns inte i tennis). En oberoende subtraktion från båda
    spelarnas sannolikheter skulle bryta normaliseringen.
    """
    if tour not in TOUR_AVG_RPW:
        raise ValueError(f"Okänd tour: {tour!r} (förväntade 'ATP' eller 'WTA').")
    if surface not in ("hard", "clay", "grass"):
        raise ValueError(f"Okänt underlag: {surface!r} (förväntade 'hard', 'clay' eller 'grass').")
    if best_of not in (3, 5):
        raise ValueError(f"best_of måste vara 3 eller 5, fick {best_of}.")
    _require_aware(match_time, "match_time")

    elo_field = f"elo_{surface}"
    missing: list[str] = []
    for label, player in (("player_a", player_a), ("player_b", player_b)):
        for name in ("spw_pct", "rpw_pct", elo_field):
            if _is_missing(getattr(player, name)):
                missing.append(f"{label}.{name}")
    if missing:
        return TennisModelResult(status="INSUFFICIENT_DATA", model_prob_a=None, markov_prob_a=None,
                                 elo_prob_a=None, missing_fields=missing)

    p_serve_a = adjusted_serve_probability(player_a, player_b, tour)
    p_serve_b = adjusted_serve_probability(player_b, player_a, tour)
    markov_a = markov_match_win_probability(p_serve_a, p_serve_b, best_of)
    elo_a = elo_win_probability(getattr(player_a, elo_field), getattr(player_b, elo_field))
    blended_a = MARKOV_WEIGHT * markov_a + ELO_WEIGHT * elo_a

    fat_a = count_fatigue_factors(player_a, match_time)
    fat_b = count_fatigue_factors(player_b, match_time)
    final_a = min(1.0, max(0.0, blended_a + FATIGUE_PER_FACTOR * (fat_b - fat_a)))

    return TennisModelResult(
        status="OK", model_prob_a=final_a, markov_prob_a=markov_a, elo_prob_a=elo_a,
        missing_fields=[], model_prob_b=1.0 - final_a, p_serve_a=p_serve_a, p_serve_b=p_serve_b,
        fatigue_factors_a=fat_a, fatigue_factors_b=fat_b,
    )
