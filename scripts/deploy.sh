#!/usr/bin/env bash
# ===========================================================================
# NCM 网络设备配置自动备份平台 · 一键部署 / 运维脚本
# 版本: 1.2.4    统一安装根: /opt/oxidized-backup
#
# 用法: deploy.sh <命令> [选项]
#   install     全新安装或幂等重装（默认命令）；加载离线镜像 -> 初始化目录 -> 启动
#   upgrade     只更新代码/文档并重启服务（数据不动）
#   start|stop|restart|status|check     服务生命周期与健康检查
#   backup      打包 config + data + app 到 backup/<时间戳>/
#   restore <备份目录|备份包>            停止服务后恢复数据（会先自动做一次安全备份）
#   uninstall   停止并移除容器；加 --purge 才删除安装根（需二次确认）
#
# 选项:
#   --root DIR      安装根目录，默认 /opt/oxidized-backup
#   --pkg  DIR      离线包内容目录，默认取本脚本上级目录
#   --no-images     跳过离线镜像加载（镜像已在本机时使用）
#   --purge         uninstall 时连同数据目录一起删除
#   --admin-pass P  首次安装时指定 admin 初始密码（默认 Admin@123）
#
# 端口可选项: Oxidized Web 8888 默认不暴露到宿主机；在 app/.env 里设置
#             OXIDIZED_WEB_PORT=8888（或自定义端口）后执行 install 即自动叠加 override 文件。
#
# 示例:
#   ./install.sh                                  # 用离线包全新安装
#   ./deploy.sh install --root /data/oxidized-backup --admin-pass 'My@Pass123'
#   /opt/oxidized-backup/scripts/deploy.sh status
#   /opt/oxidized-backup/scripts/deploy.sh backup
# ===========================================================================
set -euo pipefail

PLATFORM_VERSION="1.2.4"
OXIDIZED_IMAGE="oxidized/oxidized:1.0.0"
MANAGER_IMAGE="ncm/oxidized-manager:${PLATFORM_VERSION}"
DEFAULT_ROOT="/opt/oxidized-backup"

ROOT="${DEFAULT_ROOT}"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PKG="$(dirname "$SCRIPT_DIR")"
CMD="install"
PURGE=0
NO_IMAGES=0
ADMIN_PASS=""
RESTORE_SRC=""

usage() { sed -n '2,28p' "$0" | sed 's/^# \{0,1\}//'; }

log()  { printf '\033[1;36m[部署]\033[0m %s\n' "$*"; }
ok()   { printf '\033[1;32m[ OK ]\033[0m %s\n' "$*"; }
warn() { printf '\033[1;33m[警告]\033[0m %s\n' "$*"; }
die()  { printf '\033[1;31m[错误]\033[0m %s\n' "$*" >&2; exit 1; }

# ---------- 参数 ----------
[[ $# -gt 0 && "$1" != --* ]] && { CMD="$1"; shift; }
while [[ $# -gt 0 ]]; do
  case "$1" in
    --root) ROOT="${2:-}"; shift 2 ;;
    --pkg) PKG="${2:-}"; shift 2 ;;
    --no-images) NO_IMAGES=1; shift ;;
    --purge) PURGE=1; shift ;;
    --admin-pass) ADMIN_PASS="${2:-}"; shift 2 ;;
    -h|--help) usage; exit 0 ;;
    *) [[ "$CMD" == "restore" && -z "$RESTORE_SRC" ]] && { RESTORE_SRC="$1"; shift; } || die "未知参数: $1" ;;
  esac
done
ROOT="${ROOT%/}"
PKG="$(cd "$PKG" 2>/dev/null && pwd)" || die "离线包目录不存在: $PKG"
COMPOSE_DIR="$ROOT/app"
ENV_FILE="$COMPOSE_DIR/.env"

