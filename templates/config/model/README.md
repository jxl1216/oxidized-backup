# oxidized 模型覆盖：放宽 prompt 判断

## 这是什么

3 个 Ruby 文件（`comware.rb` / `h3c.rb` / `vrp.rb`），用来覆盖 oxidized 内置模型里的
**提示符识别正则**。

## 为什么需要

oxidized 每发一条命令前，要等设备回显一个"提示符"（比如 `<SW-CORE-01>`），
它靠模型里写死的正则判断这个提示符长什么样。

内置正则只认 `字母 数字 _ . -` 这几个字符：

| 模型 | 内置正则 |
|---|---|
| H3C | `^[<\[][\w.-]+[>\]]$` |
| Comware | `^\0*(<[\w.-]+>).?$` |
| 华为 VRP | `^.*(<[\w.-]+>)$` |

所以设备 `sysname` 里只要出现 `#`、`@`、`:`、`+`、`(` 之类字符，正则就匹配不上，
oxidized 会报 `PromptUndetect`，45 秒超时后放弃，表现为"一直采集不到配置"。

典型报错长这样：

```
<SH-AP-G#3FL2-01-ASW-01> not matching configured prompt (?-mix:^[<\[][\w.-]+[>\]]$)
```

**注意**：这跟 `router.db` 里的设备名无关。设备名是 oxidized 自己起的标识（只允许
`A-Za-z0-9._-`），而这里说的是**设备登录后自己打出来的提示符**，来自设备的 `sysname`。
所以在管理页面改设备名、换分组，都解决不了这个问题。

## 改成了什么

把「括号里允许的字符」放宽为**除括号和换行以外的任意字符，最多 64 个**：

```ruby
prompt /^[<\[][^<>\[\]\r\n]{1,64}[>\]]$/     # H3C
prompt /^\0*(<[^<>\[\r\n]{1,64}>)[\s\a]?$/   # Comware
prompt /^.*(<[^<>\[\]\r\n]{1,64}>)$/         # VRP
```

仍然要求**整行就是这个形状**，所以不会把配置输出里的普通文本误当成提示符。

## 怎么部署

oxidized 加载模型时，会**优先读配置目录下的同名文件**（源码 `manager.rb` 的 `loader`
先查本地再查内置），所以文件放对位置就生效，不用改 `config`。

```bash
# 1. 建目录（对应容器内 /home/oxidized/.config/oxidized/model）
mkdir -p /opt/oxidized-backup/config/model
```

```powershell
# 2. 传三个文件（Windows PowerShell）
scp "D:\Uers\T00752\Documents\deepseek-harness\default-workspace\oxidized-model-overrides\*.rb" root@172.18.170.4:/opt/oxidized-backup/config/model/
```

```bash
# 3. 确认容器里能看到
docker exec oxidized ls -l /home/oxidized/.config/oxidized/model/

# 4. 重启 oxidized 让模型重新加载
docker compose -f /opt/oxidized-backup/app/docker-compose.yml restart oxidized

# 5. 看启动日志有没有语法错误
docker logs oxidized --tail 30
```

## 怎么验证生效

```bash
# 之前那条设备应该从失败变成成功
docker logs oxidized --tail 50 | grep -E "SH-AP-G#3FL2|PromptUndetect|status"
```

或者在 oxidized 自带的 8888 页面上看那台设备的"最后采集时间"是否更新。

## 怎么回滚

删掉文件重启即可，内置模型不受影响（我们只是覆盖，没有修改）：

```bash
rm -f /opt/oxidized-backup/config/model/h3c.rb
docker compose -f /opt/oxidized-backup/app/docker-compose.yml restart oxidized
```

## 风险

| 风险 | 说明 | 应对 |
|---|---|---|
| Ruby 语法错误 | oxidized 启动时加载模型失败，**整个服务起不来** | 传完先 `docker logs oxidized` 看一眼，有 `SyntaxError` 就删文件重启 |
| 提示符误判 | 正则放宽后，理论上配置里形如 `<xxx>` 的整行可能被误认成提示符 | 已限制为"整行且不含括号"，风险很低；实在担心就只对特定设备用自定义模型 |
| 升级后行为变化 | 覆盖文件会一直生效，oxidized 升级后内置模型的新逻辑仍会继承（我们是 `require` 内置再只改 prompt） | 保留本文件，升级后复查一次 |

## 长期建议

对**新设备**，建议在命名规范里直接禁止特殊字符：

```
sysname 只允许：[A-Za-z0-9._-]
```

这样既不依赖覆盖文件，也方便和 NetBox / 监控 / 日志检索对齐。
不过已经上线的设备不必为了这个去改名——覆盖文件已经能兜住。
