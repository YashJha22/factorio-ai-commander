#!/usr/bin/env bash
# 启动带 RCON 的异星工厂专用服务器（Linux / macOS）。
# 用法：scripts/start_factorio_rcon.sh 存档.zip [RCON端口=27015] [游戏端口=34197]
# 环境变量：FACTORIO_BIN、FAI_RCON_PASSWORD_FILE（默认 server/rcon.pw）
set -euo pipefail

if [[ $# -lt 1 ]]; then
  echo "用法: $0 存档.zip [RCON端口=27015] [游戏端口=34197]" >&2
  exit 2
fi
SAVE="$1"
RCON_PORT="${2:-27015}"
GAME_PORT="${3:-34197}"
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
if [[ -z "${FACTORIO_BIN:-}" ]]; then
  for cand in \
    "$HOME/factorio/bin/x64/factorio" \
    "/Applications/factorio.app/Contents/MacOS/factorio" \
    "$HOME/Library/Application Support/Steam/steamapps/common/Factorio/factorio.app/Contents/MacOS/factorio" \
    "$HOME/.local/share/Steam/steamapps/common/Factorio/bin/x64/factorio"; do
    if [[ -x "$cand" ]]; then
      FACTORIO_BIN="$cand"
      break
    fi
  done
  FACTORIO_BIN="${FACTORIO_BIN:-$HOME/factorio/bin/x64/factorio}"
fi
PW_FILE="${FAI_RCON_PASSWORD_FILE:-$ROOT/server/rcon.pw}"

[[ -x "$FACTORIO_BIN" ]] || { echo "找不到 $FACTORIO_BIN，请设置 FACTORIO_BIN" >&2; exit 1; }
[[ -f "$SAVE" ]] || { echo "找不到存档 $SAVE" >&2; exit 1; }

if [[ ! -f "$PW_FILE" ]]; then
  mkdir -p "$(dirname "$PW_FILE")"
  umask 077
  head -c 24 /dev/urandom | base64 | tr '/+' 'xy' > "$PW_FILE"
  echo "已生成 RCON 密码文件 $PW_FILE"
fi
PW="$(tr -d '\r\n' < "$PW_FILE")"

echo "存档     $SAVE"
echo "游戏端口 $GAME_PORT（UDP，联机玩家连这个）"
echo "RCON     127.0.0.1:$RCON_PORT（只监听本机）"
exec "$FACTORIO_BIN" --start-server "$SAVE" --port "$GAME_PORT" \
  --rcon-bind "127.0.0.1:$RCON_PORT" --rcon-password "$PW"
