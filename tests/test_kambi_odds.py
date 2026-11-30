"""Offline-tester för kambi_odds.py (ny oddskälla, ersätter The Odds API). Inga riktiga
nätverksanrop - allt injiceras (samma mönster som övriga datafetchers)."""
from __future__ import annotations

from datetime import datetime, timezone

import pytest

from src.data_fetchers import kambi_odds as kambi


def _matches_payload(events: list[dict]) -> dict:
    return {"events": [{"event": e} for e in events]}


def test_fetch_matches_filters_by_league_path_and_parses_fields():
    def fake_fetch(url: str):
        if "basketball" not in url or "paf" not in url:
            return None
        return _matches_payload([
            {"id": 1, "homeName": "Boston Celtics", "awayName": "LA Lakers",
             "start": "2026-11-30T19:00:00Z", "path": [{"englishName": "Basketball"}, {"englishName": "NBA"}]},
            {"id": 2, "homeName": "Real Madrid", "awayName": "Barcelona",
             "start": "2026-11-30T19:00:00Z", "path": [{"englishName": "Basketball"}, {"englishName": "Euroleague"}]},
        ])

    out = kambi.fetch_matches("nba", fetch=fake_fetch, offerings=("paf",))
    assert len(out["paf"]) == 1
    m = out["paf"][0]
    assert m.home == "Boston Celtics" and m.away == "LA Lakers" and m.event_id == 1
    assert m.start == datetime(2026, 11, 30, 19, 0, tzinfo=timezone.utc)


def test_fetch_matches_tolerates_missing_bolag_without_crashing():
    out = kambi.fetch_matches("nba", fetch=lambda url: None, offerings=("paf", "atg"))
    assert out == {"paf": [], "atg": []}


def test_fetch_matches_skips_malformed_events():
    def fake_fetch(url: str):
        return _matches_payload([
            {"id": None, "homeName": "A", "awayName": "B", "start": "2026-11-30T19:00:00Z",
             "path": [{"englishName": "Basketball"}, {"englishName": "NBA"}]},   # id saknas
            {"id": 2, "homeName": "A", "awayName": "B", "start": "inte-ett-datum",
             "path": [{"englishName": "Basketball"}, {"englishName": "NBA"}]},   # trasigt datum
            {"id": 3, "awayName": "B", "start": "2026-11-30T19:00:00Z",
             "path": [{"englishName": "Basketball"}, {"englishName": "NBA"}]},   # homeName saknas
        ])
    out = kambi.fetch_matches("nba", fetch=fake_fetch, offerings=("paf",))
    assert out["paf"] == []


T0 = datetime(2026, 11, 30, 19, 0, tzinfo=timezone.utc)


def _offer(label: str, outcomes: list[dict], tags: list[str] | None = None, **extra) -> dict:
    return {"criterion": {"englishLabel": label}, "outcomes": outcomes, "tags": tags or [], **extra}


def _team(name: str, odds, line=None, otype="OT_ONE", status="OPEN") -> dict:
    o = {"participant": name, "englishLabel": name, "type": otype, "odds": odds, "status": status}
    if line is not None:
        o["line"] = line
    return o


def _ou(otype: str, line: int, odds, status="OPEN") -> dict:
    return {"englishLabel": "Over" if otype == "OT_OVER" else "Under", "type": otype, "line": line,
            "odds": odds, "status": status}


ML, PS, TP = ("Moneyline - Including Overtime", "Point Spread - Including Overtime",
              "Total Points - Including Overtime")


def _nba_matches(**ids) -> dict:
    return {bm: [kambi.KambiMatch(event_id=eid, offering=bm, home="Boston Celtics", away="LA Lakers", start=T0)]
            for bm, eid in ids.items()}


def test_find_lines_devigs_per_bolag_and_only_over_bolag_som_har_matchen():
    matches = {**_nba_matches(paf=10, svenskaspel=20), "atg": []}   # ATG saknar matchen

    def fake_fetch(url: str):
        if "event/10" in url:
            return {"betOffers": [_offer(ML, [_team("Boston Celtics", 1800), _team("LA Lakers", 2200, otype="OT_TWO")])]}
        if "event/20" in url:
            return {"betOffers": [_offer(ML, [_team("Boston Celtics", 1850), _team("LA Lakers", 2100, otype="OT_TWO")])]}
        return None

    lines = kambi.find_lines(matches, "Boston Celtics", "Los Angeles Lakers", "nba", fetch=fake_fetch, near_time=T0)
    by_side = {l.side: l for l in lines}
    a = by_side["a"]
    assert a.market == "h2h" and a.line is None and a.is_main_line
    assert a.n_bookmakers == 2 and a.best_price == pytest.approx(1.85) and a.best_bookmaker == "svenskaspel"
    p_paf = (1 / 1.8) / (1 / 1.8 + 1 / 2.2)
    p_ss = (1 / 1.85) / (1 / 1.85 + 1 / 2.1)
    assert a.true_prob == pytest.approx((p_paf + p_ss) / 2, abs=1e-12)
    assert by_side["a"].true_prob + by_side["b"].true_prob == pytest.approx(1.0)
    assert dict(a.prices) == {"paf": 1.8, "svenskaspel": 1.85}