# 全局初始化：读取已有配置 + 探测 compose 命令（status/backup 等不经 preflight 也需要）
if [[ -f "$ENV_FILE" ]]; then set -a; . "$ENV_FILE"; set +a; fi
if docker compose version >/dev/null 2>&1; then DC="docker compose"
elif command -v docker-compose >/dev/null 2>&1; then DC="docker-compose"
else DC="docker compose"; fi

# ---------- 基础函数 ----------
# 默认只加载主 compose；.env 里设置 OXIDIZED_WEB_PORT 后才叠加端口暴露的 override 文件
compose() {
  local files=(-f docker-compose.yml)
  [[ -n "${OXIDIZED_WEB_PORT:-}" ]] && files+=(-f docker-compose.web.yml)
  (cd "$COMPOSE_DIR" && ${DC} "${files[@]}" "$@")
}
need_cmd() { command -v "$1" >/dev/null 2>&1 || die "缺少命令: $1"; }

preflight() {
  log "检查运行环境..."
  [[ $EUID -eq 0 ]] || die "请用 root 执行（需要写 $ROOT、加载镜像、装 Zabbix Agent 配置）"
  need_cmd docker
  docker info >/dev/null 2>&1 || die "Docker 守护进程不可用：systemctl start docker"
  need_cmd tar; need_cmd curl
  local ports=("${MANAGER_PORT:-8080}")
  [[ -n "${OXIDIZED_WEB_PORT:-}" ]] && ports+=("${OXIDIZED_WEB_PORT}")
  for p in "${ports[@]}"; do
    if command -v ss >/dev/null 2>&1; then used="$(ss -lnt 2>/dev/null | awk -v p=":$p" '$4 ~ p"$" {print}')"
    elif command -v netstat >/dev/null 2>&1; then used="$(netstat -lnt 2>/dev/null | awk -v p=":$p" '$4 ~ p"$" {print}')"
    else used=""; fi
    if [[ -n "$used" ]] && ! docker ps --format '{{.Ports}}' | grep -q ":$p->"; then
      warn "端口 $p 已被占用，若非本平台服务请先释放：$used"
    fi
  done
  local avail; avail="$(df -Pm "$ROOT" 2>/dev/null | awk 'NR==2{print $4}' || echo 99999)"
  [[ "$avail" =~ ^[0-9]+$ ]] && (( avail < 800 )) && warn "$ROOT 所在分区仅剩 ${avail}MB，镜像加载可能需要更多空间"
  ok "Docker $(${DC} version --short 2>/dev/null || echo OK) / 安装根 $ROOT"
}

