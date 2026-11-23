"""当日(または指定日)の出走表・直前情報を取得し、モデルで予想してDBにログ保存する。

実際の舟券は買わない(ペーパー予想運用、CLAUDE.mdフェーズ5)。予想対象日より
前の結果データだけでモデルを学習するので、未来のデータを混ぜていない。
翌日以降に scripts/daily_report.py で結果と突き合わせて精度を確認する。

2026-08-22: 公式サイトのオッズページをPlaywrightで取得し、期待値(予想確率×オッズ)
を計算してログに残すようにした。ただし4〜6号艇の高確率帯でモデルが過大評価する
傾向が判明したため「観察のみ」モード: [参考・未検証]として表示するだけで、
行動の判断材料としては使わない(EV_THRESHOLD付近のコメント参照)。
オッズ取得は公式サイトへの直接アクセスなので、失敗しても予想自体は止めない
(--skip-oddsで無効化もできる)。

2026-09-15: 上記のキャリブレーションのズレをfeatures/calibration.pyのコース別
isotonic回帰で補正するようにした(学習には使っていない検証用データで効果確認済み、
コース4は予測28.4%→補正後21.2% vs 実際21.2%と一致)。ただしこれはオフラインの
検証で、実際の本番オッズ×補正後確率の組み合わせではまだ検証していないため、
引き続き「観察のみ」モードは維持する。しばらく運用してEVシグナルの精度が
改善したか確認してから、行動材料として使うかどうか判断すること。

発走時刻(closed_at)を過ぎたレースはデフォルトでスキップする。直前情報は
API側で発走後にも更新されることがあり、発走済みレースに対して予想を作ると
「本当にレース前に分かっていた情報」ではなくなってしまうため
(2026-08-03、7Rの予想が再現できない問題が発生して判明)。
過去日を指定して研究目的で無理やり予想を作りたい場合は --allow-finished を使う。

同じ理由で、展示タイム・展示STがまだ公式に出ていないレースも予想を保存しない
(2026-09-03発覚: 本番ログの80.6%が展示タイム欠損のまま確定しており、これが
バックテストで確認した単勝的中率54〜58%を実運用が大きく下回っていた主因と
判明した)。データが揃うまで次回実行を待ち、それでも発走まで揃わなかった
レースは予想なしのまま残る(不完全な予想を残すより正直な状態)。

このスクリプトは1日1回ではなく、レース開催中は30分〜1時間おきに繰り返し
実行する運用を想定している(1回で全レース分の直前情報が揃うわけではないため)。
既に予想済みのレースは再度上書きされる(直前情報が更新され次第、最新の内容で
上書きする設計)。

2026-09-09: GitHub Actions移行後、外部からの起動頻度(schedule:)がGitHub側の
都合で数時間おきにしか実際には発火せず、「直前情報がまだ無い」→(次に実行される
頃には)「もう発走済み」という間を縫ってしまい、丸1日予想0件という日が発生した。
外部トリガーを増やす(cron-job.org等)以外の対処として、1回の実行内で
未確定レースが無くなるかタイムアウトするまで数分おきに内部リトライするように
した(_POLL_INTERVAL_SECONDS/_MAX_POLL_SECONDS)。

2026-09-11: 18分のポーリングでもまだカバー不足(1日通して数レースしか拾えない日が
あった)と判明。GitHub Actionsの無料枠は1ジョブ最大6時間動けるので、
_MAX_POLL_SECONDSを最大5時間台まで伸ばし、「朝に1回でも起動できれば、その1回の
実行だけでほぼ1日分をポーリングでカバーする」設計に変更した。scheduleの発火が
不安定でも、1日1〜2回捕まえられれば十分になる。GitHub Actions側のtimeout-minutes
もこれに合わせて延長する。

使い方:
    python scripts/daily_predict.py
    python scripts/daily_predict.py --date 2026-07-29 --allow-finished
"""

import argparse
import ctypes
import os
import pickle
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from loguru import logger
from playwright.sync_api import sync_playwright
from sqlmodel import Session

# Boatrace Open APIのclosed_at等はJST(タイムゾーン情報なしの文字列)で来る。
# ローカルWindows PC(JST設定)ではdatetime.now()がたまたま一致していたため
# 気づかなかったが、GitHub Actions移行(2026-09-04、Ubuntuランナー=UTC)後に
# 「発走済みでスキップ」が常に0件になる不具合として発覚(2026-09-09)。
# UTC 5:27の実行で closed_at 10:30 のレースを「まだ発走前」と誤判定していた
# (UTCの5:27をJSTのclosed_atとそのまま比較していたため、実際には9時間以上前に
# 発走済みだった)。実行環境のタイムゾーンに関係なく正しく比較できるよう、
# 「今」は常にJSTとして明示的に計算する。
_JST = ZoneInfo("Asia/Tokyo")


def _now_jst() -> datetime:
    return datetime.now(_JST).replace(tzinfo=None)


