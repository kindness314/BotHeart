#!/usr/bin/env bash
# BotHeart Go 分支节点 Linux systemd 用户级自启安装脚本
# 用法：./node/scripts/install-node.sh /usr/local/bin/botheart-node ~/.config/botheart-node/node.json ~/.config/botheart-node/node.env
set -euo pipefail

BIN_PATH="${1:?missing botheart-node binary path}"
CFG_PATH="${2:?missing node.json path}"
ENV_PATH="${3:-}"

BIN_PATH="$(realpath "$BIN_PATH")"
CFG_PATH="$(realpath "$CFG_PATH")"
if [[ -n "$ENV_PATH" ]]; then
  ENV_PATH="$(realpath "$ENV_PATH")"
fi
for p in "$BIN_PATH" "$CFG_PATH" "$ENV_PATH"; do
  [[ -z "$p" ]] && continue
  if [[ "$p" =~ [[:space:]\"\'\\\$%] || "$p" == *$'\n'* || "$p" == *$'\r'* ]]; then
    echo "Refusing unsafe path containing whitespace, quotes, or systemd specifiers" >&2
    exit 1
  fi
done

"$BIN_PATH" -config "$CFG_PATH" -validate

UNIT_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
mkdir -p "$UNIT_DIR"

ENV_LINE=""
if [[ -n "$ENV_PATH" ]]; then
  chmod 0600 "$ENV_PATH"
  ENV_LINE="EnvironmentFile=$ENV_PATH"
fi

cat > "$UNIT_DIR/botheart-node.service" <<EOF
[Unit]
Description=BotHeart Branch Node Agent (Reverse WS)
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
$ENV_LINE
ExecStart="$BIN_PATH" -config "$CFG_PATH"
Restart=always
RestartSec=3
NoNewPrivileges=yes
PrivateTmp=yes
ProtectSystem=strict
UMask=0077

[Install]
WantedBy=default.target
EOF

systemctl --user daemon-reload
systemctl --user enable --now botheart-node.service
systemctl --user status --no-pager botheart-node.service
