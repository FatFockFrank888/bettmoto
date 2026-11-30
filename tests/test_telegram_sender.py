"""Offline-tester för src/notifications/telegram_sender.py (FAS: interface/overlay, "Ta spelet").
Inga riktiga nätverksanrop - allt injiceras."""
from __future__ import annotations

from src.agents.decision_engine import DecisionResult
from src.notifications.telegram_sender import _take_callback_data, send_confirmation, send_suggestion


def _decision(**overrides) -> DecisionResult:
    base = dict(match_id="m1", sport="nba", match_name="A v B", market="h2h", selection="A",
               odds=1.80, no_vig_prob=0.55, model_prob=0.6, edge_pct=5.0, stake_sek=150.0, stealth_status="PASS")
    base.update(overrides)
    return DecisionResult(**base)


def test_send_suggestion_includes_take_button_with_correct_callback_data():
    calls = []
    post = lambda url, payload: calls.append(payload) or {"ok": True}
    assert send_suggestion("TOK", "123", _decision(), post=post) is True
    assert calls[0]["chat_id"] == "123"
    btn = calls[0]["reply_markup"]["inline_keyboard"][0][0]
    assert btn["callback_data"] == "nba:m1|h2h|A"


def test_send_suggestion_posts_to_correct_telegram_url():
    urls = []
    post = lambda url, payload: urls.append(url) or {"ok": True}
    send_suggestion("TOK123", "123", _decision(), post=post)
    assert urls == ["https://api.telegram.org/botTOK123/sendMessage"]


def test_send_suggestion_omits_button_when_callback_data_too_long():
    """Telegram tillåter max 64 bytes i callback_data - ett för långt lagnamn ska ge ett
    meddelande UTAN knapp, aldrig en knapp som pekar på en avkapad/felaktig rad."""
    long_name = "A" * 70
    calls = []
    post = lambda url, payload: calls.append(payload) or {"ok": True}
    assert send_suggestion("TOK", "123", _decision(selection=long_name), post=post) is True
    assert "reply_markup" not in calls[0]


def test_send_suggestion_returns_false_on_post_failure():
    assert send_suggestion("TOK", "123", _decision(), post=lambda u, p: None) is False


def test_take_callback_data_format_and_length_guard():
    assert _take_callback_data("nba", "m1", "h2h", "Boston Celtics") == "nba:m1|h2h|Boston Celtics"
    assert _take_callback_data("nba", "m1", "h2h", "X" * 70) is None


def test_send_confirmation_posts_expected_text():
    calls = []
    post = lambda url, payload: calls.append(payload) or {"ok": True}
    assert send_confirmation("TOK", "123", "A v B", "A", 150.0, post=post) is True
    assert "A v B" in calls[0]["text"] and "150" in calls[0]["text"]
