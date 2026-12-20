# 离线镜像目录

本仓库为了保持轻量（源码约 700 KB），**不提交** Docker 镜像文件。
`install.sh` 会加载本目录下所有 `*.tar.gz` 作为离线镜像。

## 获取镜像

1. 从 [Releases 的 v1.2.4 附件](../../releases/tag/v1.2.4) 下载完整离线部署包
   `oxidized-backup-offline-1.2.4.tar.gz`（203 MB，含两个镜像），解压后把其中 `images/` 下的
   两个文件拷到本目录；
2. 或在已部署的机器上重新导出：

```bash
docker save ncm/oxidized-manager:1.2.4 | gzip -1 > images/ncm-oxidized-manager-1.2.4.docker.tar.gz
docker save oxidized/oxidized:1.0.0  | gzip -1 > images/oxidized-1.0.0.docker.tar.gz
```

3. 或让目标机联网拉取镜像后改用 `./install.sh --no-images`。

## 镜像清单与校验值（v1.2.4）

| 文件 | 大小 | SHA256 |
|---|---|---|
| `ncm-oxidized-manager-1.2.4.docker.tar.gz` | 86 MB | `aaf15aa8ba728a9719bf1684587bb54ff40b34e0c443fc5f61dabb1ef88a31bb` |
| `oxidized-1.0.0.docker.tar.gz` | 118 MB | `7678250ce82d5c844f7d2e5d34dac65f589305238d1696268103c9c3851715a9` |

对应镜像：`ncm/oxidized-manager:1.2.4`（424 MB）、`oxidized/oxidized:1.0.0`（518 MB）。
校验：`sha256sum -c` 或在 Releases 的 v1.2.4 说明中核对。

> `.gitignore` 已排除本目录下的 `*.tar.gz`，放置镜像后不会被误提交。
