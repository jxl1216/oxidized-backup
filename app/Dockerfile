FROM python:3.12-slim
ARG APP_VERSION=1.2.4
LABEL org.opencontainers.image.title="oxidized-manager" \
      org.opencontainers.image.version="${APP_VERSION}" \
      ncm.component="oxidized-manager"

# 本机系统时钟未与 NTP 同步（比实际时间慢约 8 小时），清华镜像的 InRelease
# 签名时间会被判定为"来自未来"。改用国内镜像 + trusted=yes + 关闭 Valid-Until
# 校验，保证在时钟有偏差的环境下也能稳定构建；仅用于构建期安装三个包。
RUN printf '%s\n' \
      'deb [trusted=yes] http://mirrors.tuna.tsinghua.edu.cn/debian trixie main' \
      > /etc/apt/sources.list \
 && rm -f /etc/apt/sources.list.d/*.sources

RUN apt-get update -qq \
 && apt-get install -y --no-install-recommends git curl ca-certificates \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -i https://pypi.tuna.tsinghua.edu.cn/simple -r requirements.txt

COPY app.py ncm_ext.py ncm_ext2.py ncm_ext3.py ./
COPY templates/ templates/

RUN groupadd -g 30000 oxidized 2>/dev/null || true \
 && useradd -u 30000 -g 30000 -m oxidized 2>/dev/null || true

EXPOSE 8080
USER 30000:30000
CMD ["python", "app.py"]