def test_find_lines_reads_all_alt_lines_and_groups_exact_lines_across_bolag():
    matches = _nba_matches(paf=1, atg=2)

    def fake_fetch(url: str):
        common = [
            _offer(PS, [_team("Boston Celtics", 1900, -5500), _team("LA Lakers", 1900, 5500, "OT_TWO")], ["MAIN_LINE"]),
            _offer(PS, [_team("Boston Celtics", 2300, -8500), _team("LA Lakers", 1600, 8500, "OT_TWO")]),
            _offer(TP, [_ou("OT_OVER", 220500, 1900), _ou("OT_UNDER", 220500, 1900)], ["MAIN_LINE"]),
        ]
        if "event/1." in url:   # bara paf har alt-linjen 225.5
            common.append(_offer(TP, [_ou("OT_OVER", 225500, 2400), _ou("OT_UNDER", 225500, 1550)]))
        return {"betOffers": common}

    lines = kambi.find_lines(matches, "Boston Celtics", "Los Angeles Lakers", "nba", fetch=fake_fetch, near_time=T0)
    keys = {(l.market, l.side, l.line): l for l in lines}
    assert set(keys) == {("spreads", "a", -5.5), ("spreads", "b", 5.5), ("spreads", "a", -8.5), ("spreads", "b", 8.5),
                         ("totals", "over", 220.5), ("totals", "under", 220.5),
                         ("totals", "over", 225.5), ("totals", "under", 225.5)}
    assert keys[("spreads", "a", -5.5)].is_main_line and not keys[("spreads", "a", -8.5)].is_main_line
    assert keys[("spreads", "a", -5.5)].n_bookmakers == 2
    alt = keys[("totals", "over", 225.5)]
    assert alt.n_bookmakers == 1 and alt.best_bookmaker == "paf"   # aldrig ett pris från atg
    assert alt.true_prob == pytest.approx((1 / 2.4) / (1 / 2.4 + 1 / 1.55))


def test_find_lines_skips_half_suspended_offer_but_keeps_the_others():
    """Verifierat live: Kambis huvudlinje kan ha ett utfall SUSPENDED utan odds - hela paret hoppas över."""
    matches = _nba_matches(paf=1)

    def fake_fetch(url: str):
        return {"betOffers": [
            _offer(PS, [_team("Boston Celtics", None, -2500, status="SUSPENDED"), _team("LA Lakers", 2600, 2500, "OT_TWO")],
                   ["MAIN_LINE"]),
            _offer(PS, [_team("Boston Celtics", 1910, -4500), _team("LA Lakers", 1830, 4500, "OT_TWO")]),
            _offer(TP, [_ou("OT_OVER", 220500, 1900), _ou("OT_UNDER", 220500, 1900)], suspended=True),
        ]}

    lines = kambi.find_lines(matches, "Boston Celtics", "LA Lakers", "nba", fetch=fake_fetch, near_time=T0)
    assert {(l.market, l.line) for l in lines} == {("spreads", -4.5), ("spreads", 4.5)}


def test_find_lines_rejects_inconsistent_or_foreign_offers():
    matches = _nba_matches(paf=1)

    def fake_fetch(url: str):
        return {"betOffers": [
            _offer(PS, [_team("Boston Celtics", 1900, -5500), _team("LA Lakers", 1900, 4500, "OT_TWO")]),   # linjer ej motsatta
            _offer(TP, [_ou("OT_OVER", 220500, 1900), _ou("OT_UNDER", 221500, 1900)]),                     # olika totals
            _offer(ML, [_team("Boston Celtics", 1800), _team("Miami Heat", 2000, otype="OT_TWO")]),           # fel lag
            _offer("Player Points - LeBron James", [_ou("OT_OVER", 25500, 1900), _ou("OT_UNDER", 25500, 1900)]),  # prop
            _offer(ML, [_team("Boston Celtics", 1800)]),                                                     # ett utfall
        ]}

    assert kambi.find_lines(matches, "Boston Celtics", "LA Lakers", "nba", fetch=fake_fetch, near_time=T0) == []


