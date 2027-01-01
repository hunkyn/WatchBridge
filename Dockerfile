FROM python:3.12-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PLAYWRIGHT_BROWSERS_PATH=/ms-playwright \
    WATCHBRIDGE_DATA_DIR=/data \
    WATCHBRIDGE_PROFILE_DIR=/profile \
    PYTHONPATH=/app

RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        ca-certificates \
        libatomic1 \
        supervisor \
        xvfb \
        x11vnc \
        novnc \
        websockify \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir -r /tmp/requirements.txt \
    && playwright install --with-deps chromium \
    && chmod -R a+rX /ms-playwright \
    && rm -f /tmp/requirements.txt

RUN groupadd --gid 1000 watchbridge \
    && useradd --uid 1000 --gid 1000 --create-home --shell /usr/sbin/nologin watchbridge \
    && mkdir -p /app /data /profile /tmp/watchbridge /tmp/.X11-unix \
    && chown -R watchbridge:watchbridge /app /data /profile /tmp/watchbridge \
    && chmod 1777 /tmp/.X11-unix

WORKDIR /app
COPY watchbridge /app/watchbridge
COPY deploy /app/deploy
COPY scripts /app/scripts
RUN chmod +x /app/deploy/entrypoint.sh /app/scripts/backup.sh \
    && printf '%s\n' '#!/bin/sh' 'exec python -m watchbridge.cli "$@"' > /usr/local/bin/watchbridge \
    && chmod +x /usr/local/bin/watchbridge \
    && chown -R watchbridge:watchbridge /app

USER 1000:1000
EXPOSE 6080

HEALTHCHECK --interval=30s --timeout=8s --start-period=30s --retries=3 \
    CMD ["python", "-m", "watchbridge.cli", "health"]

ENTRYPOINT ["/app/deploy/entrypoint.sh"]
