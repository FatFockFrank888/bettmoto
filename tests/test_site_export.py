"""Offline-tester för site_export.py (FAS: interface/overlay, etapp 2). Inga riktiga
nätverksanrop - allt injiceras."""
from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Optional

from src.data_fetchers import espn_fetcher as ef
from src.database.db_manager import DatabaseManager
from src.site_export import build_site

NOW = datetime(2026, 11, 30, 3, 0, tzinfo=timezone.utc)


def _nba_scoreboard_event(event_id: str, state: str) -> dict:
    return {
        "competitions": [{
            "id": event_id, "status": {"period": 2, "displayClock": "4:00 - 2nd", "type": {"state": state}},
            "competitors": [
                {"id": "1", "homeAway": "home", "score": "50", "team": {"displayName": "Boston Celtics", "abbreviation": "BOS"}},
                {"id": "2", "homeAway": "away", "score": "48", "team": {"displayName": "LA Lakers", "abbreviation": "LAL"}},
            ],
        }],
    }


def _fetch_with_one_live_nba_game(url: str) -> Optional[dict]:
    if ef.NBA_SCOREBOARD.format(ymd=NOW.strftime("%Y%m%d")) == url:
        return {"events": [_nba_scoreboard_event("e1", "in")]}
    return {"events": []}


def test_build_site_writes_both_sport_json_files(tmp_path):
    db = DatabaseManager(tmp_path / "db.sqlite")
    db.insert_analyzed_match(match_id="e1", sport="nba", match_name="Lakers at Celtics", market="h2h",
                             selection="Boston Celtics", odds=1.80, no_vig_prob=0.55, model_prob=0.6,
                             edge_pct=5.0, stake_sek=150.0, status="PENDING")
    out_dir = tmp_path / "site"

    build_site(db, out_dir, now=NOW, web_src=tmp_path / "no_web_here", fetch=_fetch_with_one_live_nba_game)

    nba_data = json.loads((out_dir / "nba" / "data.json").read_text(encoding="utf-8"))
    tennis_data = json.loads((out_dir / "tennis" / "data.json").read_text(encoding="utf-8"))
    assert len(nba_data["bets"]) == 1 and nba_data["bets"][0]["selection"] == "Boston Celtics"
    assert tennis_data["bets"] == []


def test_build_site_pairs_live_score_by_matching_event_id(tmp_path):
    db = DatabaseManager(tmp_path / "db.sqlite")
    db.insert_analyzed_match(match_id="e1", sport="nba", match_name="Lakers at Celtics", market="h2h",
                             selection="Boston Celtics", odds=1.80, no_vig_prob=0.55, model_prob=0.6,
                             edge_pct=5.0, stake_sek=150.0, status="PENDING")
    out_dir = tmp_path / "site"

    build_site(db, out_dir, now=NOW, web_src=tmp_path / "no_web_here", fetch=_fetch_with_one_live_nba_game)

    nba_data = json.loads((out_dir / "nba" / "data.json").read_text(encoding="utf-8"))
    assert len(nba_data["live"]) == 1
    live = nba_data["live"][0]
    assert live["event_id"] == nba_data["bets"][0]["match_id"] == "e1"   # samma ESPN event-id, direkt matchbart i JS
    assert live["home_score"] == 50 and live["home_logo"] == "https://a.espncdn.com/i/teamlogos/nba/500/bos.png"


def test_build_site_orders_bets_pending_first(tmp_path):
    db = DatabaseManager(tmp_path / "db.sqlite")
    db.insert_analyzed_match(match_id="won1", sport="nba", match_name="A v B", market="h2h", selection="A",
                             odds=1.5, no_vig_prob=0.6, model_prob=0.65, edge_pct=5.0, stake_sek=100.0, status="PENDING")
    db.update_match_result("won1", "h2h", "A", "WON", 50.0)
    db.insert_analyzed_match(match_id="pend1", sport="nba", match_name="C v D", market="h2h", selection="C",
                             odds=1.5, no_vig_prob=0.6, model_prob=0.65, edge_pct=5.0, stake_sek=100.0, status="PENDING")

    build_site(db, tmp_path / "site", now=NOW, web_src=tmp_path / "no_web_here", fetch=lambda u: {"events": []})

    data = json.loads((tmp_path / "site" / "nba" / "data.json").read_text(encoding="utf-8"))
    assert [b["match_id"] for b in data["bets"]] == ["pend1", "won1"]   # PENDING före WON


def test_build_site_tolerates_live_score_fetch_failure(tmp_path):
    db = DatabaseManager(tmp_path / "db.sqlite")
    build_site(db, tmp_path / "site", now=NOW, web_src=tmp_path / "no_web_here", fetch=lambda u: None)
    data = json.loads((tmp_path / "site" / "nba" / "data.json").read_text(encoding="utf-8"))
    assert data["live"] == [] and data["bets"] == []


