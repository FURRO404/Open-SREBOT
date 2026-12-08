# SREBOT API (Node). Reads the bot's SQLite files under STORAGE_VOL_PATH.
# Build from the repo root: docker build -f docker/api.Dockerfile .
FROM node:22-bookworm-slim
WORKDIR /app/api
COPY api/package.json api/package-lock.json ./
RUN npm ci --omit=dev
COPY api/ ./
COPY data /app/data
EXPOSE 6000
CMD ["node", "--max-old-space-size=6144", "server.js"]
