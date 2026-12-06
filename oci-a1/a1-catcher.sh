#!/usr/bin/env bash
# a1-catcher —— 只调甲骨文官方 OCI CLI 蹲 ARM 免费机。
# 相比网上流传的版本, 这个版本多了:
#   1. 可用性域/镜像/子网自动探测, 不用手填 ocid
#   2. 多 DD 轮换 + 多档配置降级(2C12G → 1C6G → 1C1G)
#   3. 区分错误类型: 没货就等, 配额超了/没权限立刻停, 不瞎跑
#   4. 单实例锁, 防止手滑开两个脚本一起轰 API
#   5. 随机抖动, 不做固定节拍扫描
#   6. 抢到自动退出, 日志滚动
#
# 用法:
#   1) 把 oci-a1.env.example 复制成 oci-a1.env, 填 OCI 凭据与偏好
#   2) ./a1-catcher.sh --check      # 只做预检, 不真开机器
#   3) ./a1-catcher.sh              # 正式蹲
#   4) nohup ./a1-catcher.sh >/dev/null 2>&1 &   # 挂后台
set -uo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ENV_FILE="${OCI_A1_ENV:-$HERE/oci-a1.env}"
[ -r "$ENV_FILE" ] || { echo "缺配置文件: $ENV_FILE"; echo "先 cp oci-a1.env.example oci-a1.env 然后填"; exit 1; }
# shellcheck disable=SC1090
set -a; . "$ENV_FILE"; set +a

LOG="${LOG:-$HERE/a1-catcher.log}"
LOCK="${LOCK:-$HERE/.a1-catcher.lock}"
INTERVAL="${INTERVAL:-150}"          # 基础间隔秒
JITTER="${JITTER:-60}"               # 随机抖动上限
MAX_ROUNDS="${MAX_ROUNDS:-0}"        # 0 = 不限
SHAPES="${SHAPES:-2:12 1:6 1:1}"     # 依次尝试的 ocpus:mem
STATE="${STATE:-$HERE/.a1-state.dir}"

CHECK_ONLY=0
[ "${1:-}" = "--check" ] && CHECK_ONLY=1

log() { printf '[%s] %s\n' "$(date '+%F %T')" "$*" | tee -a "$LOG"; }
die() { log "FATAL: $*"; exit 1; }

# ---------- 单实例锁 ----------
if [ -e "$LOCK" ] && kill -0 "$(cat "$LOCK" 2>/dev/null)" 2>/dev/null; then
  die "已经有一个 a1-catcher 在跑 (pid $(cat "$LOCK")), 先 pkill -f a1-catcher.sh"
fi
echo $$ > "$LOCK"
trap 'rm -f "$LOCK"' EXIT INT TERM

command -v oci >/dev/null || die "没装 oci CLI。跑 ./setup-oci-cli.sh"

# ---------- 预检: 凭据 ----------
log "预检 OCI 凭据..."
if ! oci iam region list --output table >/dev/null 2>&1; then
  log "oci 连不上。常见原因: 私钥权限太松(要 600)、config 写错、或者网络到甲骨文不通"
  oci iam region list --output table 2>&1 | tail -5
  exit 1
fi
log "凭据 OK"

REGION_TEXT="$(oci iam region-subscription list --query 'data[0]."region-name"' --raw-output 2>/dev/null)"
REGION_TEXT="${REGION_TEXT:-${REGION:-}}"
log "主区域: ${REGION_TEXT:-未知(靠 config 默认)}"

COMP=${COMPARTMENT:-}
if [ -z "$COMP" ]; then
  COMP="$(oci iam user list --query 'data[0]."compartment-id"' --raw-output 2>/dev/null || true)"
fi
[ -n "$COMP" ] || die "拿不到 compartment OCID, 在 env 里填 COMPARTMENT="
log "Compartment: $COMP"

# ---------- 可用性域(自动探测, 不写死) ----------
mkdir -p "$STATE"
ADS_FILE="$STATE/ads.txt"
if [ ! -s "$ADS_FILE" ] || [ "${REFRESH:-0}" = "1" ]; then
  oci iam availability-domain list --compartment-id "$COMP" \
      --query 'data[].name' --raw-output 2>/dev/null | tr -d '",[]' | tr ' ' '\n' | grep -v '^$' > "$ADS_FILE"
fi
mapfile -t ADS < "$ADS_FILE"
[ "${#ADS[@]}" -gt 0 ] || die "一个可用性域都没查到"
log "可用性域 ${#ADS[@]} 个: ${ADS[*]}"

# ---------- 镜像 ----------
IMG_FILE="$STATE/image.txt"
if [ ! -s "$IMG_FILE" ] || [ "${REFRESH:-0}" = "1" ]; then
  log "查最新 Ubuntu 镜像..."
  oci compute image list --compartment-id "$COMP" \
    --operating-system "Canonical Ubuntu" \
    --shape "VM.Standard.A1.Flex" \
    --sort-by TIMECREATED --sort-order DESC \
    --query 'data[0].id' --raw-output 2>/dev/null | tr -d '"' > "$IMG_FILE"
