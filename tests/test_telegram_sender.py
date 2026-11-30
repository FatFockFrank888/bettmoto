"""Offline-tester för src/notifications/telegram_sender.py (FAS: interface/overlay, "Ta spelet").
Inga riktiga nätverksanrop - allt injiceras."""
from __future__ import annotations

from src.agents.decision_engine import DecisionResult
from src.notifications.telegram_sender import (
    TakeRequest, _take_callback_data, answer_callback_query, poll_callback_queries,
    send_confirmation, send_suggestion,
)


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


def _update(update_id, chat_id="123", data="nba:m1|h2h|A", cq_id="cq1"):
    return {"update_id": update_id, "callback_query": {"id": cq_id, "from": {"id": chat_id}, "data": data}}


def test_poll_callback_queries_parses_valid_take_press():
    fetch = lambda url: {"ok": True, "result": [_update(5)]}
    reqs, offset = poll_callback_queries("TOK", "123", fetch=fetch)
    assert offset == 5
    assert reqs == [TakeRequest(sport="nba", match_id="m1", market="h2h", selection="A", callback_query_id="cq1")]


def test_poll_callback_queries_sends_correct_offset_param():
    urls = []

    def fetch(url):
        urls.append(url)
        return {"ok": True, "result": []}

    poll_callback_queries("TOK", "123", offset=42, fetch=fetch)
    assert "offset=43" in urls[0]   # Telegrams getUpdates: nästa gång = förra update_id + 1


def test_poll_callback_queries_ignores_other_chat_ids():
    """Skydd mot missbruk - samma princip som Code.gs:s TELEGRAM_CHAT_ID-koll."""
    fetch = lambda url: {"ok": True, "result": [_update(5, chat_id="999")]}
    reqs, offset = poll_callback_queries("TOK", "123", fetch=fetch)
    assert reqs == [] and offset == 5   # offset avancerar ändå - undviker att fastna på samma update


def test_poll_callback_queries_ignores_non_callback_updates_and_bad_data():
    fetch = lambda url: {"ok": True, "result": [
        {"update_id": 1, "message": {"text": "hej"}},            # inget callback_query alls
        {"update_id": 2, "callback_query": {"id": "x", "from": {"id": "123"}, "data": "ingen-kolon-har"}},
    ]}
    reqs, offset = poll_callback_queries("TOK", "123", fetch=fetch)
    assert reqs == [] and offset == 2


def test_poll_callback_queries_no_updates_gives_none_offset():
    reqs, offset = poll_callback_queries("TOK", "123", fetch=lambda u: {"ok": True, "result": []})
    assert reqs == [] and offset is None


def test_poll_callback_queries_tolerates_unreachable_telegram():
    reqs, offset = poll_callback_queries("TOK", "123", fetch=lambda u: None)
    assert reqs == [] and offset is None


def test_answer_callback_query_posts_expected_payload():
    calls = []
    post = lambda url, payload: calls.append(payload) or {"ok": True}
    assert answer_callback_query("TOK", "cq1", "Taget!", post=post) is True
    assert calls[0] == {"callback_query_id": "cq1", "text": "Taget!"}