def test_build_site_copies_index_html_when_present(tmp_path):
    db = DatabaseManager(tmp_path / "db.sqlite")
    web_src = tmp_path / "web"
    web_src.mkdir()
    (web_src / "index.html").write_text("<html>hej</html>", encoding="utf-8")

    out_dir = tmp_path / "site"
    build_site(db, out_dir, now=NOW, web_src=web_src, fetch=lambda u: {"events": []})

    assert (out_dir / "index.html").read_text(encoding="utf-8") == "<html>hej</html>"


def test_build_site_tolerates_missing_index_html(tmp_path):
    db = DatabaseManager(tmp_path / "db.sqlite")
    out_dir = tmp_path / "site"
    build_site(db, out_dir, now=NOW, web_src=tmp_path / "no_web_here", fetch=lambda u: {"events": []})
    assert not (out_dir / "index.html").exists()   # ingen krasch, bara ingen startsida skriven


def test_build_site_copies_pwa_files_with_unique_build_id(tmp_path):
    from pathlib import Path
    web = Path(__file__).resolve().parents[1] / "web"
    db = DatabaseManager(tmp_path / "db.sqlite")
    out = tmp_path / "site"
    build_site(db, out, now=NOW, web_src=web, fetch=lambda u: {"events": []})
    for f in ("index.html", "manifest.webmanifest", "sw.js", "icons/icon-192.png", "icons/icon-512.png",
              "icons/maskable-512.png", "icons/apple-touch-icon.png"):
        assert (out / f).exists(), f
    sw = (out / "sw.js").read_text(encoding="utf-8")
    assert "__BUILD_ID__" not in sw and NOW.strftime("%Y%m%d%H%M%S") in sw
    manifest = json.loads((out / "manifest.webmanifest").read_text(encoding="utf-8"))
    assert manifest["display"] == "standalone" and manifest["start_url"] == "./"
    assert {i["sizes"] for i in manifest["icons"]} == {"192x192", "512x512"}
    html = (out / "index.html").read_text(encoding="utf-8")
    assert 'rel="manifest"' in html and 'serviceWorker' in html


def _tennis_comp(cid: str, a: str, b: str) -> dict:
    return {"id": cid, "date": "2026-11-30T01:30Z", "status": {"period": 2, "type": {"state": "in"}},
            "competitors": [
                {"id": "1", "athlete": {"displayName": a}, "linescores": [{"value": 6.0, "winner": True}, {"value": 2.0}]},
                {"id": "2", "athlete": {"displayName": b}, "linescores": [{"value": 4.0, "winner": False}, {"value": 3.0}]},
            ]}


def test_tennis_live_only_our_matches_with_sets_and_profiles(tmp_path):
    """Etapp 4: tennisens livescore visar bara matcher vi har spel/skuggspel på, med set-games; spelarna
    får en profil ur vår egen databas (fuzzy-matchad), okända spelare får ingen (aldrig gissad)."""
    db = DatabaseManager(tmp_path / "db.sqlite"); db.init_schema()
    db.upsert_tennis_players([{"player_id": "ATP_1", "tour": "ATP", "full_name": "Jannik Sinner",
                               "normalized_name": "jannik sinner", "hand": "R", "elo_overall": 2150.0, "elo_hard": 2190.0}])
    db.insert_analyzed_match(match_id="t1", sport="tennis", match_name="Jannik Sinner – Okänd Spelare", market="h2h",
                             selection="Jannik Sinner", odds=1.5, no_vig_prob=0.62, model_prob=0.66, edge_pct=4.0,
                             stake_sek=100.0, status="SHADOW", is_shadow=True, shadow_reason="low_edge",
                             analysis={"participants": [{"name": "Jannik Sinner"}, {"name": "Okänd Spelare"}]})

    def fetch(url: str) -> Optional[dict]:
        if url == ef.TENNIS_SCOREBOARD.format(tour="atp", ymd=NOW.strftime("%Y%m%d")):
            return {"events": [{"groupings": [{"grouping": {"slug": "mens-singles"}, "competitions": [
                _tennis_comp("t1", "Jannik Sinner", "Okänd Spelare"), _tennis_comp("t9", "X", "Y")]}]}]}
        return {"events": []}

    build_site(db, tmp_path / "site", now=NOW, web_src=tmp_path / "none", fetch=fetch)
    data = json.loads((tmp_path / "site" / "tennis" / "data.json").read_text(encoding="utf-8"))
    assert [s["event_id"] for s in data["live"]] == ["t1"]
    live = data["live"][0]
    assert (live["home_score"], live["away_score"], live["home_lines"], live["away_lines"]) == (1, 0, [6, 2], [4, 3])
    assert set(data["players"]) == {"Jannik Sinner"}
    assert data["players"]["Jannik Sinner"]["elo_hard"] == 2190.0
    assert data["shadow"][0]["shadow_reason"] == "low_edge"
    assert set(data["shadow_by_reason"]) == {"low_edge", "questionable", "totals_off", "match_block", "unknown"}
    assert data["shadow_by_reason"]["low_edge"]["n"] == 0   # inget avgjort än