# 2026-09-11: 1回の実行が最大5時間40分粘るようになったが、GitHub Releaseへの
# DBアップロードはワークフロー側の最後のステップでしか行われないため、実行中は
# 進捗が全く外から見えず、350分のジョブタイムアウトで強制終了した場合はその日の
# 進捗が丸ごと失われるリスクがあった。ポーリングの各周回ごとにこの関数で
# 直接アップロードし、いつでも進捗を確認できる・失われないようにする。
# GitHub Actions上でのみ動く(GITHUB_ACTIONS環境変数で判定、ローカル実行では何もしない)。
def _upload_progress_in_ci(db_path: Path) -> None:
    if os.environ.get("GITHUB_ACTIONS") != "true":
        return
    repo = os.environ.get("GITHUB_REPOSITORY")
    if not repo:
        return
    try:
        # 2026-11-18: --clobberの直接アップロードは、途中で止まるとDBが消える(実際に起きた)。
        # 別名で上げきってから名前を付け替えるスクリプトを使う。途中で止まっても元のDBは残る。
        subprocess.run(
            ["bash", str(Path(__file__).resolve().parent / "upload_db.sh"), str(db_path), repo],
            check=True,
            capture_output=True,
            text=True,
            timeout=600,
        )
    except Exception as e:  # 進捗アップロードの失敗で本体の処理を止めない
        logger.warning(f"進捗アップロード失敗: {e}")


# 2026-09-01: タスクスケジューラのS4U化(ログイン無しでも起動できる)は解決したが、
# 別の問題として「実行の途中でPCがスリープして数時間止まる」ことが判明した
# (8/31、開始から4時間41分後にログが再開する形跡があった)。実行中はWindowsに
# 「システムをスリープさせないでほしい」と明示的にリクエストする(電源設定自体は
# 変更しない、このプロセスが動いている間だけの一時的な要求)。
_ES_CONTINUOUS = 0x80000000
_ES_SYSTEM_REQUIRED = 0x00000001


@contextmanager
def _prevent_sleep():
    try:
        ctypes.windll.kernel32.SetThreadExecutionState(_ES_CONTINUOUS | _ES_SYSTEM_REQUIRED)
    except (AttributeError, OSError):
        yield  # Windows以外(開発機がmac/linuxの場合など)では何もしない
        return
    try:
        yield
    finally:
        ctypes.windll.kernel32.SetThreadExecutionState(_ES_CONTINUOUS)


from boatrace_predictor.config import STADIUMS, settings
from boatrace_predictor.data.client import BoatraceOpenAPIClient
from boatrace_predictor.data.exacta_odds_client import fetch_exacta_odds
from boatrace_predictor.data.feed_odds_client import FeedOddsClient, feed_configured
from boatrace_predictor.data.odds_client import OddsClient
from boatrace_predictor.data.parts_exchange_client import PartsExchangeClient
from boatrace_predictor.features.blend_ev import blended_exacta_picks
from boatrace_predictor.features.calibration import apply_course_calibration, fit_course_calibration
from boatrace_predictor.features.dataset import build_dataset_cached, build_race_features
from boatrace_predictor.features.encodings import apply_course_encodings, fit_course_encodings
from boatrace_predictor.features.finish_pattern import fit_finish_pattern, rerank_with_pattern
from boatrace_predictor.models import ranking
from boatrace_predictor.models.scoring import (
    CATEGORICAL_FEATURES,
    NUMERIC_FEATURES,
    predict_win_probability,
    train,
)
from boatrace_predictor.persistence.db import (
    engine,
    init_db,
    save_exacta_odds_snapshot,
    save_kelly_log,
    save_live_picks,
    save_odds,
    save_odds_snapshot,
    save_parts_exchange,
    save_prediction,
    save_race,
)

# 2026-08-06: LightGBMランキングモデルに切り替え(単勝/複勝の回収率で
# ロジスティック回帰を上回るようになったため)。ロジスティック回帰は
# 比較用に引き続きログし続ける。PRIMARY_MODELの予想だけを標準出力に表示する。
PRIMARY_MODEL = "lightgbm_ranking"

# 期待値(予想確率×オッズ)がこの値以上なら「買いシグナル」として表示する。
# 1.0が理論上の損益分岐点。ただし4〜6号艇の高確率帯でモデルが過大評価する
# 傾向が確認されており(2026-08-22)、この値を超えても実際にプラスとは限らない。
# 「観察のみ」モード: 参考表示するだけで、行動の判断材料には使わないこと。
EV_THRESHOLD = 1.2

# 2026-09-09/11/15: 直前情報がまだ揃っていないレースを、揃うまでこのスクリプト内で
# 待ってリトライする際の間隔と上限時間。GitHub Actionsの無料枠は1ジョブ最大6時間
# 動けるため、5時間20分(セットアップ・DBアップロード分の余裕を見て)まで粘る。
# これにより、schedule:の発火が1日1回でも成功すれば、その1回でほぼ1日分の
# レースをカバーできる設計にした(2026-09-11、18分だと拾えるレースが少なすぎた)。
# 2026-09-15、対象会場を4→24に拡大した後は1パスが5〜9分かかるようになり、
# 340分だと最後のパスがtimeout-minutesの強制キャンセルに間に合わないことがあった
# ため320分に短縮(パス所要時間を見積もりに使う仕組みも別途追加)。
_POLL_INTERVAL_SECONDS = 180
_MAX_POLL_SECONDS = 320 * 60


# 2026-11-04: KellyLog(予想確定時点のオッズ)は締切の中央値約4分前の値で、実際に買う時の
# 確定オッズより甘い可能性がある。予想済みレースの締切約2分前にオッズだけ取り直し、
# 別テーブル(KellyLogFinal)に同じ計算で記録して、より現実的な回収率を確認する。
_FINAL_ODDS_WINDOW_SECONDS = 130
_FINAL_ODDS_MIN_SECONDS = 5


