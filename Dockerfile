FROM python:3.12-slim

RUN apt-get update \
    && apt-get install -y --no-install-recommends git \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY pyproject.toml README.md config.example.yaml ./
COPY src ./src
COPY docker/entrypoint.sh /entrypoint.sh
RUN pip install --no-cache-dir . \
    && chmod +x /entrypoint.sh

ENV PT_CONFIG=/config/config.yaml \
    PT_CHECKOUT=/opt/pt \
    PT_REPOSITORY=https://github.com/ricowu0125/ptmanager.git \
    TZ=Asia/Shanghai

VOLUME ["/config", "/opt/pt"]
ENTRYPOINT ["/entrypoint.sh"]
