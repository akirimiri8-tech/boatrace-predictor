from datetime import date
from unittest.mock import MagicMock

from boatrace_predictor.data.feed_odds_client import FeedOddsClient, pick_win_place


def _snap(timing: str, win: dict, place: dict | None = None) -> dict:
    return {
        "timing": timing,
        "recorded_at": "2026-11-21T12:57:19+09:00",
        "win": win,
        "place": place or {},
        "exacta": {},
    }


_M1_WIN = {"1": 1.4, "2": 9.5, "3": 4.0, "4": 7.1, "5": 28.5, "6": 9.5}


def test_uses_only_the_one_minute_record_with_int_boats() -> None:
    snaps = [
        _snap("m7", {"1": 6.7, "2": 6.7, "3": 1.1, "4": 0.0, "5": 0.0, "6": 6.7}),
        _snap("m1", _M1_WIN, {"1": [1.0, 1.0], "2": [3.0, 5.6]}),
    ]
    win, place = pick_win_place(snaps)
    assert win == {1: 1.4, 2: 9.5, 3: 4.0, 4: 7.1, 5: 28.5, 6: 9.5}
    assert place == {1: (1.0, 1.0), 2: (3.0, 5.6)}


def test_earlier_records_alone_give_nothing() -> None:
    snaps = [_snap("m12", {"1": 2.2}), _snap("m7", {"1": 6.7}), _snap("m2", {"1": 4.8})]
    assert pick_win_place(snaps) == ({}, {})


def test_one_minute_record_with_unsold_boat_is_discarded() -> None:
    snaps = [_snap("m1", {**_M1_WIN, "5": 0.0})]
    assert pick_win_place(snaps) == ({}, {})


def test_unsold_place_entries_are_dropped() -> None:
    snaps = [_snap("m1", _M1_WIN, {"1": [1.0, 1.2], "3": [0.0, 0.0]})]
    assert pick_win_place(snaps)[1] == {1: (1.0, 1.2)}


def test_client_asks_for_one_minute_and_skips_other_time_points(monkeypatch) -> None:
    monkeypatch.setenv("ODDS_FEED_URL", "http://feed.test")
    monkeypatch.setenv("ODDS_FEED_TOKEN", "t")
    client = FeedOddsClient()
    resp = MagicMock()
    resp.json.return_value = {"snapshots": [_snap("m1", _M1_WIN)]}
    client._client = MagicMock()
    client._client.get.return_value = resp

    assert client.fetch_odds(13, date(2026, 11, 21), 6, minutes_before=7) == ({}, {})
    client._client.get.assert_not_called()

    win, _ = client.fetch_odds(13, date(2026, 11, 21), 6)
    assert win[1] == 1.4
    assert client._client.get.call_args.kwargs["params"]["timing"] == "m1"
