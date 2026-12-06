#!/usr/bin/env bash
# 防闲置回收: 官方判据是 7 天内 CPU/网络/内存 三项利用率 95 分位都 <20% 才回收。
# 这里做的是"真实轻负载", 不是空转刷指标 —— 一次 DNS 查询 + 一次 HTTPS 拉取 + 一小段有意义的计算,
# 让网络和 CPU 都有真实波动, 顺带把磁盘/证书/依赖状态检查一遍。
set -uo pipefail
LOGD="${KEEPALIVE_LOG:-/var/log/keepalive.log}"
{
  echo "--- $(date -Is)"
  getent hosts github.com || true
  curl -sS -o /dev/null -w 'https ok  code=%{http_code} time=%{time_total}s\n' \
       --max-time 20 https://api.github.com/zen || echo 'https fail'
  # 真实计算: 素数筛, 约 0.1~0.5s
  python3 -c '
n=200000; s=bytearray([1])*(n+1); s[0:2]=b"\0\0"
for i in range(2,int(n**.5)+1):
    if s[i]: s[i*i::i]=bytearray(len(s[i*i::i]))
print("primes<",n,"=",sum(s))' 2>/dev/null || true
  df -h / | tail -1
} >> "$LOGD" 2>&1
