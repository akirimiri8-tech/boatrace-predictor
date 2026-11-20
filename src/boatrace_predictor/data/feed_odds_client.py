"""自前のオッズ配信APIから単勝・複勝オッズを読む(OddsClientの代わり)。

2026-11-20: GitHub Actionsをやめ、オッズ配信APIと同じサーバーで毎日の予想を動かすことにした。
単勝・複勝もブラウザ(Playwright)で取りに行かず、配信APIの記録を読む。
接続先と合言葉は環境変数 ODDS_FEED_URL / ODDS_FEED_TOKEN で渡す(コードやリポジトリには置かない)。

配信側は締切の12・7・2・1分前に記録する。時点を指定すればその記録を、指定しなければ
直近(5分以内)の記録を返す。無ければ空を返す(待たない。メインの見回りを止めないため)。
"""

import os
from datetime import date, datetime, timedelta, timezone
from typing import Any

import httpx

_FEED_URL_ENV = "ODDS_FEED_URL"
_FEED_TOKEN_ENV = "ODDS_FEED_TOKEN"
_MAX_AGE_SECONDS = 300.0
_JST = timezone(timedelta(hours=9))


def feed_configured() -> bool:
    return bool(os.environ.get(_FEED_URL_ENV) and os.environ.get(_FEED_TOKEN_ENV))


def pick_win_place(
    snapshots: list[dict[str, Any]], now: datetime, minutes_before: int | None
) -> tuple[dict[int, float], dict[int, tuple[float, float]]]:
    best: tuple[datetime, dict[str, Any]] | None = None
    for snap in snapshots:
        captured = datetime.fromisoformat(snap["recorded_at"])
        if minutes_before is not None:
            if snap.get("timing") != f"m{minutes_before}":
                continue
        elif (now - captured).total_seconds() > _MAX_AGE_SECONDS:
            continue
        if not snap.get("win"):
            continue
        if best is None or captured > best[0]:
            best = (captured, snap)
    if best is None:
        return {}, {}
    win = {int(k): float(v) for k, v in best[1]["win"].items() if v is not None}
    place: dict[int, tuple[float, float]] = {}
    for k, v in (best[1].get("place") or {}).items():
        if v and len(v) == 2 and None not in v:
            place[int(k)] = (float(v[0]), float(v[1]))
    return win, place


class FeedOddsClient:
    """OddsClientと同じ使い方(with / fetch_odds)ができる、配信API版の単勝・複勝クライアント。"""

    def __init__(self) -> None:
        self._base = os.environ[_FEED_URL_ENV].rstrip("/")
        self._client = httpx.Client(
            headers={"Authorization": f"Bearer {os.environ[_FEED_TOKEN_ENV]}"}, timeout=10
        )

    def __enter__(self) -> "FeedOddsClient":
        return self

    def __exit__(self, *exc: object) -> None:
        self._client.close()

    def fetch_odds(
        self,
        stadium_number: int,
        target_date: date,
        race_number: int,
        minutes_before: int | None = None,
    ) -> tuple[dict[int, float], dict[int, tuple[float, float]]]:
        params: dict[str, Any] = {
            "date": f"{target_date:%Y%m%d}",
            "venue": stadium_number,
            "race": race_number,
        }
        if minutes_before is not None:
            params["timing"] = f"m{minutes_before}"
        resp = self._client.get(self._base + "/v1/odds", params=params)
        resp.raise_for_status()
        return pick_win_place(resp.json()["snapshots"], datetime.now(_JST), minutes_before)
