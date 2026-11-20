"""DB上のレースデータを1艇1行のテーブル(pandas DataFrame)に変換する。

同一レース内の6艇を横断した相対特徴量(展示タイム順位など)も含めて、
予想モデル・バックテストの両方から使えるデータセットを作る。

着順(racer_place_number)は 1〜6 が正常着順、それ以外(None やフライング/転覆/
エンジン故障などの番号)は異常着順として扱う。異常着順は is_win/is_top2/is_top3を
すべて0にし、is_abnormal_finish で区別できるようにしている。
"""

import json
from datetime import datetime, timedelta

import pandas as pd
from sqlmodel import Session, select

from boatrace_predictor.config import STADIUM_WATER_TYPE
from boatrace_predictor.persistence.models import (
    Payout,
    PreviewEntry,
    PreviewWeather,
    Race,
    RacerEntry,
    RaceWeather,
    ResultEntry,
    TideDaily,
)

_NORMAL_PLACES = {1, 2, 3, 4, 5, 6}
_MEET_WINDOW_DAYS = 7  # 開催の境界を直接は持っていないので「同会場・直近7日以内」で近似


def _meet_trend_avg_place(
    session: Session, racer_number: int | None, stadium_number: int, before_date: str
) -> float | None:
    """今節(直近7日以内・同会場)の平均着順。値が小さいほど今節好調。"""
    if racer_number is None:
        return None
    cutoff = (
        datetime.strptime(before_date, "%Y-%m-%d") - timedelta(days=_MEET_WINDOW_DAYS)
    ).strftime("%Y-%m-%d")
    rows = session.exec(
        select(ResultEntry.racer_place_number)
        .join(Race, ResultEntry.race_id == Race.id)
        .where(
            ResultEntry.racer_number == racer_number,
            Race.stadium_number == stadium_number,
            Race.date >= cutoff,
            Race.date < before_date,
        )
    ).all()
    places = [p for p in rows if p in _NORMAL_PLACES]
    if not places:
        return None
    return sum(places) / len(places)


def _parse_hhmm_minutes(t: str) -> int:
    h, m = t.split(":")
    return int(h) * 60 + int(m)


def _tide_level_at(curve: list[dict], minutes: float) -> float | None:
    """潮位カーブ(20分間隔)から線形補間で任意時刻の潮位(cm)を求める。"""
    if not curve:
        return None
    points = sorted((_parse_hhmm_minutes(p["time"]), p["cm"]) for p in curve)
    if minutes <= points[0][0]:
        return points[0][1]
    if minutes >= points[-1][0]:
        return points[-1][1]
    for (t0, v0), (t1, v1) in zip(points, points[1:]):
        if t0 <= minutes <= t1:
            frac = (minutes - t0) / (t1 - t0)
            return v0 + frac * (v1 - v0)
    return None


def _tide_trend_at(curve: list[dict], minutes: float, window_minutes: float = 60) -> float | None:
    """潮位の変化率(cm/時)。プラスなら上げ潮、マイナスなら下げ潮で、流れの強さの目安になる。"""
    before = _tide_level_at(curve, minutes - window_minutes / 2)
    after = _tide_level_at(curve, minutes + window_minutes / 2)
    if before is None or after is None:
        return None
    return (after - before) / (window_minutes / 60)


def _win_payouts_by_boat(session: Session, race_id: int) -> dict[int, int]:
    rows = session.exec(
        select(Payout).where(Payout.race_id == race_id, Payout.bet_type == "win")
    ).all()
    result: dict[int, int] = {}
    for row in rows:
        try:
            boat = int(row.combination)
        except ValueError:
            continue
        result[boat] = row.amount
    return result


