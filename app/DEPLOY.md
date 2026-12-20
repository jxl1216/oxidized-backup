# NCM 网络设备配置自动备份平台 · 部署与使用教程

> 适用版本：**oxidized/oxidized:1.0.0 + ncm/oxidized-manager:1.2.4**（v1.2.4 三栏资产工作台：设备详情页内三栏；功能基线同 v1.2.0~1.2.3）
> 参考环境：CentOS/RHEL 系 + Docker 29 / Compose v5（离线包不依赖特定主机，可装到任意 Linux 主机）
> 文档日期：2026-12-20

---

## 1. 架构总览

```
浏览器 ──► :8080  oxidized-manager (Flask + SQLite)  ──► oxidized:8888（compose 内网）
                    │  设备清单/分组/对比/归档/系统配置          │  采集/写 Git/Web
                    │  告警通知/AI 分析/审计/Zabbix 指标         │
                    └──────── 共享挂载 ────────────────────────┘
                         /opt/oxidized-backup/config   （router.db、config、configs.git、users.json、
                                            roles.json、system_config.json、ncm.db、logs/）
                         /opt/oxidized-backup/data/archive （gz 归档快照）
                         /opt/oxidized-backup/scripts  （Ruby 归档钩子）

Zabbix Agent ──UserParameter──► /opt/oxidized-backup/monitor/zabbix_ncm.py ──► :8080/api/monitor/*
Zabbix Server ──模板 NCM-Backup-Monitor──► 监控项 / 自动发现 / 触发器
```

| 组件 | 版本 | 端口 | 说明 |
|---|---|---|---|
| oxidized | `oxidized/oxidized:1.0.0` | 容器内 8888（默认不暴露宿主端口） | 采集、Git 输出、oxidized-web 0.19.0 |
| manager | `ncm/oxidized-manager:1.1.0` | 8080 | 管理页面；Python 3.12-slim + Flask 3.0.3 + ldap3 2.9.1 |
| SQLite | 3.46（Python 内置） | — | `/opt/oxidized-backup/config/ncm.db`，WAL 模式 |
| Zabbix | 8.0.0 | 80 / 10050 / 10051 | 本机已装，模板已关联到 `Zabbix server` 主机 |

**关键目录**

v1.2.4 目录规整后统一到 `/opt/oxidized-backup/`，按「代码 / 配置 / 数据 / 脚本 / 监控 / 文档 / 镜像 / 备份」分层，`/opt/` 下不再有项目散落条目与兼容软链。完整规范见 `/opt/oxidized-backup/docs/目录规范.md`，也可通过 `GET /api/system/layout` 查看机器上的目录映射。

| 路径 | 内容 |
|---|---|
| `/opt/oxidized-backup/app/` | compose、Dockerfile、`app.py`、`ncm_ext.py`、`ncm_ext2.py`、`templates/`、`.gitconfig-root`、`DEPLOY.md` |
| `/opt/oxidized-backup/config/` | `router.db`、`config`、`configs.git`、`users.json`、`roles.json`、`system_config.json`、`ncm.db`、`logs/syslog.jsonl` |
| `/opt/oxidized-backup/data/archive/` | 每台设备 `current.cfg.gz` + `v1...vN.cfg.gz` |
| `/opt/oxidized-backup/scripts/` | `deploy.sh`（一键部署/运维）、`backup.sh`、`rotate_last5.rb` |
| `/opt/oxidized-backup/monitor/` | `zabbix_ncm.py`、`zabbix_setup.py`、`ncm_backup.conf` |
| `/opt/oxidized-backup/docs/` | 本教程、`目录规范.md`、`zabbix_guide.md`、`zabbix_template.json` |
| `/opt/oxidized-backup/images/` | 离线镜像 `docker save` 包与 sha256（分发用，运行时不挂载） |
| `/opt/oxidized-backup/backup/` | `deploy.sh backup` 输出与 `history/` 历史 .bak |
| `/etc/zabbix/zabbix_agentd.d/ncm_backup.conf` | Zabbix UserParameter 定义 |

所有可配置项集中在 `app/.env`（`NCM_ROOT`、`MANAGER_PORT`、`MANAGER_PASS`、`MANAGER_SECRET`、`MANAGER_VERSION`、`NCM_PUBLIC_HOST`，以及可选的 `OXIDIZED_WEB_PORT`），由 `deploy.sh` 生成；`docker-compose.yml` 的宿主机挂载一律写成 `${NCM_ROOT}/...`，因此可把整套系统安装到其它目录。

---

## 2. 全新部署（离线一键安装，推荐）

### 2.1 前置条件

- root 权限；Docker 29+ / Compose v2（`docker compose version`）
- 8080 未占用（Oxidized Web 8888 默认不暴露，无需放行）；关闭或放行 firewalld
- **不需要外网**：源码、文档、两个 Docker 镜像都在离线包内
- 目标机磁盘：镜像解压后约 1.5~2 GB（`docker images` 两个镜像合计 942 MB）

获取 `oxidized-backup-offline-1.2.4.tar.gz` 与 `SHA256SUMS`，拷到目标机任意目录。

### 2.2 一键安装

```bash
sha256sum -c SHA256SUMS                      # 可选：校验包完整性
tar -xzf oxidized-backup-offline-1.2.4.tar.gz
cd oxidized-backup-offline-1.2.4
./install.sh
```

脚本会依次输出：环境检查 → 离线镜像加载 → 目录初始化 → 生成 `.env`（随机密钥）
→ 安装 Zabbix Agent UserParameter（若目标机装了 Zabbix）→ 启动容器 → 健康检查，
最后打印访问地址与初始账号：

```
部署完成  v1.2.4
安装根   : /opt/oxidized-backup
管理页面 : http://<本机IP>:8080   初始账号 admin / Admin@123
Oxidized : 默认不暴露宿主端口；如需访问，在 .env 设置 OXIDIZED_WEB_PORT 后执行 deploy.sh install
```

常用可选参数：

```bash
./install.sh --root /data/ncm              # 装到别的目录
./install.sh --admin-pass 'My@Pass123'     # 自定义 admin 初始密码
./install.sh --no-images                   # 镜像已在本机时跳过加载
```

`install` 是**幂等**的：已有 `.env`、`config/`、`data/` 一律不覆盖，可在运行中的机器上重复执行。

### 2.3 install.sh 做了什么

| 步骤 | 动作 | 数据安全性 |
|---|---|---|
| preflight | 检查 root、Docker、Compose、端口、磁盘 | 只读 |
| load_images | `docker load -i images/*.tar.gz`；镜像已存在则跳过 | 只读镜像层 |
| init_dirs | 建 8 个一级目录；复制 `app/docs/monitor/scripts`；仅缺文件时放 `templates/config` 模板 | **不覆盖任何运行数据** |
| gen_env | 生成 `app/.env`（600），含 `openssl rand -hex 24` 随机 `MANAGER_SECRET` | 已有则不重建 |
| zabbix agent | 复制 `monitor/ncm_backup.conf` 到 `/etc/zabbix/zabbix_agentd.d/` 并重启 Agent | 幂等 |
| compose up | `docker compose up -d --no-build`，使用离线镜像，不触发联网构建 | — |
| health | 轮询 `:8080/login`=200、Oxidized `http://oxidized:8888`=200/302（从管理容器内探测；若已暴露则直接测宿主端口），最多 60 秒 | 只读 |

容器内路径固定不随安装根变化：`config/config` 里的
`hooks.keep_last5.cmd: /opt/oxidized-scripts/rotate_last5.rb` 是**容器内路径**，不要改成宿主机路径。

### 2.4 安装后必做

1. 登录管理页面，**立刻修改 admin 密码**（用户管理 → 修改密码）。
2. 编辑 `/opt/oxidized-backup/config/config` 的 `groups:`，把 `<设备只读账号>` / `<设备密码>`
   占位符换成真实设备登录口令（离线包内不含任何现场口令）。
3. 在「设备清单」页用 Excel/CSV 导入设备，或手工新增；`router.db` 由页面维护，不要手改。
4. 如需改端口/口令：编辑 `app/.env` 后执行 `deploy.sh install`（幂等，会重建容器）；
   默认只发布管理页面，**Oxidized Web 8888 不暴露**。需要直接访问 Oxidized Web 时，在 `.env` 加一行
   `OXIDIZED_WEB_PORT=8888`（可换任意空闲宿主端口）再执行 `deploy.sh install`，`deploy.sh` 会自动叠加
   `docker-compose.web.yml`；删除该行并再次 `install` 即恢复不暴露。
5. 可选：系统配置里启用通知、AI 分析、Zabbix 监控、Syslog、FTP 异地备份。

### 2.5 运维命令速查

```bash
cd /opt/oxidized-backup
scripts/deploy.sh status                  # 容器状态
scripts/deploy.sh check                   # 健康检查
scripts/deploy.sh restart                 # 只改源码后重启（数据不动）；改 .env 请用 install
scripts/deploy.sh upgrade                 # 只更新代码并重启
scripts/deploy.sh backup                  # 一致性备份到 backup/<时间戳>/，含 MANIFEST.txt + sha256
scripts/deploy.sh restore backup/<时间戳> # 从备份恢复（恢复前自动再做一次安全备份）
scripts/deploy.sh uninstall               # 移除容器，保留数据；--purge 才删安装根
```

`backup.sh` 保留为兼容旧定时任务的入口，内部调用 `deploy.sh backup`。

### 2.6 从旧环境迁移 / 自定义安装根

旧版（`/opt/ncm` + 6 条 `/opt/oxidized-*` 软链）数据可直接复用：

```bash
mkdir -p /opt/oxidized-backup
cp -a /opt/ncm/config /opt/ncm/data /opt/oxidized-backup/   # 只搬数据，不搬旧代码
./install.sh                                                # 用新包重建代码与 .env
```

安装根不是默认路径时，compose 通过 `.env` 的 `NCM_ROOT` 自动适配所有宿主机挂载；
Zabbix Agent 的 UserParameter 也会按 `--root` 值自动改写。