fi
IMAGE="${IMAGE:-$(cat "$IMG_FILE" 2>/dev/null)}"
[ -n "$IMAGE" ] || die "查不到 A1 的 Ubuntu 镜像, 在 env 里手动填 IMAGE="
log "镜像: $IMAGE"

# ---------- 子网 ----------
SUB_FILE="$STATE/subnet.txt"
if [ ! -s "$SUB_FILE" ] || [ "${REFRESH:-0}" = "1" ]; then
  log "查公共子网..."
  oci network subnet list --compartment-id "$COMP" --all \
    --query 'data[?contains("prohibit-public-ip-on-vnic", `false`)].id | [0]' \
    --raw-output 2>/dev/null | tr -d '"' > "$SUB_FILE"
fi
SUBNET="${SUBNET:-$(cat "$SUB_FILE" 2>/dev/null)}"
[ -n "$SUBNET" ] || die "没查到可分配公网 IP 的子网。先去控制台按第四章把 VCN/IGW/路由/公共子网建好"
log "子网: $SUBNET"

# ---------- SSH 公钥 ----------
PUBKEY="${PUBKEY:-$HOME/.ssh/id_ed25519.pub}"
[ -r "$PUBKEY" ] || die "找不到公钥 $PUBKEY。先 ssh-keygen -t ed25519"
log "公钥: $PUBKEY"

[ "$CHECK_ONLY" = "1" ] && { log "预检全部通过, --check 模式退出"; exit 0; }

# ---------- 通知钩子 ----------
notify() {   # $1=标题 $2=正文
  log "== $1 ==  $2"
  [ -n "${NOTIFY_CMD:-}" ] && eval "$NOTIFY_CMD" <<<"$1: $2" || true
}

# ---------- 主循环 ----------
round=0
ok=0
log "开始蹲机: shape 档位 [$SHAPES]  间隔 ${INTERVAL}s±${JITTER}s"
log "只调官方 API, 低频重试。抢到会自动退出。"

while :; do
  round=$((round + 1))
  if [ "$MAX_ROUNDS" -gt 0 ] && [ "$round" -gt "$MAX_ROUNDS" ]; then
    log "到轮次上限 $MAX_ROUNDS, 退出"; break
  fi

  for ad in "${ADS[@]}"; do
    for shape in $SHAPES; do
      OCPUS="${shape%%:*}"; MEM="${shape##*:}"
      log "第 ${round} 轮  $ad  ${OCPUS}C/${MEM}G"

      OUT="$(oci compute instance launch \
        --availability-domain "$ad" \
        --compartment-id "$COMP" \
        --shape "VM.Standard.A1.Flex" \
        --shape-config "{\"ocpus\":${OCPUS},\"memoryInGBs\":${MEM}}" \
        --image-id "$IMAGE" \
        --subnet-id "$SUBNET" \
        --assign-public-ip true \
        --display-name "${INSTANCE_NAME:-a1-free}" \
        --ssh-authorized-keys-file "$PUBKEY" 2>&1)"
      RC=$?

      if [ $RC -eq 0 ] && echo "$OUT" | grep -q '"lifecycle-state"'; then
        IID="$(echo "$OUT" | grep -o '"id": *"ocid1.instance[^"]*"' | head -1 | sed 's/.*"\(ocid1[^"]*\)"/\1/')"
        log "SUCCESS  $ad  ${OCPUS}C/${MEM}G  instance=$IID"
        echo "$OUT" > "$STATE/success.json"
        notify "抢到 A1" "$ad ${OCPUS}C/${MEM}G $IID"
        ok=1
        break 3
      fi

      # 判错
      if echo "$OUT" | grep -qi 'Out of host capacity'; then
        :   # 正常没货, 继续
      elif echo "$OUT" | grep -qiE 'LimitExceeded|QuotaExceeded'; then
        log "STOP  配额超了 —— 不是没货, 是你已经超了 2C12G。删/缩现有实例, 换档位也没用"
        notify "蹲机中止" "配额超限 LimitExceeded, 需要先删/缩实例"
        exit 2
      elif echo "$OUT" | grep -qiE 'NotAuthenticated|NotAuthorizedOrNotFound'; then
        log "STOP  权限/凭据错误:"
        echo "$OUT" | tail -3 | tee -a "$LOG"
        notify "蹲机中止" "凭据或权限错误"
        exit 3
      elif echo "$OUT" | grep -qiE 'TooManyRequests|Throttl'; then
        log "WRAP  API 限流, 睡 300s"
        sleep 300
      else
        log "WARN  未归类错误, 原文最后一行:"
        echo "$OUT" | tail -2 | tee -a "$LOG"
      fi
    done
  done

  [ "$ok" = "1" ] && break

  S=$((INTERVAL + RANDOM % (JITTER + 1)))
  log "本轮没抢到, 睡 ${S}s"
  sleep "$S"
done

[ "$ok" = "1" ] && notify "蹲机完成" "去看实例详情页拿公网 IP"