def build_race_features(session: Session, race_id: int) -> pd.DataFrame:
    """1レース分を6行(艇ごと)のDataFrameにする。preview/resultが無ければその列はNaN。"""
    race = session.get(Race, race_id)
    if race is None:
        raise ValueError(f"race_id={race_id} が見つかりません")

    racer_entries = {
        e.racer_boat_number: e
        for e in session.exec(
            select(RacerEntry).where(RacerEntry.race_id == race_id)
        ).all()
    }
    preview_weather = session.exec(
        select(PreviewWeather).where(PreviewWeather.race_id == race_id)
    ).first()
    preview_entries = {
        e.racer_boat_number: e
        for e in session.exec(
            select(PreviewEntry).where(PreviewEntry.race_id == race_id)
        ).all()
    }
    result_weather = session.exec(
        select(RaceWeather).where(RaceWeather.race_id == race_id)
    ).first()
    result_entries = {
        e.racer_boat_number: e
        for e in session.exec(
            select(ResultEntry).where(ResultEntry.race_id == race_id)
        ).all()
    }
    win_payouts = _win_payouts_by_boat(session, race_id)

    tide_daily = session.exec(
        select(TideDaily).where(
            TideDaily.date == race.date, TideDaily.stadium_number == race.stadium_number
        )
    ).first()
    tide_level_cm = None
    tide_trend_cm_per_hour = None
    tide_name = tide_daily.tide_name if tide_daily else None
    moon_age = tide_daily.moon_age if tide_daily else None
    if tide_daily and race.closed_at:
        curve = json.loads(tide_daily.curve_json)
        closed_at = datetime.strptime(race.closed_at, "%Y-%m-%d %H:%M:%S")
        minutes = closed_at.hour * 60 + closed_at.minute
        tide_level_cm = _tide_level_at(curve, minutes)
        tide_trend_cm_per_hour = _tide_trend_at(curve, minutes)

    # 展示タイム・展示ST・全国勝率は艇間の相対順位が効くので先に集計しておく
    exhibition_times = {
        b: e.exhibition_time
        for b, e in preview_entries.items()
        if e.exhibition_time is not None
    }
    exhibition_ranks = _rank(exhibition_times, ascending=True)  # 速いほど1位

    # 引き波補正: 1コースの引き波を受ける2〜6コースの展示タイムは遅く出やすいので、
    # 1コース艇との差分にして「引き波を差し引いてもなお速い/遅いか」を見る
    course1_boat = next(
        (b for b, e in preview_entries.items() if e.course_number == 1), None
    )
    course1_exhibition_time = (
        exhibition_times.get(course1_boat) if course1_boat is not None else None
    )

    preview_starts = {
        b: e.start_timing for b, e in preview_entries.items() if e.start_timing is not None
    }
    preview_start_ranks = _rank(preview_starts, ascending=True)  # 早い(小さい)ほど1位

    rows = []
    for boat_number in range(1, 7):
        racer = racer_entries.get(boat_number)
        preview_entry = preview_entries.get(boat_number)
        result_entry = result_entries.get(boat_number)

        place = result_entry.racer_place_number if result_entry else None
        is_normal = place in _NORMAL_PLACES

        rows.append(
            {
                "race_id": race_id,
                "date": race.date,
                "stadium_number": race.stadium_number,
                "water_type": STADIUM_WATER_TYPE.get(race.stadium_number),
                "race_number": race.number,
                "racer_boat_number": boat_number,
                "course_number": (
                    preview_entry.course_number if preview_entry else boat_number
                ),
                "racer_number": racer.racer_number if racer else None,
                "racer_name": racer.racer_name if racer else None,
                "class_number": racer.racer_class_number if racer else None,
                "age": racer.racer_age if racer else None,
                "weight": racer.racer_weight if racer else None,
                "flying_count": racer.racer_flying_count if racer else None,
                "late_count": racer.racer_late_count if racer else None,
                "average_start_timing": (
                    racer.racer_average_start_timing if racer else None
                ),
                "national_win_rate": (
                    racer.racer_national_top_1_percent if racer else None
                ),
                "national_top2_rate": (
                    racer.racer_national_top_2_percent if racer else None
                ),
                "national_top3_rate": (
                    racer.racer_national_top_3_percent if racer else None
                ),
                "local_win_rate": racer.racer_local_top_1_percent if racer else None,
                "local_top2_rate": racer.racer_local_top_2_percent if racer else None,
                "local_top3_rate": racer.racer_local_top_3_percent if racer else None,
                "motor_top2_rate": (
                    racer.racer_assigned_motor_top_2_percent if racer else None
                ),
                "motor_top3_rate": (
                    racer.racer_assigned_motor_top_3_percent if racer else None
                ),
                "boat_top2_rate": (
                    racer.racer_assigned_boat_top_2_percent if racer else None
                ),
                "boat_top3_rate": (
                    racer.racer_assigned_boat_top_3_percent if racer else None
                ),
                # 直前情報(preview): レース前の実測値
                "exhibition_time": (
                    preview_entry.exhibition_time if preview_entry else None
                ),
                "exhibition_time_rank": exhibition_ranks.get(boat_number),
                "wake_adjusted_exhibition_time": (
                    exhibition_times[boat_number] - course1_exhibition_time
                    if boat_number in exhibition_times and course1_exhibition_time is not None
                    else None
                ),
                "meet_trend_avg_place": _meet_trend_avg_place(
                    session, racer.racer_number if racer else None, race.stadium_number, race.date
                ),
                "preview_start_timing": (
                    preview_entry.start_timing if preview_entry else None
                ),
                "preview_start_timing_rank": preview_start_ranks.get(boat_number),
                "tilt_adjustment": (
                    preview_entry.tilt_adjustment if preview_entry else None
                ),
                "weight_adjustment": (
                    preview_entry.weight_adjustment if preview_entry else None
                ),
                "wind_speed": preview_weather.wind_speed if preview_weather else None,
                "wind_direction_number": (
                    preview_weather.wind_direction_number if preview_weather else None
                ),
                "wave_height": preview_weather.wave_height if preview_weather else None,
                "weather_number": (
                    preview_weather.weather_number if preview_weather else None
                ),
                "air_temperature": (
                    preview_weather.air_temperature if preview_weather else None
                ),
                "water_temperature": (
                    preview_weather.water_temperature if preview_weather else None
                ),
                # 潮汐(天文推算値、レース発走時刻に線形補間)
                "tide_level_cm": tide_level_cm,
                "tide_trend_cm_per_hour": tide_trend_cm_per_hour,
                "tide_name": tide_name,
                "moon_age": moon_age,
                # 結果(target)
                "place_number": place,
                "is_normal_finish": is_normal,
                "is_win": bool(is_normal and place == 1),
                "is_top2": bool(is_normal and place is not None and place <= 2),
                "is_top3": bool(is_normal and place is not None and place <= 3),
                "win_payout": win_payouts.get(boat_number),
                # 参考: 結果側の気象実測値(バックテスト専用、直前情報とはズレうる)
                "result_wind_speed": result_weather.wind_speed if result_weather else None,
                "result_wave_height": result_weather.wave_height if result_weather else None,
            }
        )

    return _add_race_relative_features(pd.DataFrame(rows))


