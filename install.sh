#!/usr/bin/env bash
# NCM 网络设备配置自动备份平台 · 离线一键安装入口
# 用法：解压离线包后，以 root 执行  ./install.sh  [选项]
# 详细命令见 scripts/deploy.sh --help
set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
exec "$HERE/scripts/deploy.sh" install --pkg "$HERE" "$@"
