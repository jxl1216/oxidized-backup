# oxidized-backup · 网络设备配置自动备份平台

基于 **Oxidized** 的配置采集引擎 + 自研 Flask 管理端，提供网络设备配置的自动备份、版本对比、
归档保留、资产清单、批量导入、告警通知、Zabbix 监控、AI 变更分析与离线一键部署。

- 采集端：`oxidized/oxidized:1.0.0`（Ruby，Git 版本库输出）
- 管理端：`ncm/oxidized-manager:1.2.4`（Python 3.12-slim + Flask 3.0.3 + ldap3 2.9.1 + SQLite）
- 统一安装根：`/opt/oxidized-backup/`
- 端口：管理页面 `8080` 是**默认唯一的对外端口**；Oxidized Web 容器内 `8888` 默认不暴露，管理端经 compose 内网访问

## 功能概览

| 模块 | 能力 |
|---|---|
| 设备清单 | 分组树、Excel/CSV 导入、批量编辑/删除、Zabbix 风格主机克隆 |
| 配置管理 | Git 版本对比、归档快照、保留策略（份数/天数）、编码导出 |
| 资产工作台 | 设备详情页三栏（导航 / 资产树 / 资产列表），11 个可自定义列、CSV 导出 |
| 系统配置 | 统一入口：归档、监控、通知（邮件/飞书/企微/钉钉/Webhook）、AI、LDAP/AD、Syslog、FTP |
| 数据与存储 | SQLite WAL 主存储，JSON 冷备镜像，一键备份/恢复，数据存储备份到 FTP |
| 监控 | Zabbix HTTP agent 模板、LLD 自动发现、指标数据面、UserParameter 外部检查 |
| 权限 | 角色与权限点、本地账号、LDAP/AD 域账号导入与授权 |
| 运维 | 一键离线部署脚本、健康检查、一致性备份、目录规范、完整中文教程 |

## 快速开始

### 1. 准备镜像

本仓库**不包含** Docker 镜像文件（合计 203 MB）。任选一种方式准备 `images/` 下的离线包，
或让目标机具备拉取镜像的网络条件：

```bash
# 方式 A（推荐）：从 Releases 的 v1.2.4 附件下载完整离线部署包
#   oxidized-backup-offline-1.2.4.tar.gz，解压后把 images/*.docker.tar.gz 拷进本目录 images/
# 方式 B：在已部署机器上重新导出
docker save ncm/oxidized-manager:1.2.4 | gzip -1 > images/ncm-oxidized-manager-1.2.4.docker.tar.gz
docker save oxidized/oxidized:1.0.0  | gzip -1 > images/oxidized-1.0.0.docker.tar.gz
# 方式 C：目标机能联网时先拉取两个镜像，安装时加 --no-images
```

镜像清单与校验值见 [Releases](../../releases) 的 v1.2.4 说明与 [images/README.md](images/README.md)。

### 2. 一键安装（目标机 root）

```bash
git clone https://github.com/jxl1216/oxidized-backup.git
cd oxidized-backup
./install.sh
```

可选参数：

```bash
./install.sh --root /data/ncm              # 自定义安装根
./install.sh --admin-pass 'My@Pass123'     # 自定义 admin 初始密码
./install.sh --no-images                   # 镜像已在本机时跳过加载
```

默认初始账号 `admin / Admin@123`，**首次登录请立即修改**。

### 3. 安装后必做

1. 修改 admin 密码；
2. 编辑 `/opt/oxidized-backup/config/config` 的 `groups:`，把 `<设备只读账号>` / `<设备密码>`
   占位符换成真实设备登录口令；
3. 在「设备清单」页导入 Excel/CSV 设备清单（`router.db` 由页面维护，不要手改）；
4. 需要改端口/口令时编辑 `app/.env` 后执行 `scripts/deploy.sh install`（幂等，会重建容器）。

### 4. 可选：暴露 Oxidized Web

默认 8888 不映射到宿主机，减少对外暴露面，且不影响管理端的对比/采集接口
（管理端始终经 compose 内网 `http://oxidized:8888` 访问）。如需直接打开 oxidized-web：

```bash
# 在 app/.env 增加一行（端口可自定义，如 8889）
OXIDIZED_WEB_PORT=8888
/opt/oxidized-backup/scripts/deploy.sh install
```

`deploy.sh` 会自动叠加 `app/docker-compose.web.yml`（只声明 oxidized 的 ports）；
删除该行再执行一次 `install` 即恢复不暴露。详见 [docs/DEPLOY.md 第 17.5 节](docs/DEPLOY.md)。

## 目录结构

```
/opt/oxidized-backup/
├── app/         源码、Dockerfile、参数化 compose、页面模板、.env
├── config/      Oxidized 配置、router.db、ncm.db、configs.git、冷备 JSON、采集模型
├── data/        archive/ exports/ reports/
├── scripts/     deploy.sh（一键部署/运维）、backup.sh、归档钩子
├── monitor/     Zabbix 采集脚本、UserParameter 配置
├── docs/        部署教程、目录规范、Zabbix 指南与模板
├── images/      离线镜像包（分发用，运行时不挂载）
└── backup/      一致性备份与历史 .bak
```

仓库与安装根的映射：

| 仓库路径 | 安装后位置 | 说明 |
|---|---|---|
| `install.sh`, `scripts/` | 安装根 `scripts/` | 一键部署与运维入口 |
| `app/` | 安装根 `app/` | 源码只读挂载进容器；`docker-compose.web.yml` 为可选端口覆盖 |
| `docs/`, `monitor/` | 同名目录 | 文档与监控脚本 |
| `templates/config/` | 安装根 `config/` | **仅在文件缺失时**放置纯净模板，绝不覆盖现有数据 |
| `images/` | 不复制 | `docker load -i` 加载后即完成使命 |

完整规范见 [docs/目录规范.md](docs/目录规范.md)，完整教程见 [docs/DEPLOY.md](docs/DEPLOY.md)
（第 2 章离线一键部署、第 17 章目录规整与离线包）。

## 运维命令

```bash
cd /opt/oxidized-backup
scripts/deploy.sh status|check|restart|upgrade|backup|restore <目录>|uninstall
```

`deploy.sh` 流程：环境检查 → 离线镜像加载 → 目录初始化 → 生成 `app/.env`（随机密钥）
→ 安装 Zabbix Agent UserParameter → `docker compose up -d --no-build` → 健康检查。
`install` 幂等，已有 `.env` / `config/` / `data/` 一律保留。

## 安全说明

仓库**不含任何现场运行数据**：`ncm.db`、`users.json`、`system_config.json`（含 Zabbix Token）、
`configs.git` 历史、设备清单、设备口令、`.env` 全部被 `.gitignore` 排除，配置模板中的口令均为占位符。

- `app/.env` 由 `deploy.sh` 生成，权限 600，内含随机 `MANAGER_SECRET` 与初始口令；
- `config/` 与 `data/` 属主 `30000:30000`，两个容器 UID 一致；
- 默认 `Admin@123` 是弱口令，仅用于首次登录，务必立即修改；
- `NCM_PUBLIC_HOST` 可配置对外可达地址，用于 Zabbix 宏 `{$NCM.URL}` 与一键启用脚本；
- 默认只发布管理页面 8080，Oxidized Web 8888 不暴露，按需用 `OXIDIZED_WEB_PORT` 开启。

## 版本

`v1.2.4` — 目录规整版：统一安装根、参数化 compose、一键部署脚本、离线分发包、
设备详情三栏资产工作台。镜像版本由 `app/.env` 的 `MANAGER_VERSION` 与 compose 默认值控制。
