#!/usr/bin/env bash
# Factorio AI Commander macOS / Linux 一键引导脚本
# 用法：./scripts/setup.sh [传给 fai setup 的参数，如 --yes --enable-client-rcon --write-mcp cursor]
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"

echo "========================================================"
echo "  Factorio AI Commander - macOS / Linux 一键安装引导"
echo "  项目目录: $ROOT"
echo "========================================================"
echo

# 1. 检测 Python 3.11+
PY_BIN=""
for cand in python3 python3.14 python3.13 python3.12 python3.11; do
  if command -v "$cand" >/dev/null 2>&1; then
    if "$cand" -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 11) else 1)' 2>/dev/null; then
      PY_BIN="$cand"
      break
    fi
  fi
done

if [[ -z "$PY_BIN" ]]; then
  echo "[FAIL] 未检测到 Python 3.11 或更高版本。" >&2
  if [[ "$(uname -s)" == "Darwin" ]]; then
    echo "       macOS 安装建议：brew install python@3.12" >&2
  else
    echo "       Linux 安装建议：sudo apt install python3.12 python3.12-venv（或发行版对应包）" >&2
  fi
  exit 1
fi

PY_VER="$("$PY_BIN" -c 'import sys; print(sys.version.split()[0])')"
echo "[OK] 检测到 Python $PY_VER ($PY_BIN)"

# 2. 创建或复用 .venv（校验 pip 可用，防止缺失 python3-venv 时残留半残 .venv 卡死后续运行）
VENV_PY="$ROOT/.venv/bin/python"
if [[ -x "$VENV_PY" ]] && "$VENV_PY" -m pip --version >/dev/null 2>&1; then
  echo "[OK] 复用已有虚拟环境 .venv。"
else
  echo "[..] 正在创建隔离虚拟环境 .venv ..."
  if ! "$PY_BIN" -m venv --clear "$ROOT/.venv"; then
    echo "[FAIL] 创建 .venv 失败；若在 Debian/Ubuntu 请先安装对应 python3-venv 包。" >&2
    exit 1
  fi
  echo "[OK] 虚拟环境 .venv 创建完成。"
fi

# 3. 安装项目及核心依赖
echo "[..] 正在安装依赖（首次运行约需 15-60 秒）..."
"$VENV_PY" -m pip install -e "$ROOT"
echo "[OK] 依赖与 fai 命令安装完成。"
echo

# 4. 运行一键配置向导 fai setup
if [[ -x "$ROOT/.venv/bin/fai" ]]; then
  exec "$ROOT/.venv/bin/fai" setup "$@"
else
  exec "$VENV_PY" -m server.interface.cli setup "$@"
fi
