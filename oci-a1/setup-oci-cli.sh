#!/usr/bin/env bash
# 装甲骨文官方 CLI(官方源), 然后交互式配凭据
set -euo pipefail
if ! command -v oci >/dev/null; then
  echo "== 装 OCI CLI"
  bash -c "$(curl -fsSL https://raw.githubusercontent.com/oracle/oci-cli/master/scripts/install/install.sh)"
  grep -q 'PATH=$PATH:~/bin' ~/.bashrc 2>/dev/null || echo 'export PATH=$PATH:~/bin' >> ~/.bashrc
  export PATH="$PATH:$HOME/bin"
fi
oci --version
echo
echo "== 配凭据 (准备: User OCID / Tenancy OCID / Region / 已下载的 .pem 私钥)"
oci setup config
echo
echo "== 修私钥权限(这步不做后面全报错)"
PEM=$(grep -oP '(?<=key_file=).*' ~/.oci/config | head -1)
[ -n "$PEM" ] && oci setup repair-file-permissions --file "$PEM"
echo
echo "== 验证"; oci iam region list --output table | head -8