def _add_race_relative_features(df: pd.DataFrame) -> pd.DataFrame:
    """同じレースの他の5艇と比べた相対的な強さ。2026-11-05追加: モデルは枠(コース)の影響が
    大きく、1号艇がB級で他にA1がいるレースでも1号艇を買いかぶっていた(予想41.6% vs 実際
    35.6%)。2023-24で学習・2025-26で検証した結果、相対特徴の追加でlogloss 0.3300→0.3259、
    本命の的中率55.5%→56.2%、この条件の買いかぶりは6.0→2.6ポイントに縮んだ(回収率は不変)。"""
    nat = df["national_win_rate"].astype(float)
    n = len(df)
    df["national_win_rate_rank"] = nat.rank(ascending=False, method="min")
    others_max = [nat.drop(i).max() for i in df.index]
    df["national_win_rate_gap_to_best_other"] = nat.values - pd.Series(others_max, index=df.index)
    df["national_win_rate_vs_mean_others"] = nat - (nat.sum() - nat) / max(n - 1, 1)
    is_a1 = (df["class_number"] == 1).astype(int)
    df["n_a1_others"] = is_a1.sum() - is_a1
    df["motor_top2_rate_rank"] = df["motor_top2_rate"].astype(float).rank(ascending=False, method="min")
    return df


def _rank(values: dict[int, float], ascending: bool) -> dict[int, int]:
    if not values:
        return {}
    ordered = sorted(values.items(), key=lambda kv: kv[1], reverse=not ascending)
    return {boat: i + 1 for i, (boat, _) in enumerate(ordered)}


