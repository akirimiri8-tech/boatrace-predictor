from datetime import datetime, timedelta, timezone

from boatrace_predictor.data.feed_odds_client import pick_win_place

_NOW = datetime(2026, 11, 20, 19, 24, 30, tzinfo=timezone(timedelta(hours=9)))


def _snap(timing: str, at: str, win: dict, place: dict | None = None) -> dict:
    return {"timing": timing, "recorded_at": at, "win": win, "place": place or {}, "exacta": {}}


def test_picks_requested_time_point_with_int_boats() -> None:
    snaps = [
        _snap("m12", "2026-11-20T19:12:10+09:00", {"1": 2.0, "2": 5.0}),
        _snap(
            "m7",
            "2026-11-20T19:17:10+09:00",
            {"1": 1.8, "2": 5.5},
            {"1": [1.0, 1.2], "3": [0.0, 0.0]},
        ),
    ]
    win, place = pick_win_place(snaps, _NOW, 7)
    assert win == {1: 1.8, 2: 5.5}
    assert place == {1: (1.0, 1.2), 3: (0.0, 0.0)}
    assert pick_win_place(snaps, _NOW, 12)[0] == {1: 2.0, 2: 5.0}


def test_missing_time_point_is_empty() -> None:
    snaps = [_snap("m7", "2026-11-20T19:17:10+09:00", {"1": 1.8})]
    assert pick_win_place(snaps, _NOW, 2) == ({}, {})


def test_without_time_point_uses_recent_record_only() -> None:
    recent = [_snap("m7", "2026-11-20T19:22:00+09:00", {"1": 1.8})]
    old = [_snap("m12", "2026-11-20T19:12:00+09:00", {"1": 2.0})]
    assert pick_win_place(recent + old, _NOW, None)[0] == {1: 1.8}
    assert pick_win_place(old, _NOW, None) == ({}, {})