def _kelly_entries(win_prob: dict, win_odds: dict) -> dict:
    """{艇番: (確率, オッズ, ケリー係数)}。オッズ0.0/1.0倍は締切直前でない時の
    プレースホルダー値なので除外する。"""
    entries = {}
    for boat, odds in win_odds.items():
        if odds <= 1.0:
            continue
        p = win_prob.get(boat)
        if p is None:
            continue
        entries[boat] = (p, odds, p - (1 - p) / (odds - 1))
    return entries


def _sweep_final_odds(session, odds_client, target_date, pending: dict, final_done: set) -> None:
    """締切約2分前のレースのオッズを取り直してKellyLogFinalに保存する(失敗しても本体は止めない)。"""
    if odds_client is None or not pending or _FEED_WIN_ONE_MIN_ONLY.is_set():
        return
    now = _now_jst()
    for race_id, info in pending.items():
        if race_id in final_done:
            continue
        remaining = (info["closed_at"] - now).total_seconds()
        if remaining <= _FINAL_ODDS_MIN_SECONDS:
            final_done.add(race_id)  # 間に合わなかった(記録なし)
            continue
        if remaining > _FINAL_ODDS_WINDOW_SECONDS:
            continue
        final_done.add(race_id)
        try:
            win_odds, _ = odds_client.fetch_odds(info["stadium"], target_date, info["number"])
        except Exception as e:
            logger.warning(f"  最終オッズ取得失敗(race_id={race_id}): {e}")
            continue
        entries = _kelly_entries(info["probs"], win_odds)
        if entries:
            save_kelly_log(
                session, race_id, now.isoformat(timespec="seconds"), entries, final=True
            )
            session.commit()


# 2026-11-05: 締切12分前・7分前・2分前の単勝オッズを全レースで記録する(OddsSnapshot)。
# 直前の資金の動きに予測力があるかを後から検証するため(models.pyのOddsSnapshot参照)。
# 2026-11-09: 締切1分前(60秒)の2連単オッズも追加(買える最終時点に最も近い)。1分前は取得に
# 時間をかけられないので、静的HTMLの2連単だけ記録し(単勝のPlaywrightは省く)、窓も狭くする。
_SNAPSHOT_TARGETS_SECONDS = (720, 420, 120, 60)
_SNAPSHOT_WINDOWS = {720: 150, 420: 150, 120: 100, 60: 40}
_SNAPSHOT_EXACTA_ONLY = {60}
# race_id -> コース別補正済みの勝率(直近の予想)。1分前の判定(LivePick)で使う。
_LIVE_PROBS: dict[int, dict[int, float]] = {}


# 2026-11-11: 1分前の記録が約半分のレースで抜けた。原因は、メインスレッドが(1)レースごとの予想処理、
# (2)パスごとの進捗アップロード(DB 200MB超で最大120秒)でブロックされ、窓(40秒)の間に
# _sweep_snapshotsが回らなかったため。1分前だけは専用スレッドで、メインの処理と無関係に
# 締切62秒前〜5秒前に取りに行く(レースごとに別スレッドで取得し、DB書き込みはリトライ)。
_ONE_MIN_WORKER_ACTIVE = threading.Event()
# 2026-11-21: 配信APIを使うときは、単勝・複勝を締切1分前の記録だけで扱う(feed_odds_client.py参照)。
# 12・7・2分前の単勝は記録せず、ケリーの最終記録と1分前の単勝記録は1分前の専用スレッドで行う。
_FEED_WIN_ONE_MIN_ONLY = threading.Event()
_ONE_MIN_START_SECONDS = 62
_ONE_MIN_MIN_SECONDS = 5


def _fetch_and_save_one_minute(race_id: int, info: dict, target_date) -> None:
    from sqlalchemy.exc import OperationalError

    t0 = _now_jst()
    try:
        # 専用スレッドなので、配信側の記録を待ってもメインの見回りは止まらない
        exacta = fetch_exacta_odds(
            info["stadium"], str(target_date), info["number"], minutes_before=1, wait_seconds=30
        )
    except Exception as e:
        logger.warning(f"  1分前の2連単オッズ取得失敗(race_id={race_id}): {e}")
        return
    if not exacta:
        return
    left = (info["closed_at"] - _now_jst()).total_seconds()
    if left <= 0:
        return  # 取得中に締切を過ぎた(買えない時点のオッズは記録しない)
    stamp = t0.isoformat(timespec="seconds")
    for attempt in range(6):
        try:
            with Session(engine) as sess:
                save_exacta_odds_snapshot(sess, race_id, 1, stamp, exacta)
                sess.commit()
                if race_id in _LIVE_PROBS:
                    picks = blended_exacta_picks(_LIVE_PROBS[race_id], exacta, min_ev=1.1)
                    save_live_picks(sess, race_id, stamp, picks)
                    sess.commit()
            break
        except OperationalError as e:  # メインスレッドの書き込みと衝突(database is locked)
            logger.warning(f"  1分前の保存をリトライ({attempt + 1}/6, race_id={race_id}): {e}")
            time.sleep(1.5)
    else:
        return
    if _FEED_WIN_ONE_MIN_ONLY.is_set():
        _save_one_minute_win(race_id, info, target_date, stamp)


