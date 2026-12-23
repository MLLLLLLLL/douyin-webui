FROM node:22-bookworm-slim AS node-runtime
# 仅需 Node 可执行文件：execjs 只运行直播签名脚本（无外部 npm 依赖）。

FROM node:24-bookworm-slim AS frontend-build
ARG NPM_REGISTRY=https://registry.npmjs.org/
WORKDIR /build/frontend
COPY frontend/package.json frontend/package-lock.json ./
RUN npm ci --ignore-scripts --registry=${NPM_REGISTRY}
COPY frontend/ ./
RUN npm run build

FROM python:3.12-slim
# 镜像源默认官方，保持境外构建行为不变；国内部署由 packaging/1panel/compose.yml 传入内网镜像。
# 实测广州机到 deb.debian.org 仅 25KB/s，换腾讯云内网源后 88MB/s。
ARG APT_MIRROR=
ARG PIP_INDEX_URL=https://pypi.org/simple
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    DOUYIN_GET_RUNTIME_ROOT=/app/runtime \
    ASR_MODELS_DIR=/app/runtime/datas/asr_models
WORKDIR /app
COPY requirements.txt packaging/server/constraints.txt /tmp/deps/
RUN if [ -n "$APT_MIRROR" ]; then \
        sed -i "s|deb.debian.org|$APT_MIRROR|g; s|security.debian.org|$APT_MIRROR|g" \
            /etc/apt/sources.list.d/debian.sources 2>/dev/null || true; \
    fi \
    && apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg libstdc++6 libgomp1 \
    && python -m pip install --no-cache-dir -i "$PIP_INDEX_URL" -r /tmp/deps/requirements.txt -c /tmp/deps/constraints.txt \
    && rm -rf /var/lib/apt/lists/* /tmp/deps \
    && useradd --uid 10001 --create-home --shell /usr/sbin/nologin app \
    && mkdir -p /app/runtime \
    && chown app:app /app/runtime \
    && chmod 700 /app/runtime
COPY --from=node-runtime /usr/local/bin/node /usr/local/bin/node
COPY . .
COPY --from=frontend-build /build/static/react ./static/react
USER app
EXPOSE 8000
CMD ["python", "-m", "uvicorn", "web_server:app", "--host", "0.0.0.0", "--port", "8000", "--workers", "1", "--timeout-graceful-shutdown", "30"]
