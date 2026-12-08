# SREBOT website. Build from the repo root: docker build -f docker/web.Dockerfile .
# The site renders recap cards and replay canvases with bot/render, so the
# image holds the Python side too. Mount the storage volume at
# STORAGE_VOL_PATH and the game files at SREBOT_GAMEDATA_DIR (see gamedata/README.md).
FROM node:22-bookworm-slim AS web
WORKDIR /app/web
COPY web/package.json web/package-lock.json ./
RUN npm ci --include=dev
COPY web/ ./
RUN npm run build && npm prune --omit=dev

FROM python:3.12-slim-bookworm
COPY --from=web /usr/local/bin/node /usr/local/bin/node
WORKDIR /app
COPY pyproject.toml ./
RUN pip install --no-cache-dir . && rm -rf build *.egg-info
COPY api/shared api/shared
COPY data data
COPY bot bot
COPY --from=web /app/web web
# api/shared/usage.js loads sqlite3 from the site's modules.
ENV NODE_ENV=production NODE_PATH=/app/web/node_modules
WORKDIR /app/web
EXPOSE 3001
CMD ["node", "server.js"]
