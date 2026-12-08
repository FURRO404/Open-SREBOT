# Relay gateway: keyed proxy to the API and websocket fan-out of the bot's
# replay outbox. Reads STORAGE_VOL_PATH (outbox, relay_keys.json).
# Build from the repo root: docker build -f docker/relay.Dockerfile .
FROM python:3.12-slim-bookworm
WORKDIR /app
COPY pyproject.toml ./
# Only the gateway's own dependencies, with the pins from pyproject.toml.
RUN python -c "import re, tomllib; \
deps = tomllib.load(open('pyproject.toml', 'rb'))['project']['dependencies']; \
want = {'aiohttp', 'zstandard', 'python-dotenv'}; \
print('\n'.join(d for d in deps if re.split(r'[<>=!~ ;\[]', d)[0].lower() in want))" > requirements.txt \
 && pip install --no-cache-dir -r requirements.txt && rm requirements.txt
COPY relay_gateway ./relay_gateway
EXPOSE 18081
CMD ["python", "-m", "relay_gateway.gateway"]
