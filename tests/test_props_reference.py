"""Konsensusmotorn på props: DraftKings-hämtare, parning mot Kambi, grindens utfallsvillkor (2026-12-05)."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from src.agents import consensus_engine as ce
from src.agents import props_reference as pr
from src.agents import reference_shadow as rs
from src.data_fetchers import dk_props
from src.database.db_manager import DatabaseManager
from src.props.kambi_props import PropLine

NOW = datetime(2026, 12, 5, 20, 0, tzinfo=timezone.utc)
START = NOW + timedelta(hours=2)


def _item(aid: str, typ: str, line: float, dec: float, open_dec: float | None = None) -> dict:
    return {"athlete": {"$ref": f"http://x/athletes/{aid}?lang=en"}, "type": {"name": typ},
            "odds": {"decimal": {"value": str(dec), "open": str(open_dec or dec)}, "total": {"value": str(line)}}}


def _pair(aid: str, typ: str, line: float, over: float, under: float) -> list[dict]:
    return [_item(aid, typ, line, over), _item(aid, typ, line, under)]


def test_parse_props_pairs_first_row_is_over_and_skips_ladders():
    items = (_pair("1", "Total Points", 17.5, 1.92, 1.84) + _pair("1", "Points Milestones", 20.5, 2.0, 1.8)
             + [_item("2", "Total Points", 10.5, 1.9)]                                # ofullständigt par
             + [_item("3", "Total Points", 10.5, 1.9), _item("3", "Total Points", 11.5, 1.9)])   # olika linje
    out = dk_props.parse_props(items, dk_props.NBA_TYPES)
    assert len(out) == 1
    p = out[0]
    assert (p.athlete_id, p.market, p.line, p.over_odds, p.under_odds) == ("1", "pts", 17.5, 1.92, 1.84)
    assert abs(p.p_over - (1 / 1.92) / (1 / 1.92 + 1 / 1.84)) < 1e-9


def test_fetch_items_pages_and_roster_names():
    pages = {1: {"pageCount": 3, "items": [{"a": 1}]}, 2: {"items": [{"a": 2}]}, 3: {"items": [{"a": 3}]}}

    def fetch(url: str):
        if "propBets" in url:
            return pages[int(url.rsplit("page=", 1)[1])]
        return {"athletes": [{"items": [{"id": "9", "fullName": "A B"}]}, {"id": "7", "fullName": "C D"}]}

    assert [i["a"] for i in dk_props.fetch_items("basketball/nba", "5", fetch)] == [1, 2, 3]
    assert dk_props.roster_names("hockey/nhl", "1", fetch) == {"9": "A B", "7": "C D"}
    assert dk_props.fetch_items("basketball/nba", "5", lambda u: None) is None


def _kambi_line(player: str, line: float, over: float, under: float, p_over: float) -> PropLine:
    return PropLine(player=player, market="pts", line=line, over_price=over, under_price=under, over_book="paf",
                    under_book="paf", p_over=p_over, n_books=3, prices=(("paf", over, under),))


def _fetch_for(items: list[dict]):
    def fetch(url: str):
        if "propBets" in url:
            return {"pageCount": 1, "items": items}
        return {"athletes": [{"id": "1", "fullName": "Paul George"}, {"id": "2", "fullName": "Sam Hauser"}]}
    return fetch


def test_record_game_stores_quotes_decision_and_snapshot(tmp_path):
    db = DatabaseManager(tmp_path / "p.db")
    items = _pair("1", "Total Points", 17.5, 1.80, 2.00) + _pair("2", "Total Points", 6.5, 1.90, 1.90)
    # DraftKings över-sannolikhet ~0.526; Kambi betalar 2.00 på över => värde 2.00*0.526-1 = +5 %
    lines = [_kambi_line("Paul George", 17.5, 2.00, 1.80, 0.50),
             _kambi_line("Sam Hauser", 7.5, 1.90, 1.90, 0.50),            # annan linje hos DK -> hoppas över
             _kambi_line("Okänd Spelare", 5.5, 1.9, 1.9, 0.5)]
    c = pr.record_game(db, "props", "E1", START, lines, ["10", "11"], lambda n: f"E1:{n[:2]}", NOW, _fetch_for(items))
    assert c["paired"] == 1 and c["other_line"] == 1 and c["unmatched"] == 1 and c["decisions"] == 1
    q = {(r["source"], r["side"]): r for r in db.get_ref_quotes("props")}
    assert set(q) == {("kambi", "over"), ("kambi", "under"), ("draftkings", "over"), ("draftkings", "under")}
    es = db.get_engine_shadow()
    assert len(es) == 1 and es[0]["sport"] == "props" and es[0]["side"] == "over"
    assert 4.5 < es[0]["value_pct"] < 5.5
    snaps = db.get_line_snapshots(sport="props_dk")
    assert len(snaps) == 1 and snaps[0]["selection"].endswith(pr.SNAP_SUFFIX) and snaps[0]["model_prob"] > 0.5


def test_dk_snapshots_do_not_delete_model_snapshots(tmp_path):
    db = DatabaseManager(tmp_path / "s.db")
    base = {"match_id": "E1:1", "market": "prop_pts", "pick": "Over", "line": 17.5, "model_prob": 0.5,
            "no_vig_prob": 0.5, "odds": 1.9, "start_time": START.isoformat()}
    db.upsert_line_snapshots([{**base, "sport": "props", "selection": "Paul George över 17.5 poäng"}], now=NOW)
    db.upsert_line_snapshots([{**base, "sport": "props_dk", "selection": "Paul George över 17.5 poäng [DK]"}], now=NOW)
    db.upsert_line_snapshots([{**base, "sport": "props", "selection": "Paul George över 17.5 poäng"}], now=NOW)
    assert len(db.get_line_snapshots(sport="props")) == 1 and len(db.get_line_snapshots(sport="props_dk")) == 1


def test_gate_needs_outcome_evidence_for_props():
    clvs = [0.03 + 0.001 * (i % 5) for i in range(60)]
    assert ce.gate_transition(clvs, False)[0] is True                                   # sidor: bara CLV
    assert ce.gate_transition(clvs, False, (False, "för få"))[0] is False               # props utan utfallsbevis
    on, why = ce.gate_transition(clvs, False, (True, "utfall ok"))
    assert on and "utfall ok" in why
    assert ce.gate_transition(clvs, True, (False, ""))[0] is True                       # stängning styrs av CLV


def test_outcome_gate_thresholds():
    assert ce.outcome_gate([0.01] * 10)[0] is False                                      # för få linjer
    good = [0.02 + 0.01 * ((i % 3) - 1) for i in range(200)]
    assert ce.outcome_gate(good)[0] is True
    noisy = [(-1) ** i * 0.3 for i in range(200)]
    assert ce.outcome_gate(noisy)[0] is False


def test_close_uses_draftkings_for_props_and_outcome_evidence(tmp_path):
    db = DatabaseManager(tmp_path / "g.db")
    pr.record_game(db, "props", "E1", START, [_kambi_line("Paul George", 17.5, 2.00, 1.80, 0.50)], ["10"],
                   lambda n: "E1:1", START - timedelta(minutes=20), _fetch_for(_pair("1", "Total Points", 17.5, 1.80, 2.00)))
    after = START + timedelta(minutes=1)
    clvs = rs.gate_clvs(db, after)
    assert "props:pts" in clvs and clvs["props:pts"][0][1] > 0.04                       # DraftKings-stängning
    assert rs.outcome_evidence(db, "soccer:x12") is None
    ok, why = rs.outcome_evidence(db, "props:pts")
    assert ok is False and "0/150" in why
