# SREBOT Discord bot. Build from the repo root: docker build -f docker/bot.Dockerfile .
# The game files are not in the image: mount them and point
# SREBOT_GAMEDATA_DIR at the mount (see gamedata/README.md).
FROM python:3.12-slim-bookworm
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY pyproject.toml ./
RUN pip install --no-cache-dir . && rm -rf build *.egg-info
COPY data data
COPY bot bot
CMD ["python", "-m", "bot"]
