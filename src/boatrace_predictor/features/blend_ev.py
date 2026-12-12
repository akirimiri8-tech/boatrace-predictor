"""モデルの勝率と市場の2連単オッズを混ぜた確率から、期待値の高い2連単の並びを探す(2026-11-10)。

過去約10万レースの検証(確定オッズで選んだ場合)で『期待値が高い並びほど回収率が高い』傾向が出た手法。
log p_blend = A * log p_model + (1-A) * log q_market (A=0.2、検証の前半で決めた値)、
期待値 = p_blend x オッズ。p_modelはPlackett-Luceで勝率から2連単化、q_marketはオッズの逆数の正規化。
"""

import itertools

import numpy as np

A = 0.2
MIN_WIN_PROB = 0.001
CAP_ODDS = 50.0  # 評価の中心にしている『1分前オッズ50倍以下』の上限
PAIRS = list(itertools.permutations(range(1, 7), 2))
NAMES = [f"{a}-{b}" for a, b in PAIRS]


def blended_exacta_picks(
    win_probs: dict[int, float], exacta_odds: dict[str, float], min_ev: float = 1.1
) -> list[tuple[str, float, float, float]]:
    """(並び, オッズ, 混合確率, 期待値) のリストを返す。入力が不完全(6艇揃わない/30通り揃わない/
    1.0倍以下を含む)なら空。"""
    if len(win_probs) != 6 or any(i not in win_probs for i in range(1, 7)):
        return []
    if len(exacta_odds) < 30 or any(exacta_odds.get(n, 0.0) <= 1.0 for n in NAMES):
        return []
    # 2026-11-26: 勝率がほぼ0の艇がいるレースは見送る。出走表の成績が欠けた選手(例: A1なのに全国勝率0.0)を
    # モデルが「勝ち目なし」と判定し、その艇がらみの確率が他の並びに押し出されて1レースで20点も候補が出ていた。
    # 11/10〜26の候補145点のうち34点(7レース)がこのケースで、的中0。
    if min(win_probs.values()) < MIN_WIN_PROB:
        return []
    p = np.array([max(win_probs[i], 1e-6) for i in range(1, 7)])
    p /= p.sum()
    od = np.array([exacta_odds[n] for n in NAMES])
    pm = np.array([p[a - 1] * p[b - 1] / (1 - p[a - 1]) for a, b in PAIRS])
    pm /= pm.sum()
    q = 1 / od
    q /= q.sum()
    pb = np.exp(A * np.log(pm + 1e-12) + (1 - A) * np.log(q))
    pb /= pb.sum()
    ev = pb * od
    # 2026-12-12: 1レースに候補が3〜7点出る日が続いた(ユーザー指摘「買い目が多すぎる」)。
    # 11/10〜12/12の1分前オッズで比べると、全部買うのと期待値1位だけ買うのとで回収率に差はなかった
    # (上限なし 94%→115%、50倍以下 95%→90%、どちらも誤差の範囲)ため、点数の少ない方にする。
    # 期待値1位(全体)と、50倍以下の中での期待値1位の最大2点。
    chosen = []
    for mask in (np.ones(30, bool), od <= CAP_ODDS):
        cand = np.where(mask & (ev >= min_ev))[0]
        if len(cand):
            j = int(cand[np.argmax(ev[cand])])
            if j not in chosen:
                chosen.append(j)
    return [(NAMES[j], float(od[j]), float(pb[j]), float(ev[j])) for j in sorted(chosen)]