---

## 3. 版本控制、升级与回滚

| 操作 | 命令 |
|---|---|
| 查看版本 | `docker image inspect ncm/oxidized-manager:1.1.0 --format '{{json .Config.Labels}}'` |
| 升级 manager | 改 `image:` 与 `APP_VERSION` 版本号 → `cd /opt/oxidized-backup/app && docker compose up -d --build` |
| 升级 oxidized | 改 `image: oxidized/oxidized:<tag>` → `docker compose up -d oxidized` |
| 只改源码 | 替换 `/opt/oxidized-backup/app/app.py`、`ncm_ext.py`、`ncm_ext2.py`、`templates/` 后 `cd /opt/oxidized-backup/app && docker compose restart manager`（只读挂载，无需 rebuild） |
| 回滚 | 用 `*.bak-*` 备份文件覆盖后 `docker compose restart manager`；镜像回滚改回旧 tag |

升级备份统一放 `/opt/oxidized-backup/backup/` 与 `/opt/oxidized-backup/app/*.YYYYMMDD-HHMMSS.bak`。历史备份文件：`app.py.20261220-v2.bak`、`templates/index.html.20261220-v2.bak`、`docker-compose.yml.20261220-v2.bak`、`Dockerfile.20261220-v2.bak`、`rotate_last5.rb.20261220-v2.bak`，以及更早的 `app.py.bak-20261220`、`config.bak-20261220-v2`。

访问地址：

- 管理页面 <http://<本机IP>:8080>（默认 admin / 你设置的密码）
- Oxidized Web：默认不暴露；按需在 `.env` 设置 `OXIDIZED_WEB_PORT` 后访问 <http://<本机IP>:8888>
- Zabbix 前端 <http://<本机IP>/>（若目标机装有 Zabbix）

---

## 4. 页面功能速查

界面默认 **两列工作台**：左列功能导航（四类分组，点击标题折叠）、右列操作区。
**v1.2.4 起「设备详情」页面内部改为三栏**：左功能导航保持不变、中栏资产目录树、右栏资产信息列表；
点开单个资产后右栏切换为具体详情（详见第 16 章）。其余页面仍为两列，不再有全局中栏。
海量资产的查找另有「🔍 选择资产」弹窗（可搜索名称 / IP / 模型 / 分组路径、左侧按分组缩小范围、每页 50 台、↑↓ 与回车），
设备总览自身保留按分组折叠的树形清单，并在设备数 > 200 时自动切换为扁平分页表格。
所有页面都有独立 URL（hash 路由，如 `#/config/zabbix`、`#/users/ldap`），刷新、前进后退、分享链接都能回到同一页。

| 视图 | 用途 |
|---|---|
| 设备总览 | 设备清单（**复选框批量操作**、**Zabbix 风格主机克隆**、导出清单/选中配置）、树形分组；中列资产树可筛选 |
| 新增设备 / 修改设备 | 单台维护 `router.db` |
| **批量导入** | CSV / Excel 上传 → 备份可用性检查 → 在线二次修改 → 勾选主机 → 导入结果 |
| 配置对比 | unified diff + 任意版本**导出文本**（4 种编码 / LF-CRLF） |
| 版本归档 | gz 快照查看/下载，可导出为纯文本 |
| 设备详情 | 基本信息、账号组只读视图、首次备份 5 项验证 |
| 初始化向导 | 6 个版本化厂商模板、**自定义备份账号（默认 `oxibackuser`）**，只生成命令**预览** |
| 系统状态 | 聚合 Oxidized REST、router.db、Git、归档、审计、采集队列 |
| 告警通知 | 监控事件与渠道投递结果，手动巡检、测试通知 |
| **报表统计** | 设备/模型/账号组/分组分布、变更与告警趋势、健康评分、3 种 CSV 导出 |
| AI 分析 | 变更分析 / 配置体检、风险分级、合规检查、历史报告；**加载可用模型 → 勾选添加 → 分析时切换** |
| 操作审计 | SQLite 审计查询与 CSV 导出（仅管理员） |
| **系统配置 → Zabbix 监控** | 平台数据面一键启用、HTTP 模板下载/直接导入、Zabbix 宏与端点速查、旧版脚本模板下载 |
| **系统配置** | 归档保留、监控与巡检、**Zabbix 监控**、通知渠道、AI、Syslog、FTP 异地备份、数据存储（**备份/恢复**） |
| **账号管理** | 账号列表（**角色下拉 / 手动授权 / 启用禁用**）、**角色配置（权限矩阵）**、**LDAP/AD 域登录（示例配置 + 选择导入用户）** |

---

## 5. 系统配置（统一入口）

所有可调参数集中在 **系统配置** 页，**主存储为 SQLite `ncm.db`**；`/opt/oxidized-backup/config/system_config.json`（`600`，属主 30000）与 `roles.json` 等是自动同步的**冷备镜像**，供宿主机脚本读取。修改后立即生效，无需重启容器。密钥字段在页面上显示为 `***`，保存时原样回传 `***` 表示不修改；只有管理员能保存。

### 5.1 归档保留策略

| 参数 | 默认 | 说明 |
|---|---|---|
| `archive.keep_count` | 6（本次实测改为 4） | 每台设备保留份数：`current.cfg.gz` + `v1...vN`，范围 1~50 |
| `archive.keep_days` | 0（本次改为 30） | 0=不限；>0 时删除 mtime 超期的 `.cfg.gz`，最多 3650 天 |
| `archive.cleanup_on_hook` | true | 每次 post_store 钩子顺带清理 |
| `archive.cleanup_interval` | 3600 | 后台线程定时清理间隔（秒） |
| `retention.audit_days` | 365 | 审计记录保留天数 |
| `retention.alert_days` | 180 | 告警记录保留天数 |
| `retention.metrics_keep` | 2000 | 指标快照保留条数 |

份数与天数**同时生效**：先按 mtime 倒序保留 `keep_count` 份，再删除超过 `keep_days` 的文件；`current.cfg.gz` 作为最新快照不因份数被删。归档钩子 `rotate_last5.rb` 与后台清理共用这份配置，页面「立即按当前策略清理一次」调用 `POST /api/archive/cleanup`。

> 配置版本库 `configs.git` 由 Git 自身管理，不在归档策略范围内；归档是便于下载的压缩快照，二者互补。

### 5.2 监控与 Zabbix

| 参数 | 默认 |
|---|---|
| `monitor.enabled` / `interval` | true / 300 秒 |
| `monitor.stale_hours` | 48 小时无成功采集视为备份超期 |
| `monitor.dedup_minutes` | 60，同事件同对象告警抑制窗口 |
| `monitor.quiet_start` / `quiet_end` | 空（关闭免打扰），格式 HH:MM |
| `zabbix.enabled` / `allow_loopback` / `token` | true / true / 随机 24 位 |

后台线程每 `interval` 秒巡检一次，产生 5 类事件：`collect_failed`、`collect_recovered`、`config_changed`（Git HEAD 变化）、`oxidized_down`、`backup_stale`。事件与投递结果写入 SQLite `alerts` 表，可在「告警通知」页查看；`POST /api/monitor/run` 可手动跑一轮。

只读监控接口（无需登录会话）：

```
GET /api/monitor/metrics     完整指标 JSON
GET /api/monitor/discovery   低级别发现 JSON
GET /api/monitor/device?name=<设备名>    0=未采集 1=正常 2=失败
```

外部调用需带 `?token=<zabbix.token>` 或 `X-NCM-Token` 头；本机/网桥回环（`127.0.0.1`、`172.18.0.1`）按 `allow_loopback` 放行。

### 5.3 通知渠道

支持 **邮件 SMTP / 飞书 / 企业微信 / 钉钉 / 自定义 Webhook**，可多渠道同时启用。在「系统配置 → 通知渠道」逐项填写并勾选订阅事件，然后点「发送测试通知」（强制发送，不受免打扰和去重影响）。

| 渠道 | 关键字段 | 备注 |
|---|---|---|
| email | host, port, username, password, from, to, ssl | 465 用 SSL；收件人逗号分隔 |
| feishu | webhook, secret | 卡片消息；填 secret 自动加签 |
| wecom | webhook, mentioned_list | text 消息，可 @成员 |
| dingtalk | webhook, secret | markdown 消息；填 secret 自动加签（HMAC-SHA256） |
| webhook | url, token | POST JSON，token 放 `X-NCM-Token` |

所有密钥（password / secret / webhook / token / api_key）在 GET 接口里脱敏为 `***`，审计详情也强制脱敏。

### 5.4 AI 分析

| 参数 | 默认 |
|---|---|
| `ai.enabled` | false（只用内置离线规则引擎） |
| `ai.auto_analyze` | false（配置变更时自动分析并附在告警里） |
| `ai.endpoint` / `api_key` / `model` | 空 / 空 / gpt-4o-mini |
| `ai.max_chars` / `timeout` | 12000 / 60 秒 |

- **规则引擎始终可用**：13 类模式（接口 shutdown、ACL/安全策略、路由协议与默认路由、VLAN/trunk、AAA/SSH、NTP/日志/SNMP、弱口令与默认团体字、持久化动作等）+ 合规检查（NTP/日志/SSH/Telnet/SNMP 团体字），输出风险级别、结论、线索、处置建议。
- **大模型可选**：填 OpenAI 兼容 `endpoint` 与 `api_key` 后叠加 LLM 结论（`engine=local+llm`）；接口不可达或未配置时自动降级为 `engine=local`，并标记 `degraded`。本机实测 `api.openai.com` 不通，建议用可访问的国内兼容端点。
- 结果按 `(设备, 版本, 模式)` 缓存在 SQLite，不重复消耗 token；分析报告不登录设备、不改配置。

---

## 6. Zabbix 监控配置

