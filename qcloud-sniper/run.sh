#!/usr/bin/env bash
# 统一入口。首次跑 ./run.sh setup；之后子命令透传给 qcloud_sniper.py。
set -uo pipefail
cd "$(dirname "$0")"

VENV=".venv"
DEPS=".pydeps"
PY="python3"
MODE="system"

die() { echo "[!] $*" >&2; exit 1; }

# 选定解释器与依赖路径：优先 venv，venv 不可用则用项目内 .pydeps（避开 PEP 668）
pick_python() {
  if [ -x "$VENV/bin/python" ]; then
    PY="$VENV/bin/python"; MODE="venv"
  else
    PY="python3"; MODE="system"
  fi
}

setup() {
  command -v python3 >/dev/null || die "没有 python3"
  echo "[*] python3: $(python3 -V 2>&1)"

  # 1) 先试 venv（有的镜像装了 python3-venv）
  if [ ! -x "$VENV/bin/python" ]; then
    if python3 -m venv "$VENV" >/dev/null 2>&1 && [ -x "$VENV/bin/python" ]; then
      echo "[*] venv 可用 → $VENV"
    else
      rm -rf "$VENV"
      echo "[*] venv 不可用（缺 ensurepip），改用项目内 .pydeps"
    fi
  fi
  pick_python

  # 2) 装依赖
  mkdir -p "$DEPS"
  local target_args=()
  [ "$MODE" = "system" ] && target_args=(--target "$DEPS")

  echo "[*] 安装 aiohttp …"
  if ! "$PY" -m pip install --quiet --upgrade "${target_args[@]}" -r requirements.txt; then
    echo "[!] 直连失败，换清华镜像"
    "$PY" -m pip install --quiet --upgrade "${target_args[@]}" \
      -i https://pypi.tuna.tsinghua.edu.cn/simple -r requirements.txt \
      || die "依赖安装失败（检查网络/代理）"
  fi

  # 3) 验证
  if [ "$MODE" = "system" ]; then
    PYTHONPATH="$DEPS" "$PY" -c "import aiohttp,sys;print('[*] aiohttp',aiohttp.__version__,'via .pydeps')" \
      || die "aiohttp 仍不可用"
  else
    "$PY" -c "import aiohttp;print('[*] aiohttp',aiohttp.__version__,'via venv')" \
      || die "aiohttp 仍不可用"
  fi
  mkdir -p state logs
  echo "[*] 就绪。下一步: ./run.sh selftest"
}

ui_setup() {
  command -v npm >/dev/null || die "没有 npm"
  if [ ! -d node_modules/playwright ]; then
    echo "[*] 安装 playwright（仅浏览器兜底通道需要）"
    npm install --silent playwright || die "npm install 失败"
  fi
  echo "[*] playwright 就绪。此通道需要图形界面机器 + 带调试端口的 Chrome"
}

require_deps() {
  pick_python
  [ "$MODE" = "system" ] && export PYTHONPATH="$PWD/$DEPS${PYTHONPATH:+:$PYTHONPATH}"
  "$PY" -c "import aiohttp" >/dev/null 2>&1 || die "依赖缺失，先跑 ./run.sh setup"
}

cmd="${1:-help}"
shift 2>/dev/null || true

case "$cmd" in
  setup)      setup ;;
  ui-setup)   ui_setup ;;
  selftest|probe|discover|doctor|snipe|order)
    require_deps
    exec "$PY" qcloud_sniper.py "$cmd" "$@"
    ;;
  ui|export|pay)
    command -v node >/dev/null || die "没有 node"
    [ -d node_modules/playwright ] || die "先跑 ./run.sh ui-setup"
    exec node qcloud_snipe_ui.js "$cmd"
    ;;
  *)
    cat <<'EOF'
qcloud-sniper

  ./run.sh setup                          建依赖（首次必跑）
  ./run.sh ui-setup                       装 playwright（仅浏览器兜底通道）
  ./run.sh selftest                       离线自检，不联网
  ./run.sh probe                          联网探活，只读
  ./run.sh discover --curl-file req.txt   从 F12 cURL 提参数 + Cookie
  ./run.sh doctor                         校验登录态/参数/时钟/档期
  ./run.sh snipe --at 15:00:00            到点抢购
  ./run.sh snipe --at 15:00:00 --dry      只查档期，不发抢购
  ./run.sh order                          查看已抢到的订单
  ./run.sh export | ui | pay              浏览器通道：导出 cookie / 页面兜底 / 付款页
EOF
    ;;
esac
