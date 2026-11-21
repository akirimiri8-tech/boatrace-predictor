"""自前のオッズ配信APIから単勝・複勝オッズを読む(OddsClientの代わり)。

2026-11-20: GitHub Actionsをやめ、オッズ配信APIと同じサーバーで毎日の予想を動かすことにした。
単勝・複勝もブラウザ(Playwright)で取りに行かず、配信APIの記録を読む。
接続先と合言葉は環境変数 ODDS_FEED_URL / ODDS_FEED_TOKEN で渡す(コードやリポジトリには置かない)。

配信側は締切の12・7・2・1分前に記録するが、単勝・複勝は締切1分前の記録だけを使う。
2026-11-21: 単勝・複勝は売れる量が少なく、12・7・2分前は数枚の投票で大きく動く
(未発売の艇は0.0倍、同じ枚数の艇は同じ倍率が並ぶ)。読み取りの誤りではなく元の数字が
そうなっているが、参考の期待値やケリー計算に使うと異常値になるため使わない。
1分前の記録でも0.0倍が1艇でもあれば、まだ売れ始めとみなして丸ごと捨てる。
無ければ空を返す(待たない。メインの見回りを止めないため)。
"""

import os
from datetime import date
from typing import Any

import httpx

_FEED_URL_ENV = "ODDS_FEED_URL"
_FEED_TOKEN_ENV = "ODDS_FEED_TOKEN"
WIN_PLACE_TIMING = "m1"


def feed_configured() -> bool:
    return bool(os.environ.get(_FEED_URL_ENV) and os.environ.get(_FEED_TOKEN_ENV))


def pick_win_place(
    snapshots: list[dict[str, Any]],
) -> tuple[dict[int, float], dict[int, tuple[float, float]]]:
    """締切1分前の記録から単勝・複勝を取り出す。無い・0.0倍を含む場合は空。"""
    snap = next((s for s in snapshots if s.get("timing") == WIN_PLACE_TIMING), None)
    if snap is None or not snap.get("win"):
        return {}, {}
    raw = snap["win"]
    if any(v is None or float(v) <= 0.0 for v in raw.values()):
        return {}, {}
    win = {int(k): float(v) for k, v in raw.items()}
    place: dict[int, tuple[float, float]] = {}
    for k, v in (snap.get("place") or {}).items():
        if v and len(v) == 2 and None not in v and min(v) > 0.0:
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
        """締切1分前の単勝・複勝。minutes_beforeは互換のためだけに受け取り、1以外なら空を返す。"""
        if minutes_before is not None and minutes_before != 1:
            return {}, {}
        params: dict[str, Any] = {
            "date": f"{target_date:%Y%m%d}",
            "venue": stadium_number,
            "race": race_number,
            "timing": WIN_PLACE_TIMING,
        }
        resp = self._client.get(self._base + "/v1/odds", params=params)
        resp.raise_for_status()
        return pick_win_place(resp.json()["snapshots"])