已在本机完成配置，模板 `NCM-Backup-Monitor`（显示名「NCM 网络设备配置备份监控」，templateid 10820）已关联到主机 `Zabbix server`（hostid 10084）。

### 6.1 UserParameter

`/etc/zabbix/zabbix_agentd.d/ncm_backup.conf`：

```
UnsafeUserParameters=1
Timeout=10
UserParameter=ncm.metrics,/usr/bin/python3 /opt/oxidized-backup/monitor/zabbix_ncm.py metrics
UserParameter=ncm.discovery,/usr/bin/python3 /opt/oxidized-backup/monitor/zabbix_ncm.py discovery
UserParameter=ncm.ping,/usr/bin/python3 /opt/oxidized-backup/monitor/zabbix_ncm.py ping
UserParameter=ncm.device.status[*],/usr/bin/python3 /opt/oxidized-backup/monitor/zabbix_ncm.py device "$1"
```

> 设备名可能含 `# @ +`，因此开启 `UnsafeUserParameters`；脚本只把参数放进 `sys.argv`，不拼 shell 命令。
> 令牌从 `system_config.json` 读取（读不到时依靠回环放行），不另存一份密钥。

自检：

```bash
systemctl restart zabbix-agent.service
zabbix_get -s 127.0.0.1 -k ncm.ping
zabbix_get -s 127.0.0.1 -k ncm.metrics
zabbix_get -s 127.0.0.1 -k ncm.discovery
zabbix_get -s 127.0.0.1 -k 'ncm.device.status[SH-AP-G#3FI2-01-ASW-01]'
```

### 6.2 模板内容

- 主项 `ncm.metrics`（Text，1m），9 个 dependent item 用 JSONPath 拆分：`ncm.oxidized.up`、`ncm.devices`、`ncm.collection.ok/bad/unknown`、`ncm.stale`、`ncm.archive.files`、`ncm.alerts.24h`、`ncm.git.head`
- `ncm.ping`（1m）单独采集管理程序可用性
- 发现规则 `ncm.discovery`（5m，宏 `{#DEVNAME}` `{#DEVIP}` `{#MODEL}` `{#GROUP}`），生成 `ncm.device.status[{#DEVNAME}]` 原型，带值映射「0 未采集 / 1 正常 / 2 失败」

