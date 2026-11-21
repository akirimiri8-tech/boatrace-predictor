#!/usr/bin/env bash
# 毎日の予想をサーバー(Ubuntu 24.04)で動かすためのセットアップ。GitHub Actions の代わり(2026-11-20〜)。
#   sudo ODDS_FEED_TOKEN=... bash deploy/server_setup.sh
# 何度実行しても安全(DB と設定は残す)。
#   - 専用ユーザー predictor で /srv/predictor に置き、systemd で常駐させる
#   - Python 3.13 は uv で入れる(Ubuntu 24.04 標準は 3.12 のため)
#   - メモリ 1GB の小さな VM でも学習が落ちないよう、2GB のスワップを用意する
set -euo pipefail
[ "$(id -u)" = 0 ] || { echo "sudo で実行してください"; exit 1; }
SRC="$(cd "$(dirname "$0")/.." && pwd)"
DEST=/srv/predictor
ODDS_FEED_URL="${ODDS_FEED_URL:-http://127.0.0.1:8000}"

if ! swapon --show | grep -q /swapfile; then
  fallocate -l 2G /swapfile && chmod 600 /swapfile && mkswap /swapfile >/dev/null && swapon /swapfile
  grep -q '^/swapfile' /etc/fstab || echo '/swapfile none swap sw 0 0' >> /etc/fstab
fi

# LightGBM が使う OpenMP ライブラリ
dpkg -s libgomp1 >/dev/null 2>&1 || { apt-get update -qq && apt-get install -y -qq libgomp1 >/dev/null; }

command -v uv >/dev/null || curl -LsSf https://astral.sh/uv/install.sh | env UV_INSTALL_DIR=/usr/local/bin sh >/dev/null

id predictor >/dev/null 2>&1 || useradd --system --create-home --home-dir /var/lib/predictor --shell /usr/sbin/nologin predictor
install -d -o predictor -g predictor -m 750 "$DEST" "$DEST/data" "$DEST/logs"
# コードだけ入れ替える(data/ と logs/ と .venv はそのまま)
for d in src scripts; do rm -rf "${DEST:?}/$d"; cp -r "$SRC/$d" "$DEST/$d"; done
cp "$SRC/pyproject.toml" "$DEST/"
chown -R predictor:predictor "$DEST"

sudo -u predictor -H bash -c "cd $DEST && uv venv -q -p 3.13 .venv 2>/dev/null || true; VIRTUAL_ENV=$DEST/.venv uv pip install -q -e ."

# 接続先と合言葉。root と predictor 以外は読めない
install -d -o root -g predictor -m 750 /etc/predictor
if [ -n "${ODDS_FEED_TOKEN:-}" ]; then
  printf 'ODDS_FEED_URL=%s\nODDS_FEED_TOKEN=%s\n' "$ODDS_FEED_URL" "$ODDS_FEED_TOKEN" > /etc/predictor/predictor.env
fi
[ -f /etc/predictor/predictor.env ] || { echo "ODDS_FEED_TOKEN を渡してください"; exit 1; }
chown root:predictor /etc/predictor/predictor.env && chmod 640 /etc/predictor/predictor.env

cat > /etc/systemd/system/predictor.service <<EOF
[Unit]
Description=boatrace daily predictor
After=network-online.target
Wants=network-online.target

[Service]
User=predictor
WorkingDirectory=$DEST
EnvironmentFile=/etc/predictor/predictor.env
Environment=PYTHONUNBUFFERED=1
ExecStart=/bin/bash $DEST/scripts/server_loop.sh
Restart=always
RestartSec=60
NoNewPrivileges=true
ProtectSystem=strict
ReadWritePaths=$DEST /var/lib/predictor
PrivateTmp=true

[Install]
WantedBy=multi-user.target
EOF

systemctl daemon-reload
if [ -s "$DEST/data/boatrace.db" ]; then
  systemctl enable predictor >/dev/null
  systemctl restart predictor
  echo "予想を起動しました。ログ: journalctl -u predictor -f"
else
  echo "DB($DEST/data/boatrace.db)が無いので、まだ起動していません。DB を置いてから: sudo systemctl enable --now predictor"
fi
