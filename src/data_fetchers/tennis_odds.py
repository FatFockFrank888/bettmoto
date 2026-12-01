"""Historiska tennisodds ur tennis-data.co.uk (gratis Excel, ingen nyckel) - TENNISSTEG 1 (2026-12-01).

VERIFIERAT LIVE 2026-12-01: filerna ligger under `hrjk-85HytOjkhth76j_ygh4jf7/{år}/{år}.xlsx` (ATP) och
`.../{år}w/{år}.xlsx` (WTA), länkade från alldata.php. En rad per huvudtävlingsmatch: Date, Tournament,
Series (ATP) / Tier (WTA), Court, Surface, Round, Best of, Winner, Loser ("Djokovic N."), WRank/LRank,
W1..W5/L1..L5 (games per set), Wsets/Lsets, Comment (Completed/Retired/Walkover), odds: PSW/PSL (Pinnacle
- skarpast, i stort sett fullständig t.o.m. 2025, 2026 nästan tom), AvgW/AvgL och MaxW/MaxL (snitt/bästa
över många bolag, alla år), B365W/B365L. Filerna cachas i data/raw/tennis_odds/ (gitignored).
"""
from __future__ import annotations

import io
import logging
import re
from datetime import date
from pathlib import Path
from typing import Optional

import pandas as pd
import requests

from src.utils.entity_resolver import normalize_name

log = logging.getLogger(__name__)

BASE = "https://www.tennis-data.co.uk/hrjk-85HytOjkhth76j_ygh4jf7/{year}{suffix}/{year}.xlsx"
CACHE = Path(__file__).resolve().parents[2] / "data" / "raw" / "tennis_odds"


def _num(v) -> Optional[float]:
    try:
        f = float(v)
        return f if f == f and f > 0 else None
    except (TypeError, ValueError):
        return None


def load_year(tour: str, year: int, refresh: bool = False) -> list[dict]:
    CACHE.mkdir(parents=True, exist_ok=True)
    path = CACHE / f"{tour}_{year}.xlsx"
    if refresh or not path.exists():
        resp = requests.get(BASE.format(year=year, suffix="w" if tour == "wta" else ""), timeout=60,
                            headers={"User-Agent": "Mozilla/5.0"})
        resp.raise_for_status()
        path.write_bytes(resp.content)
    import warnings
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        df = pd.read_excel(io.BytesIO(path.read_bytes()))
    out = []
    for _, r in df.iterrows():
        d = pd.to_datetime(r.get("Date"), errors="coerce")
        if pd.isna(d) or not isinstance(r.get("Winner"), str) or not isinstance(r.get("Loser"), str):
            continue
        sets = []
        for k in range(1, 6):
            w, l = _num(r.get(f"W{k}")), _num(r.get(f"L{k}"))
            if w is None and l is None:
                break
            sets.append((int(w or 0), int(l or 0)))
        out.append({
            "tour": tour, "date": d.date().isoformat(), "tournament": str(r.get("Tournament") or ""),
            "level": str(r.get("Series") if tour == "atp" else r.get("Tier") or ""), "court": str(r.get("Court") or ""),
            "surface": str(r.get("Surface") or ""), "round": str(r.get("Round") or ""),
            "best_of": int(_num(r.get("Best of")) or 3), "winner": r["Winner"].strip(), "loser": r["Loser"].strip(),
            "wrank": _num(r.get("WRank")), "lrank": _num(r.get("LRank")), "comment": str(r.get("Comment") or ""),
            "psw": _num(r.get("PSW")), "psl": _num(r.get("PSL")), "avgw": _num(r.get("AvgW")), "avgl": _num(r.get("AvgL")),
            "maxw": _num(r.get("MaxW")), "maxl": _num(r.get("MaxL")), "sets": sets,
        })
    return out


def td_key(name: str) -> Optional[tuple[str, str]]:
    """tennis-data-namn "Auger-Aliassime F." / "Wolf J.J." / "De Minaur A." -> (efternamn utan tecken, initial)."""
    tokens = name.replace(".", ". ").split()
    for i, t in enumerate(tokens):
        if t.endswith(".") and len(t.rstrip(".")) <= 2:
            last = normalize_name(" ".join(tokens[:i])).replace(" ", "")
            init = normalize_name(t)[:1]
            return (last, init) if last and init else None
    return None


def sackmann_keys(full_name: str) -> set[tuple[str, str]]:
    """Sackmann-namn "Felix Auger Aliassime" -> alla (efternamn, initial) där efternamnet är tokens[k:]."""
    toks = normalize_name(full_name).split()
    if len(toks) < 2:
        return set()
    return {("".join(toks[k:]), toks[0][0]) for k in range(1, len(toks))}