| 触发器 | 表达式 | 级别 |
|---|---|---|
| 管理程序不可用 | `last(/NCM-Backup-Monitor/ncm.ping)=0` | Disaster |
| Oxidized 采集服务不可达 | `last(.../ncm.oxidized.up)=0` | Disaster |
| 存在设备采集失败 | `last(.../ncm.collection.bad)>0` | High |
| 设备 {#DEVNAME} 采集失败（原型） | `last(.../ncm.device.status[{#DEVNAME}])=2` | High |
| 存在备份超期设备 | `last(.../ncm.stale)>0` | Warning |
| 近 24 小时告警较多 | `min(.../ncm.alerts.24h,5m)>20` | Information |

模板可幂等重建：

```bash
python3 /opt/oxidized-backup/monitor/zabbix_setup.py
```

> Zabbix 8.0 的 API 用 `Authorization: Bearer <token>`（不再接受 JSON-RPC 的 `auth` 字段），发现规则 API 名为 `discoveryrule.*`（不是 `drule.*`），这些差异已写进脚本。

### 6.3 与内置通知的分工

- **平台内置通知**：邮件/飞书/企微/钉钉/Webhook，事件粒度细（单台设备失败/恢复、Git 变更），带去重与免打扰，配置在「系统配置」页。
- **Zabbix**：统一监控大盘、历史趋势、告警升级与既有媒介（Zabbix 自带的邮件/短信/Webhook 媒介类型），阈值在触发器表达式里改。

---

## 7. 数据量与数据库选型（结论）

**结论：有必要引入轻量数据库，选 SQLite 即可，不建议 MySQL；但不要替换 Git。**

| 数据 | 现状 | 是否换 DB | 理由 |
|---|---|---|---|
| 配置版本历史 | `configs.git` 裸仓库 | **不换** | Git 天然带 diff/历史/分支，是配置版本管理的正确工具；换成关系库反而丢失能力并大幅增加存储 |
| 设备清单 | `router.db` CSV | **不换** | Oxidized 的 csv source 强制要求该文件格式，换库就得自己写 source 插件 |
| 审计日志 | 原 `audit.jsonl` 追加 + 每次全文件扫描 | **已换 SQLite** | 唯一会无限增长且高频查询的热数据；`load_audit()` 原本 O(n) 读全文件，现为带索引的 `ORDER BY id DESC LIMIT` |
| 告警记录、AI 报告、指标快照、去重状态 | 新增 | **SQLite** | 结构化、需过滤/去重/TTL 清理 |
| 系统配置 / 角色 / 分组 / 设备分组 / 用户账号 | v1.2.0 起主存 SQLite | **已入库** | 统一到单文件 DB 便于整体备份；同名 JSON 保留为冷备镜像，兼容宿主机脚本 |

为什么不选 MySQL：

- 本机 MySQL 是 **Zabbix Server 的库**（`mysqld` 常驻，占 17% 内存），把业务表混进去会与监控共用连接数、备份窗口和故障域，升级 Zabbix 时还有 schema 冲突风险。
- MySQL 需要账号、密码、建表迁移、连接池，对当前单机 2 台设备（规划几百台）属于过度设计；磁盘只剩 4 GB 根分区，再起一个数据库进程并不划算。
- SQLite 由 Python 标准库 `sqlite3` 提供，零进程、零依赖、单文件、WAL 并发读写，备份就是 `cp ncm.db`。

实际落地的表：`audit`（索引 ts/action）、`alerts`、`ai_analysis`（唯一键 name+sha+mode，含完整报告 JSON）、`metrics`、`kv`（去重/状态 + `json:` 前缀的 JSON 文档）、`users`（账号/角色/来源/权限，主键 username）。首次启动自动把历史 `audit.jsonl` 一次性导入 SQLite（`kv.audit_migrated` 标记），原文件保留作冷备不再追加；SQLite 写失败会自动回退 JSONL，不丢审计。按 `retention` 配置自动清理。

**容量参考**：审计按每次操作约 300 B 计，10 万条约 30 MB；SQLite 单文件到 GB 级仍能保持毫秒级索引查询。若将来设备数上千、要多实例共享或复杂报表，再考虑把 `audit`/`alerts` 迁到独立 PostgreSQL/MySQL，配置版本仍留在 Git。

---

## 8. 日常运维

```bash
cd /opt/oxidized-backup/app
docker compose ps                          # 状态
docker compose logs --tail 50 manager      # 日志
docker compose restart manager             # 改源码后生效
docker compose up -d --build               # 改 Dockerfile/requirements 后

# 手工巡检 / 归档清理 / 通知测试（也可在页面上点）
curl -b /tmp/ck -X POST http://127.0.0.1:8080/api/monitor/run
curl -b /tmp/ck -X POST http://127.0.0.1:8080/api/archive/cleanup

# 数据库体检
curl -b /tmp/ck http://127.0.0.1:8080/api/system/db
sqlite3 /opt/oxidized-backup/config/ncm.db 'select count(*) from audit;'

# 备份（建议打包配置目录，Git 仓库是核心资产）
tar -czf /opt/oxidized-backup/backup/ncm-backup-$(date +%F).tar.gz /opt/oxidized-backup/config /opt/oxidized-backup/app /opt/oxidized-backup/data/archive /opt/oxidized-backup/scripts /opt/oxidized-backup/docs
```

登录取 cookie：

```bash
curl -c /tmp/ck -X POST http://127.0.0.1:8080/api/login \
  -H 'Content-Type: application/json' \
  -d '{"username":"admin","password":"<你的密码>"}'
```

---

## 9. 故障排查

| 现象 | 原因 | 处理 |
|---|---|---|
| 8888 端口 `Connection reset by peer`（仅在暴露 Oxidized Web 时） | 1.0.0 的 oxidized-web 默认监听 127.0.0.1 | `config` 里改用 `extensions.oxidized-web.listen: 0.0.0.0` |
| 归档钩子不生效 | oxidized 镜像内无 Python | 已改 `rotate_last5.rb`；`config` 的 `hooks.keep_last5.cmd` 指向 `.rb` |
| libgit2 报 "not owned by current user" | 容器以 root 读 30000 属主仓库 | 保留 `.gitconfig-root` 挂载（`[safe] directory = *`）；不要改成 `user: 30000:30000`，会破坏 runsv |
| 镜像构建 `sqv ... Not live until` | 主机时钟未同步，镜像签名被判"来自未来" | Dockerfile 已用单 `trixie main` + trusted=yes；根治用 `chronyc makestep` |
| 磁盘 >85% | 旧镜像和 /tmp 备份包 | 已清理 `/tmp` 临时包与 `ncm/...:1.0.0` 旧镜像；保留 `1.1.0` 与 `oxidized:1.0.0` |
| 设备 `no_connection / No route to host` | 设备管理 IP 与采集主机路由不通 | 加路由或在设备清单改 IP；**不是部署问题** |
| Zabbix 项 `Not supported` | UserParameter 未加载 / 脚本读不到配置 | `systemctl restart zabbix-agent.service`；`zabbix_get` 自检；回环访问有 `allow_loopback` 兜底 |
| 大模型分析无结论但功能正常 | 未配置 endpoint/key 或网络不通 | 预期降级为 `engine=local` 规则引擎 |

---

## 10. 已知限制与后续建议

1. 已修复（12-20）：`MANAGER_SECRET` 由 `deploy.sh` 写入 `app/.env` 的随机串（600），compose 通过 `${MANAGER_SECRET}` 读取。
2. 已改进（12-20）：`MANAGER_PASS` 从 compose 移到 `app/.env`（600），支持 `--admin-pass` 自定义；但默认值 `Admin@123` 仍是弱口令，首次登录后请务必修改。
3. 已重写（12-20）：备份脚本改为 `scripts/backup.sh`（兼容入口）→ `scripts/deploy.sh backup`，生成带 sha256 清单的一致性备份；定时触发仍建议配 systemd timer / crontab 调用 `deploy.sh backup`。
4. 规格书里的「备份账号自动初始化（SSH 执行引擎）」目前只做到命令预览，刻意不执行；要落地应单独起 Bootstrap 服务并加模板审核流程。
5. 设备网络打通后，首次备份验证、归档生成、AI 变更分析、Zabbix 采集状态会自动转为真实数据，可据此验收。


---

## 11. v1.1.0 新增功能详解

> 本章对应十项扩展需求；全部在现有 Flask + Oxidized 架构内实现，未引入 MySQL/Redis/Vue 等新组件。
> 新增后端模块 `ncm_ext2.py`（27 个 API），前端 `index.html` 增加 4 个视图与分类折叠菜单。

### 11.1 批量导入 Excel / CSV 清单（需求 1）

**三步式向导**：上传/拖拽文件 → 逐行检查并可在线改 → 勾选主机导入 → 展示逐条结果。

| 能力 | 说明 |
|---|---|
| 格式 | `.csv` / `.xlsx` / `.xlsm` / `.txt`；xlsx 用标准库 `zipfile + ElementTree` 解析（sharedStrings / inlineStr / 工作表顺序），**零 Excel 依赖** |
| 编码 | 自动嗅探 UTF-8 BOM / UTF-8 / GB18030（兼容 GBK）/ Latin-1 兜底；分隔符自动识别逗号或 Tab |
| 表头 | 中英文别名自动映射（设备名/name/hostname、管理IP/ip、模型/model、账号组/group、分组路径/bgroup、备注）；没有表头时按位置解析 |
| 兼容性 | 仍可粘贴旧版 `设备名:IP:模型:账号组[:分组路径]` 文本 |
| 备份可用性检查 | 9 项：设备名格式、IP 格式、设备名重复、IP 重复、模型支持、账号组有效、账号组凭据已在 `config.groups` 定义、Oxidized REST 在线、分组路径合法；可选 TCP 22/23/443 端口探测 |
| 结果分级 | `通过 / 提醒 / 不通过`；不通过的行默认不勾选，点检查结果可展开明细 |
| 二次修改 | 表格内可直接改；「重新检查」「重新检查+端口探测」「仅选检查通过」「全选」 |
| 导入 | 只导入勾选行，支持 `skip` / `overwrite` 去重策略、整批默认分组、行内分组路径自动建树；返回每台设备的成功/更新/失败与原因 |

后端 API：`POST /api/import/parse`、`POST /api/import/check`、`POST /api/import/commit`、`GET /api/import/template`（UTF-8 BOM 模板）。
权限：`device_edit`。所有导入都走 `validate_device` + `write_devices` 原子写 + `trigger_reload`。

### 11.2 设备清单批量操作与主机克隆（需求 2）

设备清单增加复选框列与批量工具条：

- **批量动作**：改设备组、改账号组、改模型、批量删除；`POST /api/devices/batch` 返回逐条结果并统一触发一次 Oxidized 重载。
- **主机克隆**：以现有设备为模板，按 `{n}` / `{i}` / `{src}` 命名模板 + 起始 IP 递增，一次最多 200 台；先 `dry_run` 预演并做可用性检查，确认后再写入。`POST /api/devices/clone`。
- **导出**：`GET /api/devices/export`（UTF-8 BOM CSV）、`POST /api/export/batch`（选中设备配置打包 ZIP）。

### 11.3 左侧目录二级折叠菜单（需求 3）

四个分类，点击标题展开/收起，切换视图时自动展开所属分类：

```
设备管理    设备总览 / 新增设备 / 批量导入 / 修改设备
配置与版本  配置对比 / 版本归档 / 设备详情 / 初始化向导
监控与分析  系统状态 / 告警通知 / 报表统计 / AI 分析 / 操作审计
系统管理    系统配置 / 账号管理(仅管理员)
```

`/api/me` 现在返回 `permissions` 数组，前端可据角色隐藏无权限菜单；后端新接口统一用 `perm('xxx')` 装饰器鉴权。

### 11.4 角色配置与 LDAP/AD 域登录（需求 4）

**角色**：权限矩阵存 `/opt/oxidized-backup/config/roles.json`，14 项细粒度权限；内置 4 个角色：
`admin`（全权限，不可删改）、`operator`（运维）、`user`（只读）、`auditor`（只读+审计导出）。
「账号管理 → 角色配置」可勾选权限、新增/删除自定义角色（有账号在用则拒绝删除）。
API：`GET/PUT/DELETE /api/system/roles`。

**LDAP/AD**：`ldap3==2.9.1` 已进 requirements 并构建进镜像（清华源）。
登录流程：先校验本地 `users.json`，失败后回退 LDAP；支持绑定 DN 搜索或直接 DN 模板、
LDAPS / StartTLS、`group_role_map`（AD 组 → NCM 角色）、`default_role`、`auto_create`。
认证成功的域账号会落到 `users.json`，本地密码哈希是**不可登录的随机串**，改密请在 AD 侧完成。
API：`GET /api/system/ldap/status`、`POST /api/system/ldap/test`；配置在「账号管理 → LDAP / AD 域登录」。
未启用或 ldap3 缺失时登录立即回退本地账号，不影响原登录。

### 11.5 Syslog 集中日志（需求 5）

「系统配置 → Syslog 日志」配置：远端地址/端口、`udp|tcp|tls`、facility、RFC5424/RFC3164、tag、
是否本地集中存储、是否同步操作审计、是否附加结构化字段、事件白名单。

- 审计（`audit()`）、告警（`dispatch_notify()`）、测试消息都会外发 syslog；远端不可达不影响主业务。
- 本地集中日志落 `/opt/oxidized-backup/config/logs/syslog.jsonl`（JSONL，5 MB 轮转），可由 ELK / Loki / rsyslog 采集。
- `POST /api/system/syslog/test` 强制写一条本地测试消息（即使总开关关闭），`GET /api/system/syslog/stats` 查最近记录。

### 11.6 任意版本配置导出与编码（需求 6）

配置对比页与版本归档页新增导出工具条：

| 参数 | 选项 |
|---|---|
| 编码 | UTF-8、UTF-8 with BOM（Excel 不乱码）、GBK、GB18030 |
| 换行 | LF（Unix）、CRLF（Windows） |
| 来源 | 任意 Git 历史版本 / 归档 `.cfg.gz` 解压后文本 / 批量 ZIP |

实现细节：统一归一化换行后按目标编码 `errors='replace'` 编码，中文文件名用 `filename*=UTF-8''...`（RFC 5987）
避免浏览器乱码；CSV/ZIP 内文件带 UTF-8 BOM；编码失败不抛异常。
API：`GET /api/export/encodings`、`GET /api/config/<name>/export`、`GET /api/archive/<name>/export`、`POST /api/export/batch`。

### 11.7 Zabbix 配置页下载（需求 7）

「Zabbix 配置」页集中提供 5 个文件下载，并显示 Zabbix API 版本、模板名、监控项数、主机关联状态：

| 文件 | 用途 |
|---|---|
| `ncm_backup.conf` | Agent UserParameter（放到 `/etc/zabbix/zabbix_agentd.d/`） |
| `zabbix_ncm.py` | 外部检查采集脚本（放到 `/opt/oxidized-backup/monitor/`） |
| `zabbix_setup.py` | 通过 API 自动创建模板/监控项/触发器/LLD 并关联主机 |
| `zabbix_template.json` | 模板 JSON；优先用 `configuration.export` 从 Zabbix 8 API 实时导出 |
| `zabbix_guide.md` | 接入顺序、监控键表、触发器表、排错 |

API：`GET /api/zabbix/files`、`GET /api/zabbix/download/<key>`、`GET /api/zabbix/status`。
容器内通过 compose 的 `extra_hosts: host.docker.internal:host-gateway` 访问宿主机 Zabbix API。

### 11.8 报表统计（需求 8）

「报表统计」页，时间范围 7/30/90/180/365 天可选，数据源为 router.db + SQLite + Git 提交历史 + 归档目录：

- 10 个 KPI：设备总数、采集成功率、失败数、配置版本数、归档文件数/容量、告警、AI 报告、审计操作、健康评分。
- 6 组分布条形图：模型 / 账号组 / 设备组 / 告警事件 / AI 风险 / 活跃操作人 Top10。
- 趋势：配置变更、告警、审计按日聚合。
- 导出：汇总 / 设备状态 / 变更趋势 3 种 CSV（UTF-8 BOM）。

API：`GET /api/reports/summary?days=30`、`GET /api/reports/export?days=&type=`。

### 11.9 FTP 异地备份（需求 9）

「系统配置 → FTP 异地备份」配置：地址/端口/账号/密码、远端目录、被动模式、FTPS 显式 TLS、
自动间隔（≥300s）、跳过同名同大小文件、超时。

- 把 `/opt/oxidized-backup/data/archive/<设备>/` 下所有 `.cfg.gz` 按同名目录结构上传；`f.size()` 比对避免重复传输。
- 后台线程按间隔自动执行；也可「测试连接」「立即备份」「预演（不上传）」。
- 运行状态（上传/跳过/失败/耗时/目标）写入 SQLite `kv` 表，`GET /api/system/ftp/status` 可查。
- 密码在系统配置中脱敏显示 `***`；**只上传归档目录**，Git 仓库与数据库不外传。

API：`POST /api/system/ftp/test`、`POST /api/system/ftp/run`、`GET /api/system/ftp/status`。

### 11.10 目录规划优化（需求 10）

原平铺结构改为 `/opt/oxidized-backup/` 统一根 + 7 层职责目录，旧路径全部保留为兼容软链，
compose volumes、Zabbix UserParameter、采集脚本内绝对路径同步更新（该兼容软链层已在 v1.2.4 目录规整时全部移除，见第 17 章），容器内只读挂载
`/opt/oxidized-backup/monitor` 与 `/opt/oxidized-backup/docs` 供配置页下载。详见 `/opt/oxidized-backup/docs/目录规范.md`
与 `GET /api/system/layout`。

### 11.11 新增配置段速查（`system_config.json`）

| 段 | 关键参数 | 默认 |
|---|---|---|
| `import` | `default_model`, `default_group`, `check_oxidized`, `probe_port` | comware / switch / true / 22 |
| `ldap` | `enabled`, `host`, `port`, `use_ssl`, `start_tls`, `bind_dn`, `bind_password`, `base_dn`, `user_filter`, `default_role`, `auto_create`, `group_role_map` | 关闭，user，自动建号 |
| `syslog` | `enabled`, `host`, `port`, `protocol`, `facility`, `format`, `local_store`, `include_audit`, `events` | 关闭，local0/rfc5424，本地存储开 |
| `ftp` | `enabled`, `host`, `port`, `username`, `password`, `remote_dir`, `passive`, `tls`, `interval`, `skip_existing` | 关闭，3600s，PASV |
| `zabbix` | `api_url`, `api_user`, `api_password`（新增） | `http://host.docker.internal/api_jsonrpc.php` |

### 11.12 v1.1.0 排错补充

| 现象 | 原因 | 处理 |
|---|---|---|
| 首页 500 `TemplateSyntaxError: Missing end of comment tag` | Jinja2 把 JS 字符串里的 `{#...}` 当注释起始 | 模板中不要出现字面 `{#`，已改为纯文字 |
| Zabbix 配置页文件显示「缺失」/下载 404 | 宿主机 `monitor/` `docs/` 未挂进容器 | compose 已加 `:ro` 挂载，`docker compose up -d` 重建 |
| `/api/zabbix/status` 报 API 登录失败 | 容器内 `127.0.0.1` 不是宿主机 | 已用 `extra_hosts` + `host.docker.internal` |
| LDAP 登录不生效 | 未启用 / ldap3 未装 / AD 端口不通 | 看 `GET /api/system/ldap/status` 与 `ldap/test` |
| Syslog 测试后集中日志为空 | 总开关关闭时普通事件不写 | 测试接口强制落盘；启用后审计/告警持续写入 |
| FTP 备份失败 | 远端目录不可写 / PASV 被防火墙拦 | 用「测试连接」看具体错误，切换主动模式或 FTPS |

### 11.13 v1.1.0 验证结论

全部 10 项已部署并逐项实测通过：CSV(GBK)/xlsx 解析、9 项检查分级、在线改写复检、勾选导入、
克隆预演与实际导入、批量改账号组、4 个折叠分类、角色增删、ldap3 2.9.1、Syslog 落盘、
4 种编码导出 + ZIP、5 个 Zabbix 文件下载 + API 实时模板导出、3 种报表 CSV、FTP 测试/预演、
目录规范与软链。测试设备与临时分组已清理，`router.db` 还原为原始 2 台设备。

---

## 12. v1.2.0 新增功能详解（统一存储 / 三列工作台）

> 历史版本说明：三列工作台与中间栏资产目录树已在 **v1.2.3 移除**，本章布局相关内容仅供版本演进参考。

> 镜像 `ncm/oxidized-manager:1.2.0`，新增 `/opt/oxidized-backup/app/ncm_ext3.py`（`ncm_ext`、`ncm_ext2` 保留）。
> 升级命令：`cd /opt/oxidized-backup/app && docker compose up -d --build`；源码是 `:ro` 挂载，改单个文件后
> `docker compose restart manager` 即可生效。

### 12.1 统一 SQLite 持久化（需求 1）

管理侧所有 JSON 配置以 **SQLite 为主存储**，同名 JSON 文件降级为自动同步的**冷备镜像**：

| 数据 | 主存储 | 冷备镜像 | 说明 |
|---|---|---|---|
| 用户账号 | `users` 表（`username` 主键，含 `password_hash` / `role` / `source` / `display` / `permissions` / `enabled`） | `users.json` | 首次启动自动从文件迁移 |
| 系统配置 | `kv['json:system_config.json']` | `system_config.json` | `rotate_last5.rb`、`zabbix_ncm.py` 仍读文件 |
| 角色矩阵 | `kv['json:roles.json']` | `roles.json` | 权限矩阵与内置角色 |
| 分组树 / 设备分组映射 | `kv['json:groups.json']` / `kv['json:device_groups.json']` | 同名 JSON | 首次访问时自动迁移 |

`GET /api/system/storage` 可查看哪些文档已入库、DB 路径、账号数与域账号数。
仍然**不入库**的是 Oxidized 强依赖的 `router.db`（CSV 源）、`config`（Oxidized 主配置）与 `configs.git`（版本真相源）。
写入采用「先 SQLite、后原子刷新冷备（600）」，重启后不会丢配置；审计/告警/AI 报告/指标本来就在 DB。
顺带修正了 LDAP 表单字段与标签颠倒导致配置存不进去的既有问题。

### 12.2 LDAP / AD 示例、选择导入与手动授权（需求 2）

「账号管理 → LDAP / AD 域登录」新增三块：

1. **AD 域配置示例**：点「填入 AD 示例配置」把典型 Windows AD 参数写入表单（域控、`bind_dn`、
   `base_dn`、`sAMAccountName` 过滤器、AD 组→角色映射等），点「查看示例说明」显示完整 JSON 与逐条说明；
   按现场域名/服务账号改完再保存。`auto_create` 建议关闭。
2. **选择导入域用户**：用绑定账号检索 AD 用户（可按关键字过滤），列出账号/显示名/所属组/是否禁用，
   勾选后选「只读审计 / 普通用户 / 运维」角色导入。导入只创建账号，本地密码为不可登录随机串，
   域账号用 AD 密码登录（`auto_create` 关闭时已导入账号同样可登录）。
3. **手动授权**：在「账号列表」用角色下拉切换角色，或点「授权」勾选细粒度权限（14 项权限矩阵），
   也可临时「禁用 / 启用」账号。

相关 API：`GET /api/system/ldap/example`、`POST /api/system/ldap/users`、
`POST /api/system/ldap/import`、`PUT /api/users/<name>`（支持 `role` / `permissions` / `enabled`）。

### 12.3 Zabbix 平台数据面与一键启用（需求 3）

不再依赖在 Zabbix 服务器上部署脚本或 UserParameter：平台直接按 Zabbix 需要的数据格式对外提供接口。

```
GET /api/zabbix/data?kind=metrics              完整指标 JSON（HTTP agent 主项 + JSONPath 依赖项）
GET /api/zabbix/data?kind=discovery            LLD JSON（{#DEVNAME} / {#DEVIP} / {#MODEL} / {#GROUP} / {#STATUS}）
GET /api/zabbix/data?kind=device&name=<设备名>  0=未采集 1=正常 2=失败（纯文本）
GET /api/zabbix/data?kind=ping                 1
```

令牌用查询参数 `token=` 或请求头 `X-NCM-Token`；本机/网桥回环在无令牌时按 `allow_loopback` 放行，
显式传错令牌一律 403。

「系统配置 → **Zabbix 监控**」页（v1.2.1 起左侧不再有独立入口，只作为系统配置的内页页签，直达链接 `#/config/zabbix`）：

- 点「启用 Zabbix 监控」→ 打开接口、生成/复用令牌，返回 `{$NCM.URL}`、`{$NCM.TOKEN}` 两个宏与端点清单。
- 点「启用并导入模板到 Zabbix」或「直接导入到 Zabbix」→ 通过 Zabbix 8 API `configuration.import`
  导入 **NCM-Backup-HTTP** 模板（11 个监控项 + 1 个 HTTP agent 自动发现规则 + 触发器/值映射），
  并自动关联到 `Zabbix server` 主机，导入后即可用。
- 「下载 HTTP 模板」拿到 `zabbix_template_http.json`，也可在 Zabbix 前端手动「配置 → 模板 → 导入」；
  页内同时保留旧版 `NCM-Backup-Monitor`（UserParameter 方案）的 5 个配置文件下载与接入说明。

相关 API：`POST /api/zabbix/enable`（`auto_import`）、`GET /api/zabbix/http-template`、
`POST /api/zabbix/import`、`GET /api/zabbix/status`、`GET /api/zabbix/files`。

### 12.4 URL 随页面切换（需求 4）

采用 hash 路由，格式为 `#/视图[/子页签]`，例如：

```
#/overview          设备总览          #/config/zabbix     系统配置 → Zabbix 监控
#/users/ldap        账号管理 → LDAP   #/config/db         数据存储
#/config/ai         系统配置 → AI     #/reports           报表统计
```

切换导航、切换系统配置/账号管理的分页都会更新地址栏；刷新、浏览器前进后退、直接分享链接都能还原到对应页面。

### 12.5 AI 模型自动加载与勾选添加（需求 5）

「AI 分析」页新增「模型管理」：点「加载可用模型」调用 OpenAI 兼容接口的 `/models`
（`POST /api/ai/models`，可带 `endpoint` / `api_key` 覆盖配置），返回列表后勾选，
点「添加所选模型」保存到 `ai.models`（`PUT /api/ai/models`）。已添加模型显示为标签，
点击标签或下拉切换主模型，分析时把 `model` 传给 `/api/ai/analyze` 覆盖系统默认模型。
未配置或接口不可达时仍自动降级内置离线规则引擎。

### 12.6 FTP 异地备份数据库（需求 6）

`ftp.backup_db`（默认 true）开启后，每次 FTP 备份用 SQLite `backup()` API 生成一致性快照，
上传到远端 `<remote_dir>/_database/ncm.db`（WAL 模式下也安全）；数据库快照不参与
`skip_existing` 判断，保证每次都是最新状态。预演（dry run）会列出 `_database/ncm.db` 且不连接服务器。
`GET /api/system/ftp/status` 与页面「FTP 异地备份」页签可看上传/跳过/失败统计。

### 12.7 数据存储备份与恢复（需求 7）

「系统配置 → 数据存储」新增两个按钮：

- **备份平台数据（下载 ZIP）**：`GET /api/system/db/backup`，包含 `ncm.db` 一致性快照 +
  `router.db` / 分组 / 角色 / 系统配置 / 账号 / `config` 冷备 + `manifest.json`。
- **从备份恢复**：选择 ZIP 后 `POST /api/system/db/restore`（base64），先校验 SQLite 文件头与表数量，
  再把当前库另存为 `ncm.db.bak-<时间戳>`、清理 WAL/SHM、替换数据库并重放冷备文件，最后提示刷新重新登录。

Git 配置仓库与归档目录不在 ZIP 内，需靠 FTP 异地备份或目录级备份单独保护。
页内还显示各 JSON 文档「已入库 / 文件冷备」状态与库容量统计。

### 12.8 初始化向导自定义备份账号（需求 8）

6 个厂商模板的默认账号统一改为 **`oxibackuser`**（原来 `oxidized`）。向导新增「自定义备份账号」输入框，
`POST /api/bootstrap/preview` 接受 `username`（3-32 位字母数字点横线_下划线），生成计划时替换创建命令、
验证命令与回滚/只读说明中的账号名。密码仍用 `<BACKUP_PASSWORD>` 占位，页面不接收、不保存真实密码。

### 12.9 三列工作台布局（需求 9）

```
┌──────────┬──────────────┬───────────────────────────────┐
│ 功能导航  │ 资产目录树    │ 操作区（各功能页面）           │
│ 4 类二级  │ 分组/设备/计数│ 顶部标题栏 + 内容              │
│ 折叠菜单  │ 搜索/点击筛选 │                                │
└──────────┴──────────────┴───────────────────────────────┘
```

中列点击分组 → 右侧设备清单只显示该分组及子分组设备（顶部有「显示全部」），点击设备 → 直达设备详情；
中列可折叠（「«」/「» 资产目录」），窄屏（<900px）自动隐藏中列退化为两列。

### 12.10 Zabbix 风格主机克隆（需求 10）

设备行新增「克隆」按钮，打开后**预填源设备的全部属性**（名称、管理 IP、模型、账号组、归属分组），
可逐字段修改；支持「+ 添加一台」（自动递增名称与 IP）、「用勾选设备作为模板」、删除行。
点「检查克隆结果」做名称/IP/模型/账号组校验（逐条显示检查结果），
确认后 `POST /api/devices/clone_one` 写入 `router.db` 并触发 Oxidized 重载。
原「按命名规则批量生成」保留在弹窗底部「高级」折叠区（`/api/devices/clone`）。

### 12.11 v1.2.0 新增配置与 API 速查

| 配置 | 默认 | 说明 |
|---|---|---|
| `ai.models` | `[]` | 已勾选添加的模型；`ai.model` 为主模型 |
| `ftp.backup_db` | true | 连 `ncm.db` 快照一起异地备份 |
| `zabbix.http_data` | true | 平台对外提供 HTTP agent 数据 |
| `bootstrap.backup_username` | `oxibackuser` | 初始化向导默认备份账号 |

主要新接口：`/api/system/storage`、`/api/system/ldap/example|users|import`、
`/api/zabbix/enable|data|http-template|import`、`/api/ai/models`（POST/PUT）、
`/api/system/db/backup|restore`、`/api/devices/clone_one`。

### 12.12 v1.2.0 验证结论

10 项全部部署并实测：users/配置/分组/角色 4 类 JSON 均已入库且冷备同步（`storage` 显示 5 个文档 in_db）；
AD 示例配置、域用户导入 + 角色/权限手动授权 + 清理测试账号通过；Zabbix 数据端点 4 种 kind 正常、
错误令牌 403、HTTP 模板 11 监控项 + LLD 导入 Zabbix 并自动关联 `Zabbix server`；
hash 路由页面（总览/Zabbix/LDAP/AI/数据存储/向导）无头浏览器渲染正常；AI 模型保存与主模型切换通过；
FTP 预演列出 `_database/ncm.db`；备份 ZIP 9 个文件 + 恢复后账号与配置不变；
向导自定义账号 `netbackup01` 与默认 `oxibackuser` 命令替换正确；
克隆预演校验 + 实际创建 + 清理通过；三列布局与资产树计数/筛选正常。
测试设备、演示域账号已清理，`router.db` 仍为原始 2 台。


---

## 13. v1.2.1 界面精调（资产树作用域 / AI 模型 / 导航收敛）

> 镜像 `ncm/oxidized-manager:1.2.1`，仅前端 `templates/index.html` 与版本常量变化，后端接口不变，
> 无需数据迁移。源码挂载方式不变：替换文件后 `docker compose restart manager` 即生效。

### 13.1 资产目录树按页面显隐、一键展开收起与分组作用域

- **按需出现**：定义 `TREE_VIEWS = [overview, edit, diff, archive, detail, ai]`，只有这 6 个带
  「选择设备」下拉或设备清单勾选框的页面给 `.app` 加 `three` 类显示中列；其余页面
  （新增设备 / 批量导入 / 初始化向导 / 系统配置 / 账号管理 / 系统状态 / 报表 / 告警 / 审计等）
  自动回到两列布局，操作区更宽。
- **一键展开 / 收起**：资产树搜索框旁新增「展开」「收起」两个小按钮（`treeSetExpand`），
  展开时列出所有分组下的设备条目，收起时只保留分组层级；默认展开，底部状态栏同步提示。
- **分组作用域**：点击分组后 `treeGroup` 生效，树内只渲染该组及其子组（`vbp` 可见分组表），
  右侧设备清单（`scopedDevices`）、所有设备下拉（`deviceOptions`）、各页面选中设备
  （`enforceTreeScope` 校正 `detailDevice` / `archiveDevice` / `diffDevice` / `editDevice` / `aiDevice`
  与批量勾选集合）都限定在该组范围内；点「全部资产」或再次点该组清除筛选。
  分组本身被选中时，即使处于收起状态也强制展开该组资产，保证「选到组就只看到组内容」。

### 13.2 系统配置 → AI 分析自动加载模型

把原来手填的「模型名」文本框换成**模型下拉 + 重新加载模型按钮**：进入 AI 分析页签时自动
调用 `POST /api/ai/models` 拉取 OpenAI 兼容接口的 `/models`，结果填入下拉，选择后点「保存配置」
写入 `ai.model`。同时把已保存的 `ai.models` 作为兜底选项，接口未配置 / 不可达时仍可直接选择，
完全不需要手动输入模型名称；自动加载失败只在页内提示，不影响配置保存与规则引擎降级。

### 13.3 Zabbix 监控入口收敛

左侧「系统管理」下的「Zabbix 监控」独立导航项已删除，只保留「系统配置」内页的
**Zabbix 监控**页签（`#/config/zabbix`）；Syslog 页的跳转按钮也改为指向内页。
旧链接 `#/zabbix` 仍兼容，会自动跳到系统配置的 Zabbix 页签。

### 13.4 v1.2.1 验证结论

无头浏览器批量复核 14 个视图的 `.app` 类：仅 6 个带设备选择框的页面出现资产目录树；
`展开` 后设备条目 2、`收起` 后 0；点击 `SH-OA` 组树内 3 组 / 2 台设备、点击子组
`办公楼有线` 后树内 1 组 / 0 台设备且设备下拉为 0，右侧显示「资产目录筛选」提示；
AI 配置页模型下拉存在、手填输入框为 0、自动加载已触发、兜底列出 2 个已保存模型；
`#/config/zabbix` 内页正常且中列隐藏；导航中 `data-sub="zabbix"` 项为 0。


---

## 14. v1.2.2 大规模资产交互重构（资产树不再乱跳 / 统一资产选择器）

> 历史版本说明：本章的资产目录树（14.1 / 14.2）已在 **v1.2.3 移除**；
> **统一资产选择器（14.3）与总览分页（14.4）仍然有效**，是当前版本查找与筛选资产的主要方式。

> 镜像 `ncm/oxidized-manager:1.2.2`。**仅前端 `app/templates/index.html` 与版本号变化**，
> 后端 API、`ncm_ext*.py`、数据库结构、目录规范全部不变；模板为 compose `:ro` 挂载，
> 替换后 `docker compose restart manager` 即生效，无需数据迁移。
>
> 目标：解决「资产目录树乱跳转」与「设备下拉在资产多时无法查找」，把万级资产下的
> DOM 量、查找路径和交互稳定性都收敛到可控范围。

### 14.1 资产树降级为「纯作用域过滤器」，零跳转

这是本次最关键的改动。旧实现里点分组 `treePickGroup` 会 `go('overview')` 强制跳回总览、
点设备 `treePickDevice` 会 `go('detail')` 无条件跳详情，且「展开/收起」会清空筛选并整体
`render()`，所以在配置对比、版本归档、AI 分析等页面点一下中列就被踢走。

新规则：

| 操作 | 行为 |
| --- | --- |
| 单击分组 | 只设置/取消 `treeGroup` 作用域，**当前视图原地刷新**（`render()`），URL 与页面标题不变 |
| 单击设备 | 只联动当前页的设备（`detailDevice` / `archiveDevice` / `editDevice` / `diffDevice` / `aiDevice`），不跳转；总览下自动定位并高亮对应行 |
| 双击设备 | 才进入设备详情（唯一显式跳转） |
| 展开 / 收起 | 只重绘资产树，不清作用域、不重渲染右侧、不改 URL |
| 「全部资产」 | 清作用域并原地刷新 |

实现上单击设备用 `treeFocusOnly()` 只切换 `.tree-dev.on` 高亮、再调用对应页面的
`renderXxx()`，不重建中列 DOM，因此双击事件能可靠触发；设备名统一用 `jsAttr()`
做属性内 JS 字符串转义，含 `#` / 引号的设备名也不会破坏 `onclick`。
`renderAssetTree` 重绘前后保存/恢复 `#assetBody.scrollTop`，滚动位置不再丢失。

### 14.2 面向大量资产的性能与可用性优化

- **工具行固定**：搜索框与「展开」「收起」按钮移出 `#assetBody`，成为 `.asset-pane` 的
  固定子行；树重绘只替换 `#assetBody.innerHTML`，输入焦点不再被吃掉。
- **搜索防抖**：`oninput` 160ms 防抖，支持设备名 / IP / 模型 / 账号组 / 分组路径模糊匹配；
  命中时自动展开命中的分组，底部状态栏显示命中数量。
- **懒展开 + 每组件 50 条**：默认只显示分组层级（覆盖 13.1 的「默认展开」），
  分组箭头可单独展开/收起该组资产；每组最多渲染 50 台，超出显示
  「还有 N 台 · 显示更多」，避免一次生成上万 DOM 节点。
- **选中组自动展开子组**：`openOf` 对 `treeGids(选中组)` 范围内分组强制展开，
  选中父组即可看到该组及子组资产，右侧清单、设备下拉、批量勾选仍限定在同一作用域。
- **预索引**：`byGid` 一次遍历建立「分组 → 设备」索引，`direct/total` 用 `flatGroups()`
  逆序累加得到含子组的分组计数，整体 O(G+D)，去掉旧版每节点递归扫描的 O(G²·D)。
- **折叠状态持久化**：`treeOpen`（手工展开的分组）、`treeFocus` 存 localStorage，
  刷新后保持；但「展开全部」只在当前会话有效，下次进入仍默认收起。

### 14.3 统一资产选择器（替代所有设备下拉）

新增 `#assetPickerModal` 弹窗，替换原先 6 处原生 `<select>`：修改设备、配置对比、
版本归档、设备详情、AI 分析、主机克隆源设备。原页面里的下拉位置改为
`pickerHTML(key)` 触发器（显示设备名 + IP + 分组路径 + 「🔍 选择资产」）。

弹窗能力：

- 左侧分组树（缩进层级 + 含子组计数），点「全部资产（当前作用域）」或任一组缩小范围；
  默认继承中列资产树的 `treeGroup` 筛选。
- 右侧搜索框：设备名 / 管理 IP / 模型 / 账号组 / 分组路径模糊匹配；
  支持 `↑` `↓` 移动高亮、`Enter` 确认、`Esc` 关闭。
- 结果表格每页 50 台，带上一页 / 下一页 / 确认选中，显示「共 N 台 · 第 x/y 页」。
- 选中后通过 `PICKERS` 注册表回调各页面自己的 `set` 逻辑（如 `openDiff` 会重新拉版本、
  `clone` 会刷新克隆模板），保证业务行为与旧下拉一致。

`deviceOptions()` 保留但不再用于 UI；`doAnalyze()` 改为读 `aiDevice` 而非 DOM，
克隆弹窗的 `#cl_src` 改为隐藏 input + 触发器，`cloneSrcChanged()` 等逻辑不受影响。

### 14.4 设备总览大列表分页

设备数 > 200（或处于搜索状态）时，总览自动从「按分组渲染表格」切换为
**扁平分页表格**（含「所属分组」列），默认每页 50 条，可切 25/50/100/200，
支持上一页/下一页；搜索框改为 180ms 防抖并恢复焦点与光标位置。
点击中列设备时会自动把 `devPage` 翻到该设备所在页并高亮（`tr.row-focus`）。

### 14.5 v1.2.2 验证结论

无头浏览器 + 注入测试脚本（`proxy.py` 的 `?test=` 机制）实测：

- 零跳转：`#/archive` 点分组后 hash 仍 `#/archive`、`state.view=archive`、标题「版本归档」；
  单击设备 hash 不变、`archiveDevice` 联动、树 DOM 未重建（`isConnected=true`）、高亮 1 项；
  双击后 hash `#/detail` 且 `view=detail`。
- 展开/收起前后 `treeGroup` 不变、hash 不变；默认进入 `treeDevs=0`、4 个分组节点、
  搜索框位于重渲染区之外；点 `SH-OA` 后树内 3 组 / 2 台设备、右侧 2 台并显示筛选提示。
- **3000 台 / 12 组模拟**：中列 600 个设备节点（12×50）+ 12 个「显示更多」，
  总览每页 50 行、第 1/60 页；选择器 3000 台 / 每页 50 / 第 1/60 页，
  搜 `DEV-2999` 命中 1 行并可回调；树搜索命中 1 台；点该设备自动翻到第 60 页并高亮 1 行，
  树 DOM 保持连接；整轮渲染耗时在毫秒级。
- 回归：仅 6 个视图出现资产树；系统配置 AI 模型下拉、Zabbix 内页与导航收敛均正常。


---

## 15. v1.2.3 移除中间栏资产目录树（回到两列工作台）

> 后续演进：v1.2.4 在**设备详情页内部**重新引入资产目录树，但仅作用于该页，不再是全局中栏。

> 镜像 `ncm/oxidized-manager:1.2.3`。**仅前端 `app/templates/index.html` 与版本号变化**，
> 后端 API、`ncm_ext*.py`、数据库结构、目录规范、compose 挂载方式全部不变；
> 模板为 `:ro` 挂载，替换后 `docker compose restart manager` 即生效，无需数据迁移。

### 15.1 变更背景

v1.2.1 引入三列布局（参考 JumpServer），v1.2.2 虽把资产树改成「零跳转的纯作用域过滤器」并加了
大规模优化，但实际使用中中间栏仍显累赘、与右侧操作区的联动容易让人迷路。按使用反馈，
本版**彻底去掉中间栏**，回到左功能导航 + 右操作区的两列布局，把资产查找能力集中到
v1.2.2 已建好的**统一资产选择器弹窗**中。

### 15.2 具体改动

| 项 | 处理 |
| --- | --- |
| 中列 DOM | 删除 `#assetPane`（资产目录、搜索、展开/收起、树体、状态栏）与 `#assetFab` 唤出按钮 |
| 中列 CSS | 删除 `.asset-pane` / `.asset-head` / `.asset-tools` / `.tree-*` / `.asset-foot` / `.asset-fab` / `.app.three` 共 39 行，清理 1250px / 900px 媒体查询中的相关片段；保留 `tr.row-focus>td` 高亮样式 |
| 树交互 JS | 删除 `syncAssetPane` / `renderAssetTree` / `treeSetExpand` / `treePickGroup` / `treePickDevice` / `treeToggleDevs` / `treeMore` / `treeClearScope` / `treeLoadOpen` / `treeSaveOpen` 等函数与 `TREE_VIEWS`、`TREE_DEV_LIMIT` 常量 |
| 初始化链 | `loadDevices()` 不再触发树重绘；启动链简化为 `loadMe().then(()=>{applyHash();return loadDevices()})` |
| 死作用域代码 | `treeScope()` 固定返回 null、`scopedLabel()` 返回空，移除总览「资产目录筛选」提示与选择器中「已继承资产目录筛选」文案；`treeGids()` 因资产选择器按分组筛选仍需使用而保留 |
| 品牌 | `v1.2.3 · 两列工作台`；`Dockerfile`/`docker-compose.yml` 版本 1.2.3 |

`templates/index.html` 从 2127 行精简到 1950 行（约减少 177 行）。

### 15.3 保留的资产查找能力（不因移除中列而退化）

- **统一资产选择器**：修改设备 / 配置对比 / 版本归档 / 设备详情 / AI 分析 / 主机克隆源设备
  6 处「🔍 选择资产」触发器不变；弹窗内左侧分组树（含子组计数）、右侧模糊搜索、
  每页 50 台分页、↑↓ / Enter / Esc 键盘操作、选中回调均保持。
- **设备总览**：自身按分组折叠的树形清单 +「展开全部 / 收起全部」不变；
  设备数 > 200 或处于搜索时自动切换扁平分页表格（默认每页 50，可切 25/50/100/200）。
- **URL hash 路由**、AI 模型自动加载、系统配置 Zabbix 内页等 v1.2.1/1.2.2 行为不变。

### 15.4 v1.2.3 验证结论

无头浏览器 + 注入测试脚本实测：

- `layout123`：`.app` 无 `three` 类，`asset-pane` / `#assetBody` / `#assetFab` 均为 0，
  左栏 198px、右栏 1276px，`treeFn=undefined` / `syncFn=undefined`（树代码确已删除）；
  批量切换 14 个视图全部渲染成功、无报错。
- `picker123`：选择器弹出、4 个分组、搜索、分组筛选、选中回调与关闭均正常，
  页面无残留原生设备下拉（`oldSelects=0`）。
- `big123`（3000 台 / 12 组）：无中列、总览每页 50 行第 1/60 页、选择器 3000 台第 1/60 页，
  搜 `DEV-2999` 命中 1 台并成功回调，渲染耗时毫秒级。
- 回归：主机克隆触发器、AI 模型下拉（无手填框）、Zabbix 内页与导航收敛均 PASS；
  `/api/system/config` 返回 version 1.2.3，两容器 Up 无异常日志。


---

## 16. v1.2.4 设备详情三栏资产工作台

> 镜像 `ncm/oxidized-manager:1.2.4`。**仅前端 `app/templates/index.html` 与版本号变化**，
> 后端 API、`ncm_ext*.py`、数据库结构、目录规范、compose 挂载方式全部不变；
> 模板为 `:ro` 挂载，替换后 `docker compose restart manager` 即生效，无需数据迁移。

### 16.1 页面结构

`设备详情`（`#/detail`）改为三栏，**左侧全局功能导航保持不变**：

| 栏 | 内容 |
| --- | --- |
| 左（全局） | 四类折叠功能导航，与其它页面完全一致 |
| 中 · 资产目录树 `#dtTree` | 标题+计数、搜索框、展开/收起、分组层级（含子组计数）、分组下资产（默认收起、每组件 50 条 + 显示更多）、底部状态栏 |
| 右 · `#dtMain` | 默认「资产信息」列表；点击树中资产或列表行后切换为「单资产详情」 |

中栏树只在设备详情页内渲染，是**纯过滤器/定位器**：点分组只过滤右侧清单，点设备才打开详情，
不改 `location.hash`（打开详情除外）、不切换视图、不重建全局布局，避免 v1.2.1/1.2.2 那种「乱跳」。

### 16.2 资产信息列表与自定义列

- 列来自 `/api/devices` 一次性返回的字段 + 本地派生（`groupPathOf` 分组路径、`modelName`/`groupName` 名称映射、分组备注），
  **不产生 N+1 请求**，因此资产数量大时也能直接使用列表与导出。
- 共 **11 个可选列**：设备名、管理 IP、采集模型、账号组、所属分组、采集状态、最近采集、
  Oxidized 原始状态、备份组、分组备注、分组 ID；默认显示前 7 列。
- 「⚙ 列设置」弹窗勾选，配置写入浏览器 `localStorage`（`ncm.assetCols`），可「恢复默认」；
  列表与导出使用同一套列。
- 列表每页 25/50/100/200 可调（默认 50），带搜索（设备名/IP/模型/分组，160ms 防抖，与树搜索框同步）、
  上一页/下一页与「共 N 台 · 第 x/y 页」。

### 16.3 导出资产信息

- 「导出资产信息」按**当前筛选范围 + 当前显示列**生成 CSV（UTF-8 BOM 兼容 Excel，
  文件名 `ncm-assets-日期时间.csv`），字段值统一双引号转义；详情模式下「导出该资产」导出单行。
- 导出范围受中栏分组作用域与搜索词影响，导出前工具条与提示里可确认当前范围。

### 16.4 点开单个资产显示具体详情

- 点击列表行或树中资产 → 右栏切换为详情：返回资产列表、导出该资产、基本信息、备份账号只读视图、
  首次备份验证结论与 5 项检查、最近 Git 版本、配置对比 / 版本归档 / 修改设备跳转。
- URL 支持 `#/detail/<设备名>`（设备名做 `encodeURIComponent`，如含 `#` 的
  `SH-AP-G#3FI2-01-ASW-01` → `#/detail/SH-AP-G%233FI2-01-ASW-01`），刷新、前进后退、分享链接都能还原详情；
  点「返回资产列表」回到 `#/detail`。
- 打开详情时资产树自动展开到该设备所属分组链并高亮该设备（`assetFocusTree`）；
  从其它页面「详情」按钮或资产选择器选中设备也直达该设备详情。
- 顺带修正旧代码遗留的 `.two` 容器未闭合问题（原详情卡片被 grid 拆到右侧），并让右栏内卡片上下排列、
  详情表格允许换行。

### 16.5 大规模与零跳转保障

- 树：搜索防抖、默认只渲染分组层级、每组件 50 台 +「显示更多」、分组计数用 `flatGroups()` 逆序累加（O(G+D)）、
  滚动位置保持；选中组时展开该组及子组，「收起」显式覆盖作用域内所有分组。
- 点分组只调用 `renderAssetTreeBody()` + `renderAssetTable()` 局部刷新；`atGroup` / `atExpand` / `atToggle` / `atMore`
  均不调用 `go()`、不改 hash、不触发全页 `render()`。
- 未分组可作为独立作用域（空数组哨兵），点「未分组」右侧只列未分组资产。

### 16.6 v1.2.4 验证结论

无头浏览器 + 注入测试脚本实测：

- `threecol`：`#/detail` 三栏容器 1 个、全局 `asset-pane` 0、树 4 个分组节点、默认 7 列 2 行、列设置弹窗存在，
  品牌 `v1.2.4 · 三栏资产工作台`。
- `cols124`：弹窗 11 个可选列，勾选 3 列后表头变为「设备名/管理 IP/采集状态」，保存生效；
  导出 CSV 含 BOM（FEFF）、3 行、表头与列一致。
- `tree124` / `group124`：点 `SH-OA` 作用域内 2 台、右侧表格 2 行；「收起」后树 0 设备、「展开」后 2 设备；
  点子组「办公楼无线」右侧 0 行、清除后 2 行；**hash 与视图始终不变**。
  点设备后 hash 变为 `#/detail/SH-AP-G-3FI1-01-ASW-01`，详情标题、7 行检查/版本、返回按钮、树高亮 1 项均正确。
- `hash124` / `focus124`：`#/detail/SH-AP-G%233FI2-01-ASW-01` 正确还原含 `#` 的设备名，
  树高亮设备名一致，`back124` 返回列表后 2 行、4 个分组节点。
- `big124`（3000 台 / 12 组）：树 600 个设备节点 + 12 个「显示更多」、列表 50 行第 1/60 页，
  搜 `DEV-2999` 命中 1 行、导出 2 行（表头 + 命中行）。
- 回归：AI 模型下拉、Zabbix 内页、主机克隆触发器、统一资产选择器均不受影响；
  `/api/system/config` version 1.2.4，两容器 Up 无异常日志。


---

## 17. 目录规整与离线部署包（2026-12-20）

### 17.1 规整前后对比

规整前 `/opt/` 下有 6 条软链 + 1 个实体目录，全部指向同一套项目：

```
/opt/backup-oxidized.sh -> /opt/ncm/scripts/backup-oxidized.sh
/opt/config-archive     -> /opt/ncm/data/archive
/opt/ncm-monitor        -> /opt/ncm/monitor
/opt/oxidized-config    -> /opt/ncm/config
/opt/oxidized-manager   -> /opt/ncm/app
/opt/oxidized-scripts   -> /opt/ncm/scripts
/opt/ncm/               （实体，158 MB，含 app/ 里的 156 MB 镜像包与 30+ 个 .bak）
```

规整后：

```
/opt/
├── oxidized-backup/     ← 唯一项目入口（8 个职责目录）
├── containerd/          ← Docker 运行时，不动
└── zabbix/              ← 现场原有环境，非本项目，不动
```

内部整理：`app/*.bak`（30+ 个）→ `backup/history/{app,templates,config,scripts}/`；
`app/*amd64-docker.tar.gz` → `images/`；`scripts/backup-oxidized.sh` → `scripts/backup.sh`。

### 17.2 路径与配置变更

- 全项目文本中的宿主机路径统一为 `/opt/oxidized-backup/...`，
  `/etc/zabbix/zabbix_agentd.d/ncm_backup.conf` 同步更新并重启 Agent；
  迁移前在 `/tmp/reorg-rollback/ncm-before-reorg.tgz` 留了源码+配置回滚包。
- `docker-compose.yml` 参数化：镜像版本、端口、管理员口令、会话密钥、安装根、可选的 Oxidized Web 暴露端口全部走
  `app/.env`；compose 里不再出现硬编码宿主机绝对路径。
- 新增 `/opt/oxidized-backup/scripts/deploy.sh` 作为唯一运维入口，覆盖安装/升级/备份/恢复/卸载。

### 17.3 离线部署包内容

`oxidized-backup-offline-1.2.4.tar.gz` 解压后：

```
oxidized-backup-offline-1.2.4/
├── install.sh              一键安装入口
├── README.md               快速开始与校验说明
├── SHA256SUMS              镜像包与大文件的校验值
├── app/                    源码 + Dockerfile + compose + templates
├── docs/                   本教程、目录规范、Zabbix 指南与模板
├── monitor/                Zabbix 采集脚本与 UserParameter 配置
├── scripts/                deploy.sh、backup.sh、归档钩子
├── templates/config/       纯净配置模板（设备口令为占位符、空设备清单）
└── images/                 ncm/oxidized-manager:1.2.4 与 oxidized/oxidized:1.0.0 的 docker save 包
```

**分发安全**：离线包不含现场数据——不打包 `ncm.db`、`users.json`、`system_config.json`、
`configs.git` 历史、`router.db` 设备清单、任何设备口令与 Zabbix Token；
首次启动时由平台自动生成默认配置和初始管理员。

### 17.4 验证结论

- 当前机按新目录 `docker compose down && up -d` 重建后，两容器 Up，
  `:8080/login`=200、compose 内网 `http://oxidized:8888`=302（宿主 8888 未暴露），`/api/devices` 返回 2 台原有设备，
  `/api/system/storage` 显示 5 类 JSON 均已入 DB，数据零丢失。
- `deploy.sh install --no-images` 幂等重装通过；`status` / `check` / `backup`
  子命令通过，备份生成 `config.tgz` + `data.tgz` + `app.tgz` + `MANIFEST.txt`（含 sha256）。
- `deploy.sh` 的 `docker compose config` 解析通过，所有 `${NCM_ROOT}` 挂载指向
  `/opt/oxidized-backup/...`，容器内目标路径保持不变。


### 17.5 端口策略与 Oxidized Web 可选项

默认**只发布管理页面 8080**；Oxidized Web 的 8888 不映射到宿主机，仅在 compose 内网可达，
管理端通过 `OXIDIZED_URL=http://oxidized:8888` 调用其 REST/对比接口，功能完全不受影响。
这样减少一个对外暴露面，也避免 8888 与其它服务冲突。

需要直接打开 oxidized-web 时：

```bash
vi /opt/oxidized-backup/app/.env
OXIDIZED_WEB_PORT=8888        # 可改成任意空闲宿主端口，如 8889
/opt/oxidized-backup/scripts/deploy.sh install     # 幂等，自动叠加 docker-compose.web.yml
```

`deploy.sh` 的 `compose()` 在检测到 `OXIDIZED_WEB_PORT` 非空时自动追加
`-f docker-compose.web.yml`（该文件只声明 oxidized 的 ports）；未设置时只加载主 compose。
`preflight` 只检查实际会发布的端口，`health` 在端口未暴露时从管理容器内探测
`http://oxidized:8888`，暴露后则直接探测宿主端口。删除该行再执行一次 `install` 即恢复默认。