def build_dataset(
    session: Session,
    stadium_numbers: list[int] | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
    require_result: bool = True,
) -> pd.DataFrame:
    """条件に合うレースをまとめてfeature DataFrameにする(全レース分を縦に結合)。"""
    query = select(Race.id)
    if stadium_numbers is not None:
        query = query.where(Race.stadium_number.in_(stadium_numbers))
    if date_from is not None:
        query = query.where(Race.date >= date_from)
    if date_to is not None:
        query = query.where(Race.date <= date_to)

    race_ids = session.exec(query).all()
    frames = []
    # 2026-11-20: 全レース分のORMオブジェクトがセッションに溜まり、メモリを3GB以上使っていた
    # (メモリ1GBのサーバーではスワップで何時間も終わらなかった)。読み込み専用の別セッションで回し、
    # 一定件数ごとに手放す。作る特徴量は変わらない。
    with Session(session.get_bind()) as reader:
        for i, race_id in enumerate(race_ids):
            df = build_race_features(reader, race_id)
            if not (require_result and df["place_number"].isna().all()):
                frames.append(df)
            if i % 500 == 499:
                reader.expunge_all()

    if not frames:
        return pd.DataFrame()
    return pd.concat(frames, ignore_index=True)


# 2026-11-20: サーバー(メモリ1GBの小さなVM)で毎日の予想を動かすため、
# 作った特徴量を保存して使い回す。1レースの特徴量は、そのレース自身のデータと、
# 同会場の直近7日(_MEET_WINDOW_DAYS)の結果だけで決まる。
# 結果の取り直しは直近3日分なので、直近 _RECENT_REBUILD_DAYS 日のレースだけ毎回作り直せば、
# 全部作り直した場合と同じ表になる。特徴量の作り方(このファイル)が変わったら保存分は捨てて作り直す。
_RECENT_REBUILD_DAYS = 14


def _features_version() -> str:
    import hashlib
    from pathlib import Path

    return hashlib.sha256(Path(__file__).read_bytes()).hexdigest()[:16]


def build_dataset_cached(
    session: Session,
    cache_path,
    stadium_numbers: list[int] | None = None,
    date_to: str | None = None,
) -> pd.DataFrame:
    """build_dataset(require_result=True)と同じ表を、保存済みの特徴量を使い回して作る。"""
    from pathlib import Path

    cache_path = Path(cache_path)
    version = _features_version()
    cached = pd.DataFrame()
    if cache_path.exists():
        try:
            saved = pd.read_pickle(cache_path)
            if saved.attrs.get("features_version") == version:
                cached = saved
        except Exception:
            cached = pd.DataFrame()

    # 並び順を元の build_dataset と同じにするため、同じ条件のクエリでレースIDの順番を取る
    query = select(Race.id)
    if stadium_numbers is not None:
        query = query.where(Race.stadium_number.in_(stadium_numbers))
    if date_to is not None:
        query = query.where(Race.date <= date_to)
    order = session.exec(query).all()
    dates = dict(session.exec(select(Race.id, Race.date)).all())
    races = [(rid, dates[rid]) for rid in order]

    end = date_to or max((d for _, d in races), default="9999-12-31")
    rebuild_from = (
        datetime.strptime(end, "%Y-%m-%d") - timedelta(days=_RECENT_REBUILD_DAYS)
    ).strftime("%Y-%m-%d")
    wanted = {rid for rid, _ in races}
    if not cached.empty:
        keep = cached["race_id"].isin(wanted) & (cached["date"] < rebuild_from)
        cached = cached[keep]
    have = set(cached["race_id"].unique()) if not cached.empty else set()

    frames = [cached] if not cached.empty else []
    with Session(session.get_bind()) as reader:
        for i, (race_id, _) in enumerate(races):
            if race_id in have:
                continue
            df = build_race_features(reader, race_id)
            if not df["place_number"].isna().all():
                frames.append(df)
            if i % 500 == 499:
                reader.expunge_all()
    if not frames:
        return pd.DataFrame()
    out = pd.concat(frames, ignore_index=True)
    # 元の build_dataset と同じ並び(クエリが返したレースの順。レース内の艇の並びは作ったときのまま)
    pos = {rid: i for i, (rid, _) in enumerate(races)}
    out = (
        out.assign(_pos=out["race_id"].map(pos))
        .sort_values("_pos", kind="stable")
        .drop(columns="_pos")
        .reset_index(drop=True)
    )

    to_save = out[out["date"] < rebuild_from].copy()
    to_save.attrs["features_version"] = version
    tmp = cache_path.with_suffix(".tmp")
    to_save.to_pickle(tmp)
    tmp.replace(cache_path)
    return out
