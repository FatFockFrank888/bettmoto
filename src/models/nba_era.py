"""Ligans nivå över tid ("era-justering") för NBA-modellen (2026-11-30).

PROBLEMET (uppmätt på säsongens riktiga matcher, inte antaget): hela ligan har ändrat nivå under
säsongen - pace 103.7 (okt, första halvan) -> 97.5 (nov, andra halvan), ORtg 109.8 -> 113.5,
snittotal 228 -> 220. Modellen snittar lagens senaste 30 matcher, så gamla snabba matcher drog upp
den förväntade totalen ~5-10 poäng över dagens nivå (där marknadens linjer ligger). I live
förvärrades det av att lagens 30-matchers-pace delades med ett NUVARANDE (lägre) ligasnitt.

METOD: varje match i ett lags urval räknas RELATIVT ligans nivå just då och skalas om till dagens:
    pace_justerad = pace * liga_pace_nu / liga_pace_då
    ORtg/DRtg_justerad = ORtg/DRtg + (liga_ORtg_nu - liga_ORtg_då)
Lagets egen relativa styrka och tempo behålls, den ligagemensamma trenden tas bort. "Nivå då" =
snittet av ALLA lags matcher de senaste WINDOW_DAYS dagarna fram till och med den dagen; "nu" =
samma fönster före den match som ska förutsägas (aldrig matchen själv - ingen framtidsläcka).
Liga-ORtg = liga-DRtg (varje poäng är någons insläppta), så samma förskjutning gäller båda.
"""
from __future__ import annotations

import bisect
from dataclasses import dataclass
from datetime import date

WINDOW_DAYS: int = 14
MIN_ROWS: int = 40          # minst ~20 matcher i fönstret, annars utökas det bakåt


def _ordinal(day: int) -> int:
    s = str(day)
    return date(int(s[:4]), int(s[4:6]), int(s[6:8])).toordinal()


@dataclass(frozen=True)
class LeagueLevel:
    pace: float
    ortg: float


class LeagueTimeline:
    """Ligans nivå per dag ur alla lags matchrader (day, pace, ortg)."""

    def __init__(self, rows: list[tuple[int, float, float]]) -> None:
        clean = sorted((_ordinal(d), p, o) for d, p, o in rows if p is not None and o is not None)
        self._days = [r[0] for r in clean]
        self._cum_p, self._cum_o = [0.0], [0.0]
        for _, p, o in clean:
            self._cum_p.append(self._cum_p[-1] + p)
            self._cum_o.append(self._cum_o[-1] + o)

    def _level(self, end_ord_inclusive: int) -> LeagueLevel | None:
        hi = bisect.bisect_right(self._days, end_ord_inclusive)
        lo = bisect.bisect_left(self._days, end_ord_inclusive - WINDOW_DAYS + 1)
        lo = min(lo, max(0, hi - MIN_ROWS))     # för få rader i fönstret -> utöka bakåt
        if hi - lo <= 0:
            return None
        n = hi - lo
        return LeagueLevel(pace=(self._cum_p[hi] - self._cum_p[lo]) / n, ortg=(self._cum_o[hi] - self._cum_o[lo]) / n)

    def level_at(self, day: int) -> LeagueLevel | None:
        """Nivån runt en spelad match: fönstret som SLUTAR den dagen (inklusive)."""
        return self._level(_ordinal(day))

    def level_before(self, day: int) -> LeagueLevel | None:
        """Nivån inför en match som ska förutsägas: fönstret som slutar dagen FÖRE."""
        return self._level(_ordinal(day) - 1)


def adjust_game(pace: float, ortg: float, drtg: float, then: LeagueLevel, now: LeagueLevel) -> tuple[float, float, float]:
    """En historisk matchrad omräknad till dagens ligamiljö."""
    shift = now.ortg - then.ortg
    return pace * now.pace / then.pace, ortg + shift, drtg + shift
