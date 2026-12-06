"""Reservkälla (TheSportsDB) för fotbollsrättning + manuell rättning (offline)."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from src.database.db_manager import DatabaseManager
from src.manual_grade import manual_grade
from src.soccer_grader import TsdbSoccer, _name_variants, grade_soccer

T0 = datetime(2026, 12, 5, 11, 0, tzinfo=timezone.utc)
EV = {"idEvent": "2513033", "strTimestamp": "2026-12-05T11:00:00", "strHomeTeam": "Tondela", "strAwayTeam": "Penafiel",
      "intHomeScore": "1", "intAwayScore": "1", "strStatus": "FT", "strPostponed": "no"}


def _fetch(ev=EV, seen=None):
    def f(url):
        if seen is not None:
            seen.append(url)
        if "searchevents" in url and "Tondela_vs_Penafiel" in url:
            return {"event": [ev]}
        if "searchevents" in url:
            return {"event": None}
        return {"events": []}          # ESPN: tom tavla
    return f


def _db(tmp_path, **kw):
    db = DatabaseManager(str(tmp_path / "t.db"))
    base = dict(match_id="k9", sport="soccer", match_name="CD de Tondela – Penafiel", market="x12", selection="Penafiel",
                odds=3.9, no_vig_prob=0.25, model_prob=0.3, edge_pct=2.1, stake_sek=100.0, status="PENDING",
                pick="Penafiel", start_time=T0.isoformat())
    db.insert_analyzed_match(**{**base, **kw})
    return db


def test_name_variants_strip_club_words():
    assert _name_variants("CD de Tondela") == ["CD de Tondela", "Tondela"]
    assert _name_variants("São Paulo FC")[-1] == "Sao Paulo"


def test_tsdb_score_and_side_swap():
    assert TsdbSoccer(_fetch()).score_90("CD de Tondela", "Penafiel", T0) == (1, 1)
    ev = {**EV, "intHomeScore": "2", "intAwayScore": "0", "strHomeTeam": "Penafiel", "strAwayTeam": "Tondela"}
    f = lambda url: {"event": [ev]} if "Penafiel_vs_Tondela" in url or "Tondela_vs_Penafiel" in url else {"event": None}
    assert TsdbSoccer(f).score_90("CD de Tondela", "Penafiel", T0) == (0, 2)


def test_tsdb_refuses_unfinished_extra_time_and_wrong_time():
    for bad in ({"strStatus": "NS"}, {"strStatus": "AET"}, {"strPostponed": "yes"}, {"intHomeScore": None},
                {"strTimestamp": "2026-12-05T20:00:00"}):
        assert TsdbSoccer(_fetch({**EV, **bad})).score_90("CD de Tondela", "Penafiel", T0) is None


def test_grade_soccer_falls_back_to_tsdb(tmp_path):
    db = _db(tmp_path)
    c = grade_soccer(db, now=T0 + timedelta(hours=4), fetch=_fetch())
    assert c["graded"] == 1
    row = db.get_match("k9", "x12", "Penafiel")
    assert row["status"] == "LOST" and row["profit_sek"] == -100.0


def test_manual_grade_by_score_and_status(tmp_path):
    db = _db(tmp_path)
    assert manual_grade(db, "penafiel", home=1, away=1)["status"] == "LOST"
    assert db.get_match("k9", "x12", "Penafiel")["profit_sek"] == -100.0


def test_manual_grade_won_and_status_only(tmp_path):
    db = _db(tmp_path)
    r = manual_grade(db, "Tondela", market="x12", home=0, away=1)
    assert r["status"] == "WON" and r["profit"] == 290.0
    db = DatabaseManager(str(tmp_path / "u.db"))
    db.insert_analyzed_match(match_id="t1", sport="tennis", match_name="A – B", market="h2h", selection="A", odds=2.0,
                             no_vig_prob=0.5, model_prob=0.55, edge_pct=4.0, stake_sek=150.0, status="PENDING")
    assert manual_grade(db, "A – B", status="won")["profit"] == 150.0


def test_manual_grade_refuses_ambiguity_and_bad_input(tmp_path):
    db = _db(tmp_path)
    assert not manual_grade(db, "Nobody", home=1, away=1)["ok"]
    assert not manual_grade(db, "Penafiel", home=1)["ok"]
    assert not manual_grade(db, "Penafiel")["ok"]
    assert not manual_grade(db, "Penafiel", status="WIN")["ok"]
    assert db.get_match("k9", "x12", "Penafiel")["status"] == "PENDING"
    db.insert_analyzed_match(match_id="k9", sport="soccer", match_name="CD de Tondela – Penafiel", market="totals",
                             selection="Over 2.5", odds=2.0, no_vig_prob=0.5, model_prob=0.55, edge_pct=4.0, stake_sek=100.0,
                             status="PENDING", line=2.5, pick="Over", start_time=T0.isoformat())
    assert not manual_grade(db, "Penafiel", home=1, away=1)["ok"]            # två öppna spel -> tvetydigt
    assert manual_grade(db, "Penafiel", market="totals", home=1, away=1)["status"] == "LOST"
