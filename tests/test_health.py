"""Drifthälsa: körlogg, problemdetektering, larm med spärr, driftrad."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from src.database.db_manager import DatabaseManager
from src.notifications import health

NOW = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)


def test_detect_problems_flags_system_failures_only():
    assert health.detect_problems({"analyzed": 7, "skipped_no_odds": 4}, {"skipped_unresolved_player": 24}) == []
    keys = {k for k, _ in health.detect_problems(
        {"skipped_no_regression": 1, "skipped_no_injury_data": 5, "errors": 3},
        {"errors": 4})}
    assert keys == {"nba_no_regression", "nba_no_injuries", "nba_errors", "tennis_errors"}
    assert [k for k, _ in health.detect_problems({"skipped_no_stats": 3, "analyzed": 0}, {})] == ["nba_no_stats"]
    assert health.detect_problems({"skipped_no_stats": 3, "analyzed": 2}, {}) == []   # delvis ok -> inget larm


def test_alert_is_throttled_per_problem(tmp_path):
    db = DatabaseManager(tmp_path / "h.db")
    sent = []
    send = lambda text: sent.append(text) or True
    p = [("nba_errors", "NBA: 3 fel")]
    assert health.alert(db, p, send, NOW) == 1
    assert health.alert(db, p, send, NOW + timedelta(hours=1)) == 0          # spärrat
    assert health.alert(db, p, send, NOW + timedelta(hours=7)) == 1          # efter 6 h igen
    assert health.alert(db, [("tennis_errors", "x")], send, NOW + timedelta(hours=1)) == 1   # annan typ
    assert sent[0].startswith("⚠️ BettMoto-larm")


def test_failed_send_is_retried_next_time(tmp_path):
    db = DatabaseManager(tmp_path / "f.db")
    assert health.alert(db, [("nba_errors", "x")], lambda t: False, NOW) == 0
    assert health.alert(db, [("nba_errors", "x")], lambda t: True, NOW + timedelta(minutes=30)) == 1


def test_run_log_and_health_line(tmp_path):
    db = DatabaseManager(tmp_path / "r.db")
    assert "INGEN körning" in health.health_line(db, NOW)
    health.record_run(db, {"analyzed": 7, "errors": 1}, {"analyzed": 2}, NOW - timedelta(hours=30))   # för gammal
    health.record_run(db, {"analyzed": 7}, {"analyzed": 0}, NOW - timedelta(hours=1))
    health.record_run(db, {"analyzed": 6, "errors": 2}, {"analyzed": 1}, NOW - timedelta(minutes=30))
    line = health.health_line(db, NOW)
    assert "2 körningar senaste dygnet" in line and "14 matchanalyser" in line and "2 fel" in line
    assert "senast 12:30" in line                                           # svensk tid (UTC+1)
    for i in range(250):
        health.record_run(db, {}, {}, NOW)
    import json
    assert len(json.loads(db.get_setting(health.RUN_LOG_KEY))) == health.RUN_LOG_KEEP


def test_workflow_and_apps_script_have_daily_tick():
    from pathlib import Path
    root = Path(__file__).resolve().parents[1]
    assert "types: [tick-daily]" in (root / ".github/workflows/update-db.yml").read_text(encoding="utf-8")
    assert "function tickDaily()" in (root / "src/sheets_sync/apps_script/Code.gs").read_text(encoding="utf-8")
