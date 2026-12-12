"""tennis-data <-> Sackmann name keys (used by the tennis market backtest to join odds to matches)."""
from src.data_fetchers.tennis_odds import sackmann_keys, td_key


def test_td_key_handles_hyphen_prefix_and_double_initial():
    assert td_key("Auger-Aliassime F.") in sackmann_keys("Felix Auger Aliassime")
    assert td_key("De Minaur A.") in sackmann_keys("Alex De Minaur")
    assert td_key("Wolf J.J.") in sackmann_keys("Jeffrey John Wolf")


def test_td_key_rejects_names_without_initial():
    assert td_key("Nadal") is None
    assert td_key("") is None


def test_sackmann_keys_single_token_is_empty():
    assert sackmann_keys("Madonna") == set()
