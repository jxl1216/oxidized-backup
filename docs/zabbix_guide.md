# NCM × Zabbix 监控接入说明

本文件与 `ncm_backup.conf`、`zabbix_ncm.py`、`zabbix_setup.py`、`zabbix_template.json`
一起由「Zabbix 配置」页面提供下载。

## 一、接入顺序

1. 下载 `ncm_backup.conf`，放到 `/etc/zabbix/zabbix_agentd.d/ncm_backup.conf`：
   ```bash
   cp ncm_backup.conf /etc/zabbix/zabbix_agentd.d/
   chown root:root /etc/zabbix/zabbix_agentd.d/ncm_backup.conf
   ```
2. 下载 `zabbix_ncm.py`，放到 `/opt/oxidized-backup/monitor/zabbix_ncm.py`（脚本默认从
   `/opt/oxidized-backup/config/system_config.json` 读取 `zabbix.token`）：
   ```bash
   chmod 755 /opt/oxidized-backup/monitor/zabbix_ncm.py
   /usr/bin/python3 /opt/oxidized-backup/monitor/zabbix_ncm.py metrics
   ```
3. 重启 Agent 并自检：
   ```bash
   systemctl restart zabbix-agent.service
   zabbix_get -s 127.0.0.1 -k ncm.ping
   zabbix_get -s 127.0.0.1 -k ncm.discovery
   ```
4. 导入模板：下载 `zabbix_template.json`，在 Zabbix 前端
   「配置 → 模板 → 导入」导入，然后关联到目标主机（本机通常是 `Zabbix server`）。
   也可以直接运行 `python3 /opt/oxidized-backup/monitor/zabbix_setup.py` 自动创建模板、
   监控项、触发器、LLD 并关联主机。

## 二、监控键

| 监控键 | 含义 | 类型 |
|---|---|---|
| `ncm.ping` | 管理 API 连通性，1 = 正常 | Zabbix agent |
| `ncm.metrics` | 采集正常/失败/未采集/超期/归档等指标 JSON | Zabbix agent |
| `ncm.collection.ok` | 采集正常设备数 | Zabbix agent（依赖项） |
| `ncm.collection.bad` | 采集失败设备数 | Zabbix agent（依赖项） |
| `ncm.stale` | 备份超期设备数 | Zabbix agent（依赖项） |
| `ncm.discovery` | LLD 设备自动发现，输出 `{#DEVNAME}` / `{#DEVIP}` / `{#MODEL}` / `{#GROUP}` | Zabbix agent |
| `ncm.device.status[<设备名>]` | 单台设备状态：0=未采集 1=正常 2=失败 | Zabbix agent |

## 三、触发器

| 名称 | 条件 | 级别 |
|---|---|---|
| NCM: 存在设备采集失败 | `ncm.collection.bad` > 0 | 高 |
| NCM: 存在备份超期设备 | `ncm.stale` > 0 | 平均 |
| NCM: Oxidized 采集服务不可达 | `ncm.ping` = 0 | 灾难 |
| NCM: 单台设备采集失败 | LLD 原型 `ncm.device.status[*]` = 2 | 高 |
| NCM: 归档空间不足 | 归档目录可用空间低于阈值 | 警告（可选） |

## 四、排错

- `ZBX_NOTSUPPORTED`：检查 agent 日志 `/var/log/zabbix/zabbix_agentd.log`，
  确认 `UnsafeUserParameters=1` 已加载（`zabbix_agentd -p | grep ncm`）。
- 403：管理 API 的回环白名单包含 `127.0.0.1` / `172.18.0.1`；
  若 Zabbix Server 在别的机器，需要在「系统配置 → 监控与 Zabbix」把
  `zabbix.token` 填到 agent 脚本里或改用 HTTP agent 监控项并带 `?token=`。
- LLD 无数据：`/api/monitor/discovery` 返回的是标准 `{data:[...]}` 结构，
  检查 `zabbix_get -s 127.0.0.1 -k ncm.discovery`。
- 模板导入报版本不兼容：优先用 `zabbix_setup.py`（API 创建，天然适配当前
  Zabbix 版本），页面下载的 JSON 是同一模板的实时导出。
