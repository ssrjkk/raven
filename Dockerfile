ARG RAVEN_VERSION=0.4.8

# --- Web dashboard (React SPA) ---
FROM node:22-alpine AS web-builder
WORKDIR /web
COPY web/package.json web/package-lock.json ./
RUN npm ci
COPY tsconfig.base.json /tsconfig.base.json
COPY web/ ./
RUN npm run build

# --- Python wheel ---
# hatchling builds the wheel from the build context alone: a package it is asked for is a hard error
# when the context does not have it, so every directory in pyproject `packages` and `force-include`
# has to be copied here.
FROM python:3.13-slim AS wheel-builder
ARG RAVEN_VERSION
WORKDIR /build
COPY pyproject.toml README.md ./
COPY raven/ raven/
COPY aios/ aios/
COPY ravencode/ ravencode/
COPY policy/ policy/
RUN pip install --no-cache-dir build \
    && python -m build --wheel

FROM python:3.13-slim AS base
# curl is for the healthcheck only. Chromium's shared libraries used to be installed here for
# the optional `browser` extra, which nothing in the image installs; add them back together
# with `pip install "raven-agent[browser]" && playwright install chromium` if that changes.
# upgrade обязателен: слой тянет из репозитория Debian пропатченные сборки библиотек, которые
# базовый образ приносит непропатченными (liblzma5, libpcre2), иначе Trivy приписывает их CVE
# приложению. Версия интерпретатора здесь не случайна: тесты гейта сверяют её с CI-матрицей.
RUN apt-get update && apt-get upgrade -y --no-install-recommends \
    && apt-get install -y --no-install-recommends curl libpcre2-8-0 \
    && rm -rf /var/lib/apt/lists/*
RUN groupadd -r raven && useradd -r -g raven -d /app -s /sbin/nologin raven
RUN pip install --no-cache-dir --upgrade pip setuptools

FROM base
ARG RAVEN_VERSION
LABEL org.opencontainers.image.title="Raven" \
      org.opencontainers.image.description="Personal AI assistant: coding agent, workflow gateway and web dashboard" \
      org.opencontainers.image.version=$RAVEN_VERSION \
      org.opencontainers.image.authors="ssrjkk (https://github.com/ssrjkk)" \
      org.opencontainers.image.source="https://github.com/ssrjkk/raven" \
      org.opencontainers.image.licenses="MIT"

WORKDIR /app
COPY --from=wheel-builder /build/dist/*.whl /tmp/
RUN pip install --no-cache-dir /tmp/*.whl && rm -f /tmp/*.whl     && pip uninstall -y pip setuptools
# pip и setuptools остаются нужны только на стадии сборки. В готовом образе pip
# лежит вендоренными копиями зависимостей (pip/_vendor/urllib3 2.7.0), которые
# сканер затем приписывает приложению, и ставит что-то в контейнер всё равно нечем:
# site-packages принадлежат root, а процесс работает под raven.
COPY workspace/ workspace/
COPY plugins/ plugins/
COPY --from=web-builder /web/dist /app/web/dist

RUN install -d -m 0700 -o raven -g raven /app/.raven && mkdir -p /app/data /app/workspace && chown -R raven:raven /app/data /app/workspace && \
    chmod 755 /app/data /app/workspace

VOLUME ["/app/data", "/app/workspace"]

EXPOSE 18888

ENV PYTHONUNBUFFERED=1 \
    DB_PATH=/app/data/raven.db \
    LOG_FILE=/app/data/raven.log \
    WORKSPACE_PATH=/app/workspace \
    RAVEN_WEB_DIST=/app/web/dist \
    RAVEN_ENV=production

HEALTHCHECK --interval=30s --timeout=10s --start-period=60s --retries=3 \
    CMD curl -f http://localhost:18888/api/health/ready || exit 1

USER raven
CMD ["raven", "start"]