def _save_one_minute_win(race_id: int, info: dict, target_date, stamp: str) -> None:
    """配信APIの1分前の単勝を、単勝スナップショット(1分前)とケリーの最終記録に保存する。"""
    from sqlalchemy.exc import OperationalError

    try:
        with FeedOddsClient() as client:
            win_odds, _ = client.fetch_odds(info["stadium"], target_date, info["number"])
    except Exception as e:
        logger.warning(f"  1分前の単勝オッズ取得失敗(race_id={race_id}): {e}")
        return
    if not win_odds:
        return  # 1分前の記録が無い、または0.0倍を含む(売れ始め)ので使わない
    entries = _kelly_entries(_LIVE_PROBS.get(race_id, {}), win_odds)
    for attempt in range(6):
        try:
            with Session(engine) as sess:
                save_odds_snapshot(sess, race_id, 1, stamp, win_odds)
                if entries:
                    save_kelly_log(sess, race_id, stamp, entries, final=True)
                sess.commit()
            return
        except OperationalError as e:  # メインスレッドの書き込みと衝突(database is locked)
            logger.warning(f"  1分前の保存をリトライ({attempt + 1}/6, race_id={race_id}): {e}")
            time.sleep(1.5)


def _one_minute_worker(stop: threading.Event, snap_pending: dict, target_date) -> None:
    while not stop.is_set():
        try:
            items = list(snap_pending.items())
        except RuntimeError:  # メインスレッドが辞書を更新中
            stop.wait(0.5)
            continue
        now = _now_jst()
        for race_id, info in items:
            if 60 in info["done"]:
                continue
            remaining = (info["closed_at"] - now).total_seconds()
            if remaining > _ONE_MIN_START_SECONDS:
                continue
            info["done"].add(60)
            if remaining <= _ONE_MIN_MIN_SECONDS:
                continue  # 間に合わなかった
            threading.Thread(
                target=_fetch_and_save_one_minute, args=(race_id, info, target_date), daemon=True
            ).start()
        stop.wait(1.0)


def _sweep_snapshots(session, odds_client, target_date, snap_pending: dict) -> None:
    if odds_client is None or not snap_pending:
        return
    now = _now_jst()
    for race_id, info in snap_pending.items():
        remaining = (info["closed_at"] - now).total_seconds()
        for t in _SNAPSHOT_TARGETS_SECONDS:
            if t in info["done"]:
                continue
            if t == 60 and _ONE_MIN_WORKER_ACTIVE.is_set():
                continue  # 1分前は専用スレッド(_one_minute_worker)が担当する
            if remaining <= t - _SNAPSHOT_WINDOWS[t]:
                info["done"].add(t)  # 間に合わなかった(記録なし)
                continue
            if remaining > t:
                continue
            info["done"].add(t)
            win_odds = None
            if t not in _SNAPSHOT_EXACTA_ONLY and not _FEED_WIN_ONE_MIN_ONLY.is_set():
                try:
                    win_odds, _ = odds_client.fetch_odds(
                        info["stadium"], target_date, info["number"], minutes_before=t // 60
                    )
                except Exception as e:
                    logger.warning(f"  オッズスナップショット取得失敗(race_id={race_id}, {t}s): {e}")
                    continue
            if win_odds:
                save_odds_snapshot(
                    session, race_id, t // 60, now.isoformat(timespec="seconds"), win_odds
                )
                session.commit()
            # 2連単(全30通り)も同じ時点で記録する。静的HTMLなのでPlaywrightは使わない。
            # 失敗しても単勝の記録や予想は止めない。
            try:
                exacta = fetch_exacta_odds(
                    info["stadium"], str(target_date), info["number"], minutes_before=t // 60
                )
                # 2026-11-23: 配信APIはその時点の記録を取り終えるまで数秒〜数十秒かかる。まだ無ければ
                # 窓が閉じるまで次の見回りでもう一度見る(11/22は単勝を1分前だけにした際にこの再試行も
                # 消してしまい、12・7・2分前の2連単がほぼ全レースで抜けた)。
                if not exacta and _FEED_WIN_ONE_MIN_ONLY.is_set():
                    info["done"].discard(t)
                    continue
                # 2026-11-23: 配信APIはその時点の記録を取り終えるまで数秒〜数十秒かかる。まだ無ければ
                # 窓が閉じるまで次の見回りでもう一度見る。11/21に単勝側の取り直しを外した際、
                # 2連単の取り直しも一緒に消えて、12・7・2分前が毎回抜けていた(11/22〜23)。
                if not exacta and feed_configured():
                    info["done"].discard(t)
                    continue
                if exacta:
                    save_exacta_odds_snapshot(
                        session, race_id, t // 60, now.isoformat(timespec="seconds"), exacta
                    )
                    session.commit()
                    # 1分前: 混合確率x1分前オッズで期待値1.1以上の並びを『買い候補』として記録する(ペーパー)
                    if t == 60 and race_id in _LIVE_PROBS:
                        picks = blended_exacta_picks(_LIVE_PROBS[race_id], exacta, min_ev=1.1)
                        save_live_picks(session, race_id, now.isoformat(timespec="seconds"), picks)
                        session.commit()
            except Exception as e:
                logger.warning(f"  2連単オッズ取得失敗(race_id={race_id}, {t}s): {e}")


