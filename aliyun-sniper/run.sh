#!/usr/bin/env bash
# aliyun-sniper 统一入口。零依赖：Python 只用标准库，Node 只用内置 fetch/WebSocket。
#
#   ./run.sh selftest      离线自检
#   ./run.sh probe         端点连通性 + 时钟偏移
#   ./run.sh inventory     场次 + 已售百分比
#   ./run.sh price         实时价格
#   ./run.sh doctor        开火前体检
#   ./run.sh watch         盯库存/补货
#   ./run.sh discover      从活动页扒参数
#   ./run.sh snipe         到点开火
#   ./run.sh order         看最近开火日志
#   ./run.sh chrome        打印/执行「带调试端口启动浏览器」的命令
set -uo pipefail
cd "$(dirname "$0")"

PY=python3
NODE=node
die() { echo "[!] $*" >&2; exit 1; }

check_env() {
  command -v "$PY" >/dev/null || die "没有 python3"
  echo "[*] python3 $(python3 -V 2>&1 | awk '{print $2}')"
  if command -v "$NODE" >/dev/null; then
    local v; v="$("$NODE" -v)"
    echo "[*] node $v"
    # 内置 WebSocket 需要 Node >= 22；太老的话只有 F12 脚本那条路能用
    local major; major="$(echo "$v" | sed 's/^v//' | cut -d. -f1)"
    if [ "${major:-0}" -lt 22 ]; then
      echo "[!] node $v 偏老（内置 WebSocket 需要 v22+）。snipe 的浏览器驱动用不了，"
      echo "    但 selftest/probe/inventory/price/doctor/watch 都照常，"
      echo "    开抢可以用 samples/page-snippet.js（F12 直接粘）。"
    fi
  else
    echo "[!] 没有 node：snipe 的浏览器驱动不可用，改用 samples/page-snippet.js（F12 直接粘）"
  fi
  mkdir -p state logs
}

chrome_hint() {
  cat <<'TXT'
[*] 让浏览器带调试端口启动（只做一次，之后开抢前保持这个窗口不动）

  Windows（先完全退出 Chrome，任务管理器里确认没有 chrome.exe 残留）：
    "C:\Program Files\Google\Chrome\Application\chrome.exe" ^
      --remote-debugging-port=9222 ^
      --user-data-dir="%LOCALAPPDATA%\asniper-profile"

  macOS：
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome" \
      --remote-debugging-port=9222 \
      --user-data-dir="$HOME/.asniper-profile"

  Linux：
    google-chrome --remote-debugging-port=9222 --user-data-dir="$HOME/.asniper-profile"

  注意两点：
    1) --user-data-dir 指向一个独立目录，这样不会和你日常浏览器的实例冲突；
       第一次要在弹出的窗口里手动登录阿里云，之后 profile 里就一直有登录态。
    2) 一定要先把原窗口全部关掉再执行，否则新进程会把参数丢给老进程，调试端口不生效。

  验证：浏览器开着的时候跑 ./run.sh doctor，第 [4] 项应该显示 ✓。
TXT
}

case "${1:-help}" in
  help|-h|--help|"")
    awk 'NR>1 { if (/^#/) { sub(/^# ?/,""); print } else if (/^[[:space:]]*$/) { } else exit }' "$0"
    exit 0
    ;;
  check)
    check_env
    ;;
  chrome)
    chrome_hint
    ;;
  probe|inventory|price|doctor|watch|discover|snipe|order)
    SUB="$1"; shift
    check_env >/dev/null 2>&1 || true
    mkdir -p state logs
    exec "$PY" aliyun_sniper.py "$SUB" "$@"
    ;;
  *)
    # 其余一律透传（selftest 等）
    exec "$PY" aliyun_sniper.py "$@"
    ;;
esac
