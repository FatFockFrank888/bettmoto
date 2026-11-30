"""Daglig Telegram-sammanfattning (src/notifications/daily_summary.py)."""
from __future__ import annotations

from datetime import datetime, timezone

from src.database.db_manager import DatabaseManager
from src.notifications.daily_summary import SITE_URL, build_summary, send_daily_summary

NOW = datetime(2026, 12, 2, 6, 13, tzinfo=timezone.utc)   # 07:13 svensk tid, "igår" = 1/12


def _bet(db, mid, sport, sel, status, profit, start, shadow=False, market="h2h", stake=200.0, odds=2.0):
    db.insert_analyzed_match(match_id=mid, sport=sport, match_name="A at B", market=market, selection=sel,
                             odds=odds, no_vig_prob=0.5, model_prob=0.55, edge_pct=5.0, stake_sek=stake,
                             status=status, is_shadow=shadow, start_time=start)
    if profit is not None:
        db.update_match_result(mid, market, sel, status, profit)


def test_summary_lists_yesterday_open_suggested_and_totals(tmp_path):
    db = DatabaseManager(tmp_path / "d.db")
    _bet(db, "1", "nba", "Boston Celtics", "WON", 200.0, "2026-12-01T01:00:00+00:00")   # 1/12 02:00 svensk tid
    _bet(db, "2", "nba", "Miami Heat +4.5", "LOST", -200.0, "2026-12-01T03:30:00+00:00", market="spreads")
    _bet(db, "3", "nba", "Old", "WON", 100.0, "2026-11-20T01:00:00+00:00", stake=100.0)   # inte igår
    _bet(db, "4", "nba", "Open", "PENDING", None, "2026-12-03T01:00:00+00:00")
    _bet(db, "5", "nba", "Sugg", "SUGGESTED", None, "2026-12-03T01:00:00+00:00", market="totals")
    _bet(db, "6", "nba", "Over 220.5", "LOST", -100.0, "2026-12-01T01:00:00+00:00", shadow=True, market="totals")
    text = build_summary(db, NOW)
    assert text.startswith("📊 BettMoto – 2/12")
    assert "🏀 NBA" in text and "🎾 Tennis" not in text            # tennis utan aktivitet visas inte
    assert "Igår: 0 kr" in text and "✅ Boston Celtics @ 2.00 (+200 kr)" in text and "❌ Miami Heat +4.5" in text
    assert "Old" not in text                                       # avgjort men inte igår
    assert "Öppna spel: 1" in text and "Förslag som väntar: 1" in text
    assert "Hittills: 3 avgjorda · träff 67 % · ROI +20.0 % · +100 kr" in text
    assert "Skuggspel: 1 avgjorda · -100 kr" in text
    assert SITE_URL in text


def test_summary_without_activity_is_still_useful(tmp_path):
    text = build_summary(DatabaseManager(tmp_path / "e.db"), NOW)
    assert "Inga spel eller förslag ännu" in text and SITE_URL in text


def test_send_daily_summary_posts_to_telegram(tmp_path):
    calls = []
    ok = send_daily_summary(DatabaseManager(tmp_path / "f.db"), "TOK", "123", NOW,
                            post=lambda url, payload: calls.append((url, payload)) or {"ok": True})
    assert ok and "botTOK/sendMessage" in calls[0][0] and calls[0][1]["chat_id"] == "123"


def test_live_tennis_daily_budget_caps_calls_per_utc_day(tmp_path):
    import main as app
    db = DatabaseManager(tmp_path / "b.db")
    day1 = datetime(2026, 12, 2, 10, 0, tzinfo=timezone.utc)
    for _ in range(app.LIVE_TENNIS_DAILY_BUDGET):
        assert app._live_tennis_budget_ok(db, day1)
        app._count_live_tennis_call(db, day1)
    assert not app._live_tennis_budget_ok(db, day1)                       # gränsen nådd
    assert app._live_tennis_budget_ok(db, datetime(2026, 12, 3, 0, 1, tzinfo=timezone.utc))   # nytt dygn
    assert app.LIVE_TENNIS_DAILY_BUDGET < 100                              # under API:ets gratisgräns


def test_workflows_accept_apps_script_ticks():
    from pathlib import Path
    root = Path(__file__).resolve().parents[1] / ".github" / "workflows"
    assert "types: [tick30]" in (root / "live-and-grade.yml").read_text(encoding="utf-8")
    assert "types: [tick5]" in (root / "poll-telegram.yml").read_text(encoding="utf-8")
    gs = (Path(__file__).resolve().parents[1] / "src" / "sheets_sync" / "apps_script" / "Code.gs").read_text(encoding="utf-8")
    assert "function tick30()" in gs and "function tick5()" in gs