def test_find_lines_returns_none_when_no_bolag_has_the_match():
    assert kambi.find_lines({"paf": [], "atg": []}, "X", "Y", "nba", fetch=lambda u: None) is None


def test_find_lines_event_matching_ignores_home_away_order_and_requires_near_start():
    later = kambi.KambiMatch(event_id=2, offering="paf", home="Boston Celtics", away="LA Lakers",
                             start=T0.replace(day=2, month=12))
    swapped = kambi.KambiMatch(event_id=1, offering="paf", home="la lakers", away="BOSTON CELTICS", start=T0)
    seen: list[str] = []

    def fake_fetch(url: str):
        seen.append(url)
        return {"betOffers": [_offer(ML, [_team("LA Lakers", 2200), _team("Boston Celtics", 1800, otype="OT_TWO")])]}

    lines = kambi.find_lines({"paf": [later, swapped]}, "Boston Celtics", "LA Lakers", "nba", fetch=fake_fetch, near_time=T0)
    assert any("event/1." in u for u in seen) and not any("event/2." in u for u in seen)
    by_side = {l.side: l for l in lines}
    assert by_side["a"].best_price == pytest.approx(1.8)    # Celtics = a, oavsett Kambis hemma/borta
    assert kambi.find_lines({"paf": [later]}, "Boston Celtics", "LA Lakers", "nba", fetch=fake_fetch, near_time=T0) is None


def test_find_lines_tennis_uses_fuzzy_names_and_tennis_criteria():
    m = kambi.KambiMatch(event_id=5, offering="paf", home="Elena Pridankina", away="Valentina Ryser", start=T0)

    def fake_fetch(url: str):
        return {"betOffers": [
            _offer("Match Odds", [_team("Elena Pridankina", 1320), _team("Valentina Ryser", 3250, otype="OT_TWO")]),
            _offer("Game Handicap", [_team("Elena Pridankina", 1910, -4500), _team("Valentina Ryser", 1830, 4500, "OT_TWO")]),
            _offer("Total Games", [_ou("OT_OVER", 20500, 1880), _ou("OT_UNDER", 20500, 1840)], ["MAIN_LINE"]),
            _offer("Set Handicap", [_team("Elena Pridankina", 1700, -1500), _team("Valentina Ryser", 2100, 1500, "OT_TWO")]),
            _offer("Total Games - Set 1", [_ou("OT_OVER", 9500, 1800), _ou("OT_UNDER", 9500, 1900)]),
        ]}

    lines = kambi.find_lines({"paf": [m]}, "Elena Pridankina", "Valentina Ryser", "wta", fetch=fake_fetch, near_time=T0)
    assert {(l.market, l.side, l.line) for l in lines} == {
        ("h2h", "a", None), ("h2h", "b", None), ("spreads", "a", -4.5), ("spreads", "b", 4.5),
        ("totals", "over", 20.5), ("totals", "under", 20.5)}
    # Ett namn med accent/annan stavning från ESPN matchas ändå (normalisering + rapidfuzz >= 88)
    lines2 = kambi.find_lines({"paf": [m]}, "Elena Pridánkina", "Valentina Ryser", "wta", fetch=fake_fetch, near_time=T0)
    assert lines2 and len(lines2) == 6


def test_find_lines_skips_duplicate_line_within_one_bolag():
    matches = _nba_matches(paf=1)

    def fake_fetch(url: str):
        return {"betOffers": [
            _offer(TP, [_ou("OT_OVER", 220500, 1900), _ou("OT_UNDER", 220500, 1900)]),
            _offer(TP, [_ou("OT_OVER", 220500, 2000), _ou("OT_UNDER", 220500, 1800)]),
        ]}

    assert kambi.find_lines(matches, "Boston Celtics", "LA Lakers", "nba", fetch=fake_fetch, near_time=T0) == []


def test_side_of_never_maps_both_names_to_one_side():
    assert kambi.side_of("nba", "Boston Celtics", "Celtics", "Boston Celtics") is None
    assert kambi.side_of("wta", "X Y", "Same Name", "Same Name") is None
    assert kambi.side_of("nba", "Golden State Warriors", "Boston Celtics", "LA Lakers") is None