def _snapshots_open(snap_pending: dict) -> bool:
    now = _now_jst()
    return any(
        (info["closed_at"] - now).total_seconds() > 0
        and len(info["done"]) < len(_SNAPSHOT_TARGETS_SECONDS)
        for info in snap_pending.values()
    )


def _sweep_all(session, odds_client, target_date, pending, final_done, snap_pending) -> None:
    _sweep_snapshots(session, odds_client, target_date, snap_pending)
    _sweep_final_odds(session, odds_client, target_date, pending, final_done)


def _fit_models(history):
    """学習済みの部品 (logistic_model, preprocessor, ranker) を返す。"""
    logistic_model = train(history)
    preprocessor, ranker = ranking.train_ranker(history)
    return logistic_model, preprocessor, ranker


def _model_fns(logistic_model, preprocessor, ranker):
    """(model_name, predict_fn) のリストを返す。predict_fn(df) -> pd.Series[win_prob的なスコア]"""
    return [
        (PRIMARY_MODEL, lambda df: ranking.predict_scores(preprocessor, ranker, df)),
        ("logistic_regression", lambda df: predict_win_probability(logistic_model, df)),
    ]


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--date", default=None, help="YYYY-MM-DD(未指定なら本日)")
    parser.add_argument("--stadiums", type=int, nargs="*", default=settings.target_stadiums)
    parser.add_argument(
        "--allow-finished",
        action="store_true",
        help="発走済みレースも予想対象にする(研究目的の過去日再現用。通常は使わない)",
    )
    parser.add_argument(
        "--skip-odds",
        action="store_true",
        help="公式サイトのオッズ取得(Playwright)を無効化する",
    )
    parser.add_argument(
        "--skip-parts",
        action="store_true",
        help="公式サイトの部品交換情報取得(Playwright)を無効化する",
    )
    args = parser.parse_args()

    target_date = date.fromisoformat(args.date) if args.date else _now_jst().date()
    stadiums = set(args.stadiums)

    init_db()

    with Session(engine) as session:
        # 2026-11-20: サーバー(小さなVM)では学習に30分以上かかる。学習には前日までのデータしか
        # 使わないので、同じ日・同じ会場の組なら学習結果を使い回せる。1日の最初の実行で学習して
        # 保存し、その日の2回目以降の実行は読み込むだけにする。
        cache_path = settings.db_path.parent / (
            f"model-cache-{target_date}-{'_'.join(map(str, sorted(args.stadiums)))}.pkl"
        )
        cached = None
        if cache_path.exists():
            try:
                cached = pickle.loads(cache_path.read_bytes())
                logger.info(f"学習済みモデルを読み込みました: {cache_path.name}")
            except Exception as e:
                logger.warning(f"学習済みモデルの読み込みに失敗(学習し直す): {e}")
        if cached is not None:
            encodings, finish_pattern, fitted, course_calibration, summary = cached
            models = _model_fns(*fitted)
            logger.info(summary)
        else:
            # 1. target_dateより前の結果データだけで学習する(未来データを混ぜない)
            # 2026-11-20: 作った特徴量を data/features-cache.pkl に保存して使い回す(中身は同じ表)
            raw_history = build_dataset_cached(
                session,
                settings.db_path.parent / "features-cache.pkl",
                stadium_numbers=args.stadiums,
                date_to=(target_date - timedelta(days=1)).isoformat(),
            )
            raw_history = raw_history[raw_history["is_normal_finish"]].reset_index(drop=True)
            if raw_history.empty or raw_history["is_win"].sum() == 0:
                logger.error(f"{target_date}より前の学習データが無いため予想できません")
                return

            # 2026-09-15: モデル学習用と、キャリブレーション補正フィット用を分ける
            # (直近20%の日付をキャリブレーション専用に確保)。同じデータで学習と
            # キャリブレーションを両方やると補正曲線が学習データに過剰適合し、
            # 未知のレースでの実際のズレを正しく補正できないため。データが少ない
            # 序盤はキャリブレーション用データが確保できないので学習データをそのまま流用する。
            dates = sorted(raw_history["date"].unique())
            split_idx = int(len(dates) * 0.8)
            if 0 < split_idx < len(dates):
                train_cutoff = dates[split_idx]
                model_train_raw = raw_history[raw_history["date"] < train_cutoff].reset_index(drop=True)
                calib_raw = raw_history[raw_history["date"] >= train_cutoff].reset_index(drop=True)
            else:
                model_train_raw = raw_history
                calib_raw = raw_history

            encodings = fit_course_encodings(model_train_raw)
            history = apply_course_encodings(model_train_raw, encodings)
            calib_df = apply_course_encodings(calib_raw, encodings)

            # 2着・3着はモデルのスコア順に並べるだけでは艇同士の関係(出目の偏り)を
            # 無視することになるため、1着コースから見た2着・3着コースの経験分布で
            # 組み直す(features/finish_pattern.py)。2026-08-23、YouTube調査をきっかけに
            # 検証: 2連単の的中率が19.8%→21.6%、2連複が27.7%→29.9%に改善(train_frac
            # 0.5〜0.8の複数分割で再現確認済み)。1着の予想自体は変えない。
            finish_pattern = fit_finish_pattern(history)
            fitted = _fit_models(history)
            models = _model_fns(*fitted)

            # 2026-08-22発覚・2026-09-15対処: ロジスティック回帰の予測確率は全体平均では
            # 実際の勝率とほぼ一致するが、コース別に見ると系統的にズレていた
            # (例: コース4は予測28.4% vs 実際21.2%)。学習には使っていないcalib_dfで
            # コース別isotonic回帰をフィットし、EV計算に使う確率をこれで補正する。
            # 別途確保したtest期間で検証済み(補正後はコース4が21.2% vs 実際21.2%と一致)。
            logistic_predict_fn = next(fn for name, fn in models if name == "logistic_regression")
            calib_raw_prob = logistic_predict_fn(calib_df)
            course_calibration = fit_course_calibration(calib_df, calib_raw_prob)

            summary = (
                f"学習データ: {history['race_id'].nunique()}レース"
                f"({history['date'].min()}〜{history['date'].max()})"
                f" / キャリブレーション用: {calib_df['race_id'].nunique()}レース"
            )
            logger.info(summary)
            try:
                for old in cache_path.parent.glob("model-cache-*.pkl"):
                    old.unlink()
                tmp = cache_path.with_suffix(".tmp")
                tmp.write_bytes(
                    pickle.dumps((encodings, finish_pattern, fitted, course_calibration, summary))
                )
                tmp.replace(cache_path)
            except Exception as e:  # 保存に失敗しても予想は続ける
                logger.warning(f"学習済みモデルの保存に失敗: {e}")

        # OddsClientとPartsExchangeClientはどちらも公式サイトをPlaywrightで開くが、
        # sync_playwright()を同一プロセスで2回起動すると衝突する(2026-08-24判明)ため、
        # ブラウザを1つだけ起動して両方に共有させる。ポーリングループ全体で使い回す。
        # 2026-11-20: オッズ配信APIが設定されていれば、単勝・複勝もそこから読む(ブラウザ不要)。
        use_feed = feed_configured() and not args.skip_odds
        if use_feed:
            _FEED_WIN_ONE_MIN_ONLY.set()
        need_browser = not ((args.skip_odds or use_feed) and args.skip_parts)
        playwright_ctx = sync_playwright().start() if need_browser else None
        browser = playwright_ctx.chromium.launch(headless=True) if playwright_ctx else None
        if args.skip_odds:
            odds_client = None
        elif use_feed:
            odds_client = FeedOddsClient().__enter__()
        else:
            odds_client = OddsClient(browser=browser).__enter__()
        parts_client = None if args.skip_parts else PartsExchangeClient(browser=browser).__enter__()

        predicted_race_ids: set[int] = set()
        pending_final: dict[int, dict] = {}
        snap_pending: dict[int, dict] = {}
        final_done: set[int] = set()
        one_min_stop = threading.Event()
        if odds_client is not None and not args.allow_finished:
            _ONE_MIN_WORKER_ACTIVE.set()
            threading.Thread(
                target=_one_minute_worker, args=(one_min_stop, snap_pending, target_date), daemon=True
            ).start()
        n_skipped_finished = 0
        n_skipped_incomplete = 0
        n_ev_observed = 0
        poll_start = time.monotonic()

        try:
            while True:
                pass_start = time.monotonic()

                # 2. 当日データ取得・保存(出走表+直前情報。結果はまだ無い想定)
                with BoatraceOpenAPIClient() as client:
                    races = client.fetch_day(target_date, stadiums=stadiums)
                if not races:
                    logger.warning(f"{target_date}: 対象会場のレースが見つかりませんでした")
                    return

                race_ids = {}
                for race in races:
                    race_id = save_race(session, race)
                    race_ids[(race.stadium_number, race.race_number)] = race_id
                session.commit()

                for race in races:
                    if race.closed_at and not args.allow_finished:
                        rid_ = race_ids[(race.stadium_number, race.race_number)]
                        if rid_ not in snap_pending:
                            snap_pending[rid_] = {
                                "closed_at": datetime.strptime(race.closed_at, "%Y-%m-%d %H:%M:%S"),
                                "stadium": race.stadium_number,
                                "number": race.race_number,
                                "done": set(),
                            }

                # 3. レースごとに予想してログ保存(発走済みは原則スキップ)
                now = _now_jst()
                predicted_at = now.isoformat(timespec="seconds")
                n_skipped_finished = 0
                n_skipped_incomplete = 0

                for race in races:
                    _sweep_all(session, odds_client, target_date, pending_final, final_done, snap_pending)
                    if race.closed_at and not args.allow_finished:
                        closed_at = datetime.strptime(race.closed_at, "%Y-%m-%d %H:%M:%S")
                        if closed_at <= now:
                            n_skipped_finished += 1
                            continue

                    race_id = race_ids[(race.stadium_number, race.race_number)]
                    df = build_race_features(session, race_id)
                    if df["national_win_rate"].isna().all():
                        continue  # 出走表自体が無い(会場コードの取り違え等)場合はスキップ

                    # 2026-09-03: 展示タイム・展示STは発走が近づくまで公式に出ないことがあり、
                    # 未確定のまま予想を確定させると欠損値が中央値補完されて精度が落ちる
                    # (ログ調査の結果、本番予想の80.6%が展示タイム欠損のまま保存されており、
                    # 実際に単勝的中率が過去のバックテスト水準54〜58%を大きく下回る一因と
                    # 判明した)。欠けている間は予想を保存せず、次回実行(揃った時点)を待つ。
                    # 発走直前まで一度も揃わなかったレースは結果として予想なしのままになるが、
                    # 不完全なデータでの予想を「最終版」として残すよりは正直な状態。
                    if not args.allow_finished and (
                        df["exhibition_time"].isna().any()
                        or df["preview_start_timing"].isna().any()
                    ):
                        n_skipped_incomplete += 1
                        continue

                    df = apply_course_encodings(df, encodings)
                    features_snapshot = df[
                        ["racer_boat_number"] + NUMERIC_FEATURES + CATEGORICAL_FEATURES
                    ].to_dict("records")

                    primary_ranked = None
                    primary_scores_series = None
                    calibrated_win_prob = None  # コース別補正済みのロジスティック回帰確率(EV計算用)
                    for model_name, predict_fn in models:
                        scores_series = predict_fn(df)
                        if model_name == "logistic_regression":
                            # 2026-09-15: コース別のキャリブレーション補正を適用してから保存・使用する
                            # (features/calibration.py参照)。保存するスコアも補正後の値にし、
                            # ログと実際にEV計算で使う確率を一致させる。
                            scores_series = apply_course_calibration(
                                df, scores_series, course_calibration
                            )
                        ranked = rerank_with_pattern(df, scores_series, finish_pattern)[race_id]
                        scores = dict(zip(df["racer_boat_number"], scores_series))
                        save_prediction(
                            session,
                            race_id,
                            predicted_at,
                            model_name,
                            ranked,
                            scores,
                            features_snapshot,
                        )
                        if model_name == PRIMARY_MODEL:
                            primary_ranked = ranked
                            primary_scores_series = scores_series
                        if model_name == "logistic_regression":
                            calibrated_win_prob = scores
                            _LIVE_PROBS[race_id] = {int(k): float(v) for k, v in scores.items()}
                    predicted_race_ids.add(race_id)

                    name = STADIUMS[race.stadium_number]
                    primary_scores = dict(zip(df["racer_boat_number"], primary_scores_series))
                    # LightGBMランキングモデルのスコアは確率ではない(0〜1に収まらない生スコア)ので
                    # %表示はしない。ロジスティック回帰のような確率が欲しい場合は
                    # daily_report.py --model logistic_regression 側のログを見る
                    top1_score, top2_score = sorted(primary_scores.values(), reverse=True)[:2]
                    margin = top1_score - top2_score
                    # 2026-08-23: 1位・2位のスコア差(margin)でレースを4分位に分けてバックテスト
                    # したところ、marginが大きいほど単勝的中率が上がる(36.7%→72.6%)ことを確認。
                    # ただし単発の単勝回収率はほぼ変わらない(市場のオッズが自信度をある程度
                    # 織り込んでいるため、favorite-longshot bias)。一方、転がし(korogashi)は
                    # 連続的中が必要なので、的中率が上がること自体に価値がある
                    # (的中率0.726のレースだけを5連続なら生存率20.4%、0.54なら4.6%)。
                    # そのためEVシグナルとは別に「参考: 高確信」という表示だけ追加する
                    # (行動を強制するものではなく、転がし対象レースを絞る判断材料)。
                    confidence_tag = " [参考:高確信]" if margin >= 1.73 else ""
                    print(
                        f"{race.date} {name} {race.race_number}R: "
                        f"予想 {primary_ranked[0]}-{primary_ranked[1]}-{primary_ranked[2]} "
                        f"(1着スコア: {top1_score:.2f}, margin: {margin:.2f}){confidence_tag}"
                    )

                    if odds_client is not None:
                        try:
                            win_odds, place_odds = odds_client.fetch_odds(
                                race.stadium_number, target_date, race.race_number
                            )
                        except Exception as e:  # スクレイピング失敗は予想自体を止めない
                            logger.warning(f"  オッズ取得失敗: {e}")
                            win_odds, place_odds = {}, {}

                        if win_odds:
                            save_odds(session, race_id, predicted_at, win_odds, place_odds)

                            # 2026-09-30: ケリー基準でお金を賭けずにログだけ取る(先読み検証)。
                            # 過去データ1回のバックテストでは単勝ROI183%という好結果が出たが、
                            # 同じ枠組みの別のバックテスト(EV>=1.2閾値、9/16検証)とは矛盾する
                            # 結果だったため、実際にお金を賭ける前にリアルタイムで数週間分の
                            # ログを溜めて再現するか確認する方針(scripts/kelly_report.py参照)。
                            # オッズ0.0/1.0倍は締切直前でない時のプレースホルダー値なので除外
                            # (この除外を忘れていたせいでバックテストで見かけ上の好成績が
                            # 出たバグが過去にあった)。
                            win_prob_for_kelly = calibrated_win_prob or {}
                            kelly_entries = _kelly_entries(win_prob_for_kelly, win_odds)
                            if kelly_entries:
                                save_kelly_log(session, race_id, predicted_at, kelly_entries)
                            if race.closed_at and not args.allow_finished:
                                pending_final[race_id] = {
                                    "closed_at": datetime.strptime(race.closed_at, "%Y-%m-%d %H:%M:%S"),
                                    "stadium": race.stadium_number,
                                    "number": race.race_number,
                                    "probs": dict(win_prob_for_kelly),
                                }

                            # 期待値計算にはロジスティック回帰の確率を使う(キャリブレーション
                            # 検証済み: 予測58.0% vs 実際56.3%と実績に近い)。LightGBMの生スコアは
                            # ランキング最適化のためのもので、softmaxしても実際の勝率とは
                            # 一致しない可能性が高く、期待値計算には不適切と判断した(2026-08-22)。
                            #
                            # 2026-08-22: 4〜6号艇の高確率帯(予測30〜50%)で実際の勝率が
                            # 大幅に下回るキャリブレーションの歪みが判明(例: 予測34.5%→実際13.6%)。
                            # 「買いシグナル」として自信満々に提示するのは無責任と判断し、
                            # 「観察のみ」モードに変更。ラベルを外し参考値として記録するだけにする。
                            # 2026-09-15: 上記のズレはコース別isotonic回帰で補正済み(この時点で
                            # win_probはすでに補正後の値)。ただし本番オッズとの組み合わせでの
                            # 検証はこれからなので、EVシグナルの精度が実際に改善したか
                            # ある程度ログが溜まるまでは引き続き行動材料にしないこと。
                            win_prob = calibrated_win_prob or {}
                            best_boat, best_ev = None, 0.0
                            for boat, odds in win_odds.items():
                                ev = win_prob.get(boat, 0.0) * odds
                                if ev > best_ev:
                                    best_boat, best_ev = boat, ev
                            if best_boat is not None and best_ev >= EV_THRESHOLD:
                                n_ev_observed += 1
                                print(
                                    f"  [参考・未検証] {best_boat}号艇 "
                                    f"(予想確率{win_prob[best_boat]:.1%} x オッズ{win_odds[best_boat]:.1f}倍 "
                                    f"= 期待値{best_ev:.2f}) ※行動材料にはまだ使えません"
                                )

                    if parts_client is not None:
                        try:
                            parts = parts_client.fetch_parts_exchange(
                                race.stadium_number, target_date, race.race_number
                            )
                        except Exception as e:  # スクレイピング失敗は予想自体を止めない
                            logger.warning(f"  部品交換情報取得失敗: {e}")
                            parts = {}
                        if parts:
                            save_parts_exchange(session, race_id, predicted_at, parts)
                            # 5点改善計画の項目3(2026-08-23)。まだ予測モデルの特徴量には
                            # 組み込んでいない(過去データが無く検証できないため、保存だけ
                            # 先に始めてデータが溜まってから効果を検証する)。参考表示のみ。
                            parts_desc = ", ".join(
                                f"{b}号艇:{'/'.join(p)}" for b, p in parts.items()
                            )
                            print(f"  [参考] 部品交換あり: {parts_desc}")

                session.commit()
                _upload_progress_in_ci(settings.db_path)

                if n_skipped_incomplete == 0:
                    # 全レース予想済みでも、締切前の最終オッズ取得が残っていれば待つ
                    while odds_client is not None and time.monotonic() - poll_start < _MAX_POLL_SECONDS and (
                        any(rid not in final_done for rid in pending_final)
                        or _snapshots_open(snap_pending)
                    ):
                        _sweep_all(session, odds_client, target_date, pending_final, final_done, snap_pending)
                        time.sleep(10)
                    _upload_progress_in_ci(settings.db_path)
                    break  # 全レース処理済み(予想済みか発走済み)、ポーリング終了

                # 2026-09-15: 対象会場拡大(4→24)後、1パス自体が(オッズ/部品交換の
                # スクレイピング込みで)5〜9分かかるようになり、_POLL_INTERVAL_SECONDS
                # (3分)しか余裕を見ていなかった時間切れ判定が実態に追いつかず、
                # GitHub Actions側のtimeout-minutesで強制キャンセルされる事故が発生した。
                # 直前パスの実測時間(pass_duration)を「次のパスもだいたい同じ時間
                # かかる」前提で見積もりに使い、安全係数もかけて早めに切り上げる。
                pass_duration = time.monotonic() - pass_start
                elapsed = time.monotonic() - poll_start
                next_pass_estimate = max(pass_duration, _POLL_INTERVAL_SECONDS) * 1.5
                if elapsed + _POLL_INTERVAL_SECONDS + next_pass_estimate > _MAX_POLL_SECONDS:
                    logger.info(
                        f"直前情報未確定のレースが{n_skipped_incomplete}件残っていますが"
                        "、時間切れのためポーリングを終了します(次回実行を待ちます)"
                    )
                    break
                logger.info(
                    f"直前情報未確定のレースが{n_skipped_incomplete}件残っています"
                    f"(直前のチェックに{pass_duration:.0f}秒)。"
                    f"{_POLL_INTERVAL_SECONDS}秒後に再チェックします"
                )
                for _ in range(_POLL_INTERVAL_SECONDS // 10):
                    _sweep_all(session, odds_client, target_date, pending_final, final_done, snap_pending)
                    time.sleep(10)
        finally:
            one_min_stop.set()
            _ONE_MIN_WORKER_ACTIVE.clear()
            if odds_client is not None:
                odds_client.__exit__(None, None, None)
            if parts_client is not None:
                parts_client.__exit__(None, None, None)
            if browser is not None:
                browser.close()
            if playwright_ctx is not None:
                playwright_ctx.stop()

        session.commit()

        logger.info(
            f"完了: {len(predicted_race_ids)}レース分の予想を保存"
            f"(発走済みでスキップ: {n_skipped_finished}件、"
            f"直前情報未確定でスキップ: {n_skipped_incomplete}件、"
            f"参考EV表示: {n_ev_observed}件(未検証))"
        )


if __name__ == "__main__":
    with _prevent_sleep():
        main()
