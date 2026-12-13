# tiered-qbit: tiered storage (SSD staging -> RAID) for qBittorrent.
# Build:  docker build -t tiered-qbit .
FROM python:3.13-slim AS build
WORKDIR /src
COPY pyproject.toml README.md ./
COPY src ./src
RUN pip wheel --no-cache-dir --wheel-dir /wheels .

# qBittorrent's own WebUI (same release as the tested qBit) + an "Overall Progress" column.
FROM python:3.13-slim AS webui
ARG QBT_WEBUI_TAG=release-5.3.1
RUN apt-get update && apt-get install -y --no-install-recommends git ca-certificates \
    && rm -rf /var/lib/apt/lists/*
COPY webui/build.sh webui/overall-progress.patch /webui-src/
RUN sh /webui-src/build.sh /webui "$QBT_WEBUI_TAG"

FROM python:3.13-slim
LABEL org.opencontainers.image.title="tiered-qbit" \
      org.opencontainers.image.source="https://github.com/CDR-0000/qbittorrent-tiered-storage-service" \
      org.opencontainers.image.licenses="GPL-3.0-or-later" \
      org.opencontainers.image.description="Tiered storage for qBittorrent: download to an SSD under a quota, move finished files to a RAID, seed from the RAID"
COPY --from=build /wheels /wheels
RUN pip install --no-cache-dir /wheels/*.whl && rm -rf /wheels
COPY --from=webui /webui /opt/tiered-qbit/webui
COPY docker/entrypoint.sh /usr/local/bin/entrypoint.sh
RUN chmod 0755 /usr/local/bin/entrypoint.sh && mkdir -p /config
ENV PUID=1000 \
    PGID=1000 \
    UMASK=022 \
    PYTHONUNBUFFERED=1 \
    HOME=/config \
    TIERED_STATE_DB_PATH=/config/tiered_qbit.sqlite3 \
    TIERED_HEARTBEAT_PATH=/tmp/tiered-qbit.heartbeat
VOLUME ["/config"]
HEALTHCHECK --interval=60s --timeout=10s --start-period=120s --retries=3 \
    CMD ["tiered-qbit", "--healthcheck"]
ENTRYPOINT ["/usr/local/bin/entrypoint.sh"]
CMD ["tiered-qbit"]
