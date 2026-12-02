"""Fotbollshistorik ur football-data.co.uk (gratis CSV, ingen nyckel) - FOTBOLLSSTUDIEN (2026-12-01).

VERIFIERAT LIVE 2026-12-01 (E0/E2/SP2/N1, säsong 2019/20 - 2026/27):
  * `mmz4281/{SSSS}/{KOD}.csv`, en rad per match: Date (dd/mm/yyyy, äldre dd/mm/yy), HomeTeam, AwayTeam,
    FTHG, FTAG (slutresultat 90 min), HST/AST (skott på mål) - alla säsonger;
  * STÄNGNINGSODDS: AvgCH/AvgCD/AvgCA (snitt över många bolag) alla säsonger; PSCH/PSCD/PSCA (Pinnacle,
    skarpast) t.o.m. hösten 2025; Över/Under 2.5: AvgC>2.5/AvgC<2.5, PC>2.5/PC<2.5; asiatiskt handikapp:
    AHCh (hemmalagets linje) + AvgCAHH/AvgCAHA resp. PCAHH/PCAHA;
  * xG (HxG/AxG) bara innevarande säsong - används inte i backtestet.
CSV:erna cachas i data/raw/football/ (gitignored). Rader utan resultat eller med trasiga tal hoppas över.
"""
from __future__ import annotations

import csv
import io
import logging
from datetime import datetime
from pathlib import Path
from typing import Optional

import requests

log = logging.getLogger(__name__)

URL = "https://www.football-data.co.uk/mmz4281/{season}/{code}.csv"
CACHE = Path(__file__).resolve().parents[2] / "data" / "raw" / "football"
SEASONS: tuple[str, ...] = ("1920", "2021", "2122", "2223", "2324", "2425", "2526", "2627")
# kod -> (land, namn). Land används för att känna igen uppflyttade lag (fanns inte i ligan förra säsongen).
LEAGUES: dict[str, tuple[str, str]] = {
    "E0": ("ENG", "Premier League"), "E1": ("ENG", "Championship"), "E2": ("ENG", "League One"),
    "E3": ("ENG", "League Two"), "SC0": ("SCO", "Premiership"), "D1": ("GER", "Bundesliga"),
    "D2": ("GER", "2. Bundesliga"), "I1": ("ITA", "Serie A"), "I2": ("ITA", "Serie B"),
    "SP1": ("ESP", "La Liga"), "SP2": ("ESP", "Segunda"), "F1": ("FRA", "Ligue 1"), "F2": ("FRA", "Ligue 2"),
    "N1": ("NED", "Eredivisie"), "B1": ("BEL", "Pro League"), "P1": ("POR", "Primeira Liga"),
}


def _f(row: dict, key: str) -> Optional[float]:
    try:
        v = float((row.get(key) or "").strip())
        return v if v > 0 else None
    except ValueError:
        return None


def _date(raw: str) -> Optional[str]:
    for fmt in ("%d/%m/%Y", "%d/%m/%y"):
        try:
            return datetime.strptime(raw.strip(), fmt).date().isoformat()
        except ValueError:
            continue
    return None


def _triple(row: dict, a: str, b: str, c: str) -> Optional[tuple[float, float, float]]:
    vals = (_f(row, a), _f(row, b), _f(row, c))
    return vals if all(v is not None and v > 1.0 for v in vals) else None    # type: ignore[return-value]


def _pair(row: dict, a: str, b: str) -> Optional[tuple[float, float]]:
    vals = (_f(row, a), _f(row, b))
    return vals if all(v is not None and v > 1.0 for v in vals) else None    # type: ignore[return-value]


def parse_csv(text: str, code: str, season: str) -> list[dict]:
    out = []
    for row in csv.DictReader(io.StringIO(text)):
        date = _date(row.get("Date") or "")
        home, away = (row.get("HomeTeam") or "").strip(), (row.get("AwayTeam") or "").strip()
        try:
            hg, ag = int(row["FTHG"]), int(row["FTAG"])
        except (KeyError, TypeError, ValueError):
            continue
        if not date or not home or not away:
            continue
        try:
            hst, ast = int(row["HST"]), int(row["AST"])
        except (KeyError, TypeError, ValueError):
            hst = ast = None
        ah_line = None
        try:
            ah_line = float((row.get("AHCh") or "").strip())
        except ValueError:
            pass
        out.append({
            "league": code, "country": LEAGUES[code][0], "season": season, "date": date, "home": home, "away": away,
            "hg": hg, "ag": ag, "hst": hst, "ast": ast,
            "x_pin": _triple(row, "PSCH", "PSCD", "PSCA"), "x_avg": _triple(row, "AvgCH", "AvgCD", "AvgCA"),
            "ou_pin": _pair(row, "PC>2.5", "PC<2.5"), "ou_avg": _pair(row, "AvgC>2.5", "AvgC<2.5"),
            "ah_line": ah_line, "ah_pin": _pair(row, "PCAHH", "PCAHA"), "ah_avg": _pair(row, "AvgCAHH", "AvgCAHA"),
            # TIDIGA priser (insamlingstidpunkt före match, oftast 1-3 dygn): Pinnacle, bästa pris och snittpris
            # över många bolag - underlag för öppning->stängning-studien (scripts/football_open_close.py).
            "x_pin_open": _triple(row, "PSH", "PSD", "PSA"), "x_max_open": _triple(row, "MaxH", "MaxD", "MaxA"),
            "x_avg_open": _triple(row, "AvgH", "AvgD", "AvgA"),
            "ou_pin_open": _pair(row, "P>2.5", "P<2.5"), "ou_max_open": _pair(row, "Max>2.5", "Max<2.5"),
            "ou_avg_open": _pair(row, "Avg>2.5", "Avg<2.5"),
        })
    return out


def load(codes: Optional[list[str]] = None, seasons: tuple[str, ...] = SEASONS, refresh_current: bool = False) -> list[dict]:
    """Alla matcher för ligorna/säsongerna (cachat på disk; innevarande säsong hämtas om med refresh_current)."""
    CACHE.mkdir(parents=True, exist_ok=True)
    out: list[dict] = []
    for code in codes or list(LEAGUES):
        for season in seasons:
            path = CACHE / f"{season}_{code}.csv"
            if not path.exists() or (refresh_current and season == seasons[-1]):
                try:
                    resp = requests.get(URL.format(season=season, code=code), timeout=30,
                                        headers={"User-Agent": "Mozilla/5.0"})
                    resp.raise_for_status()
                    path.write_bytes(resp.content)
                except requests.RequestException as ex:
                    log.warning("football-data %s %s: %s", code, season, ex)
                    continue
            out.extend(parse_csv(path.read_bytes().decode("utf-8-sig", errors="replace"), code, season))
    out.sort(key=lambda r: (r["date"], r["league"], r["home"]))
    return out