load_images() {
  (( NO_IMAGES )) && { log "跳过镜像加载（--no-images）"; return; }
  if docker image inspect "$MANAGER_IMAGE" >/dev/null 2>&1 && docker image inspect "$OXIDIZED_IMAGE" >/dev/null 2>&1; then
    ok "两个运行镜像均已在本机，跳过镜像加载"; return
  fi
  log "加载离线镜像..."
  local n=0 f ref missing=0
  shopt -s nullglob
  for f in "$PKG"/images/*.tar.gz "$PKG"/images/*.tar "$PKG"/images/*.tgz; do
    [[ -f "$f" ]] || continue
    n=$((n+1))
    log "  docker load -i $(basename "$f")  ($(du -h "$f" | cut -f1))"
    docker load -i "$f" >/dev/null || die "镜像加载失败: $f"
  done
  shopt -u nullglob
  (( n == 0 )) && warn "未在 $PKG/images/ 找到离线镜像文件"
  for ref in "$MANAGER_IMAGE" "$OXIDIZED_IMAGE"; do
    if docker image inspect "$ref" >/dev/null 2>&1; then ok "  镜像就绪 $ref"
    else warn "  镜像仍缺失 $ref（本机需可拉取或补齐 images/ 包）"; missing=1; fi
  done
  return 0
}

init_dirs() {
  log "初始化目录结构 $ROOT ..."
  mkdir -p "$ROOT"/{app/templates,config,data/{archive,exports,reports},docs,monitor,scripts,images,backup}
  # 可分发代码/文档/脚本：允许覆盖（upgrade 场景）；在已安装机器上 PKG==ROOT 时跳过
  if [[ "$PKG" != "$ROOT" ]]; then
    for d in app docs monitor scripts; do
      [[ -d "$PKG/$d" ]] && cp -a "$PKG/$d/." "$ROOT/$d/"
    done
  else
    log "  就地运维模式（包目录=安装根），代码文件保持原样"
  fi
  # 运行数据：仅在缺失时放模板，绝不覆盖现有数据
  if [[ -d "$PKG/templates/config" ]]; then
    local f
    for f in "$PKG/templates/config"/*; do
      [[ -e "$f" ]] || continue
      local b="$(basename "$f")"
      [[ -e "$ROOT/config/$b" ]] || cp -a "$f" "$ROOT/config/$b"
    done
  fi
  [[ -f "$ROOT/config/config" ]] || die "缺少 oxidized 主配置模板 templates/config/config"
  [[ -f "$ROOT/config/router.db" ]] || printf '# Oxidized 设备清单  格式：设备名:管理IP:模型:账号组\n# 由管理页面维护，请勿手工修改\n' > "$ROOT/config/router.db"
  # Git 版本库（oxidized 输出仓库）空骨架
  if [[ ! -d "$ROOT/config/configs.git" ]]; then
    mkdir -p "$ROOT/config/configs.git"/{objects/info,objects/pack,refs/heads,refs/tags,hooks,info}
    printf 'ref: refs/heads/master\n' > "$ROOT/config/configs.git/HEAD"
    printf '[core]\n\tbare = true\n\trepositoryformatversion = 0\n\tfilemode = true\n[user]\n\tname = Oxidized\n\temail = oxidized@example.com\n' > "$ROOT/config/configs.git/config"
    printf 'Oxidized configuration repository\n' > "$ROOT/config/configs.git/description"
    printf '' > "$ROOT/config/configs.git/objects/info/.gitkeep"
    printf '' > "$ROOT/config/configs.git/refs/heads/.gitkeep"
  fi
  # 权限：两个容器统一用 UID/GID 30000
  chown -R 30000:30000 "$ROOT/config" "$ROOT/data" "$ROOT/scripts" 2>/dev/null || true
  chmod 755 "$ROOT/scripts"/*.sh "$ROOT/scripts"/*.rb 2>/dev/null || true
  chmod 700 "$ROOT/config/configs.git" 2>/dev/null || true
  ok "目录就绪：$(find "$ROOT" -maxdepth 1 -mindepth 1 -type d | wc -l) 个一级目录"
}

gen_env() {
  if [[ -f "$ENV_FILE" ]]; then
    # shellcheck disable=SC1090
    set -a; . "$ENV_FILE"; set +a
    ok "沿用已有配置 $ENV_FILE"
    return
  fi
  log "生成 $ENV_FILE ..."
  local secret
  if command -v openssl >/dev/null 2>&1; then secret="$(openssl rand -hex 24)"
  else secret="$(od -An -tx1 -N24 /dev/urandom | tr -d ' \n')"; fi
  local pass="${ADMIN_PASS:-${MANAGER_PASS:-Admin@123}}"
  local ip; ip="$(hostname -I 2>/dev/null | awk '{print $1}')"; ip="${ip:-127.0.0.1}"
  cat > "$ENV_FILE" <<EOF
# 由 deploy.sh 生成于 $(date '+%F %T')，请勿提交到公开仓库
NCM_ROOT=$ROOT
MANAGER_VERSION=$PLATFORM_VERSION
MANAGER_USER=${MANAGER_USER:-admin}
MANAGER_PASS=$pass
MANAGER_SECRET=$secret
MANAGER_PORT=${MANAGER_PORT:-8080}
# 默认不对外暴露 Oxidized Web（管理端经 compose 内网 http://oxidized:8888 访问）。
# 需要直接访问 Oxidized Web 时取消下行注释，可改成任意未被占用的宿主端口：
# OXIDIZED_WEB_PORT=8888
# 对外可达地址（Zabbix 宏 {\$NCM.URL} / 一键启用脚本用），多网卡时可手工改
NCM_PUBLIC_HOST=${NCM_PUBLIC_HOST:-$ip:${MANAGER_PORT:-8080}}
EOF
  chmod 600 "$ENV_FILE"
  # shellcheck disable=SC1090
  set -a; . "$ENV_FILE"; set +a
  ok "已生成随机 MANAGER_SECRET，初始管理员 ${MANAGER_USER:-admin} / $pass"
}

install_zabbix_agent() {
  local d="/etc/zabbix/zabbix_agentd.d"
  [[ -d "$d" && -f "$ROOT/monitor/ncm_backup.conf" ]] || return 0
  sed "s#/opt/oxidized-backup#$ROOT#g" "$ROOT/monitor/ncm_backup.conf" > "$d/ncm_backup.conf"
  systemctl restart zabbix-agent2 >/dev/null 2>&1 || systemctl restart zabbix-agent >/dev/null 2>&1 || true
  ok "已安装 Zabbix Agent UserParameter: $d/ncm_backup.conf"
}

compose_up() {
  log "启动容器（不触发构建，使用离线镜像）..."
  compose up -d --no-build || die "docker compose up 失败，检查: $COMPOSE_DIR/docker-compose.yml 与 $ENV_FILE"
}

health() {
  log "健康检查..."
  local i=0 mport="${MANAGER_PORT:-8080}" oport="${OXIDIZED_WEB_PORT:-}" mc oc
  for i in $(seq 1 30); do
    mc="$(curl -s -o /dev/null -w '%{http_code}' --max-time 2 "http://127.0.0.1:$mport/login" || echo 000)"
    if [[ -n "$oport" ]]; then
      oc="$(curl -s -o /dev/null -w '%{http_code}' --max-time 2 "http://127.0.0.1:$oport/" || echo 000)"
    else
      # 未暴露宿主端口时，从管理容器内经 compose 内网探测 Oxidized Web
      oc="$(docker exec oxidized-manager curl -s -o /dev/null -w '%{http_code}' --max-time 2 http://oxidized:8888/ 2>/dev/null || echo 000)"
    fi
    [[ "$mc" == 200 && ( "$oc" == 200 || "$oc" == 302 ) ]] && break
    sleep 2
  done
  compose ps
  [[ "$mc" == 200 ]] || die "管理页面未就绪 (HTTP $mc)，查看日志: docker logs oxidized-manager"
  [[ "$oc" == 200 || "$oc" == 302 ]] || die "Oxidized 未就绪 (HTTP $oc)，查看日志: docker logs oxidized"
  ok "管理页面 http://$(hostname -I 2>/dev/null | awk '{print $1}' || echo 127.0.0.1):$mport  (HTTP $mc)"
  if [[ -n "$oport" ]]; then ok "Oxidized Web http://127.0.0.1:$oport  (HTTP $oc)"
  else ok "Oxidized 内网 8888 可达 (HTTP $oc)，宿主端口默认未暴露"; fi
}

do_install() {
  preflight
  load_images
  init_dirs
  gen_env
  install_zabbix_agent
  compose_up
  health
  local oxline="默认不暴露宿主端口；如需访问，在 .env 设置 OXIDIZED_WEB_PORT 后执行 deploy.sh install"
  [[ -n "${OXIDIZED_WEB_PORT:-}" ]] && oxline="http://<本机IP>:${OXIDIZED_WEB_PORT}（自定义暴露端口）"
  cat <<EOF

----------------------------------------------------------------------
 部署完成  v${PLATFORM_VERSION}
 安装根   : ${ROOT}
 管理页面 : http://<本机IP>:${MANAGER_PORT:-8080}   初始账号 ${MANAGER_USER:-admin} / ${MANAGER_PASS:-Admin@123}
 Oxidized : ${oxline}
 配置文件 : ${ENV_FILE}  （改端口/密码后执行 deploy.sh install）
 运维命令 : ${ROOT}/scripts/deploy.sh status|backup|restore|upgrade|uninstall
 教程     : ${ROOT}/docs/DEPLOY.md
 提醒     : 首次登录请立刻修改 admin 密码，并填写 config/config 里的设备账号组密码
----------------------------------------------------------------------
EOF
}

do_backup() {
  local ts out
  ts="$(date +%Y%m%d-%H%M%S)"; out="$ROOT/backup/$ts"
  mkdir -p "$out"
  log "备份到 $out ..."
  compose stop >/dev/null 2>&1 || true
  tar czf "$out/config.tgz" -C "$ROOT" config
  tar czf "$out/data.tgz"   -C "$ROOT" data
  tar czf "$out/app.tgz"    -C "$ROOT" app
  cp -a "$ENV_FILE" "$out/.env" 2>/dev/null || true
  compose start >/dev/null 2>&1 || true
  { echo "NCM 平台备份 v${PLATFORM_VERSION}  $(date '+%F %T')"; echo "ROOT=$ROOT";
    echo "MANAGER_IMAGE=$MANAGER_IMAGE"; echo "OXIDIZED_IMAGE=$OXIDIZED_IMAGE";
    sha256sum "$out"/*.tgz; } > "$out/MANIFEST.txt"
  ok "备份完成：$(du -sh "$out" | cut -f1)  清单 $out/MANIFEST.txt"
}

do_restore() {
  [[ -n "$RESTORE_SRC" ]] || die "用法: deploy.sh restore <备份目录|备份包>"
  local src="$RESTORE_SRC" tmp=""
  if [[ -f "$src" ]]; then
    tmp="$(mktemp -d /tmp/ncm-restore.XXXXXX)"; tar xzf "$src" -C "$tmp"
    src="$(find "$tmp" -name MANIFEST.txt -printf '%h\n' | head -1)"
    [[ -n "$src" ]] || die "备份包内未找到 MANIFEST.txt"
  fi
  [[ -f "$src/config.tgz" && -f "$src/data.tgz" ]] || die "备份目录缺少 config.tgz / data.tgz: $src"
  log "恢复前自动做一次安全备份..."; do_backup
  compose stop >/dev/null 2>&1 || true
  tar xzf "$src/config.tgz" -C "$ROOT"
  tar xzf "$src/data.tgz"   -C "$ROOT"
  [[ -f "$src/app.tgz" ]] && tar xzf "$src/app.tgz" -C "$ROOT"
  chown -R 30000:30000 "$ROOT/config" "$ROOT/data"
  compose up -d --no-build
  health
  [[ -n "$tmp" ]] && rm -rf "$tmp"
  ok "恢复完成：$src"
}

do_uninstall() {
  log "停止并移除容器..."
  compose down 2>/dev/null || true
  if (( PURGE )); then
    warn "即将删除整个安装根及全部数据：$ROOT"
    printf '确认请输入 YES: '; read -r ans
    [[ "$ans" == "YES" ]] || die "已取消，数据保留在 $ROOT"
    rm -rf "$ROOT"
    ok "已删除 $ROOT"
  else
    ok "容器已移除，数据保留在 $ROOT（如需彻底删除加 --purge）"
  fi
}

# ---------- 主流程 ----------
case "$CMD" in
  install)   do_install ;;
  upgrade)   preflight; load_images; init_dirs; gen_env; compose_up; health; ok "升级完成 v${PLATFORM_VERSION}" ;;
  start)     compose start; health ;;
  stop)      compose stop ;;
  restart)   compose restart; health ;;
  status)    compose ps; echo; docker ps --filter name=oxidized --format 'table {{.Names}}\t{{.Status}}\t{{.Ports}}' ;;
  check)     health ;;
  backup)    do_backup ;;
  restore)   do_restore ;;
  uninstall) do_uninstall ;;
  -h|--help|help) usage ;;
  *) die "未知命令: $CMD（执行 $0 --help 查看用法）" ;;
esac
