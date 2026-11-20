#!/usr/bin/env bash
# サーバー(オッズ配信APIと同じVM)で毎日の予想を回し続ける。GitHub Actions の代わり(2026-11-20〜)。
#
#   JST 5:45〜21:00 : 直近3日分の結果を補完 → daily_predict.py(最大320分) → 先読み検証の集計、を繰り返す
#   それ以外        : 5:45 まで眠る
#
# DB は data/boatrace.db(このサーバーのディスク上)。オッズの接続先は環境変数
# ODDS_FEED_URL / ODDS_FEED_TOKEN(systemd の EnvironmentFile で渡す)。
set -uo pipefail
cd "$(dirname "$0")/.."
PY=.venv/bin/python
mkdir -p logs

while true; do
  h=$(TZ=Asia/Tokyo date +%-H)
  m=$(TZ=Asia/Tokyo date +%-M)
  if [ "$h" -ge 21 ] || [ "$h" -lt 5 ] || { [ "$h" -eq 5 ] && [ "$m" -lt 45 ]; }; then
    if [ "$h" -ge 21 ]; then day=tomorrow; else day=today; fi
    s=$(( $(TZ=Asia/Tokyo date -d "$day 05:45" +%s) - $(date +%s) ))
    [ "$s" -gt 0 ] && echo "$(TZ=Asia/Tokyo date '+%F %T') 夜間のため ${s} 秒待機" && sleep "$s"
    continue
  fi

  echo "$(TZ=Asia/Tokyo date '+%F %T') 実行開始"
  $PY scripts/backfill.py \
    --start "$(TZ=Asia/Tokyo date -d '3 days ago' +%F)" \
    --end "$(TZ=Asia/Tokyo date -d 'yesterday' +%F)" \
    --stadiums $(seq 1 24) || echo "結果の補完に失敗(続行)"
  $PY scripts/daily_predict.py --skip-parts || echo "daily_predict.py が異常終了"
  $PY scripts/forward_test.py data/boatrace.db > logs/forward-report.txt 2>&1 || true
  sleep 60
done
