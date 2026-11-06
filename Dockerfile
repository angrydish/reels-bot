FROM node:22-bookworm-slim AS node_runtime
FROM python:3.12-slim-bookworm
COPY --from=node_runtime /usr/local/bin/node /usr/local/bin/node
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg ca-certificates libatomic1 && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY requirements.lock.txt .
RUN pip install --no-cache-dir -r requirements.lock.txt
COPY bot.py core.py downloader.py download_limits.py instagram_worker.py tiktok_worker.py youtube_worker.py vk_bridge.py vk_worker.py healthcheck.py VERSION ./
ENV PYTHONUNBUFFERED=1 MALLOC_ARENA_MAX=2 OMP_NUM_THREADS=1 NODE_OPTIONS=--max-old-space-size=128
ARG BOT_VERSION=dev
ARG BOT_REVISION=unknown
LABEL org.opencontainers.image.source="https://github.com/angrydish/reels-bot"
LABEL org.opencontainers.image.version="${BOT_VERSION}" org.opencontainers.image.revision="${BOT_REVISION}"
LABEL org.opencontainers.image.url="https://github.com/angrydish/reels-bot/releases/tag/v${BOT_VERSION}"
HEALTHCHECK --interval=15s --timeout=5s --start-period=30s --retries=3 CMD ["python", "healthcheck.py"]
CMD ["python", "bot.py"]
