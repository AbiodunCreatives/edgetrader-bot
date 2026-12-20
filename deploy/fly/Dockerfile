# Kairos live auto-trader for Fly.io (Python worker, no HTTP service).
# Build from the repo root: fly deploy --config deploy/fly/fly.toml --dockerfile deploy/fly/Dockerfile
FROM python:3.11-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

# ca-certificates for HTTPS. fonts-dejavu-core gives receipts a font with the
# Naira sign if Inter/Noto are absent. Pillow's manylinux wheels bundle
# libjpeg, freetype and friends; only libz comes from the system and is
# already in python:slim.
RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates fonts-dejavu-core \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY pyproject.toml README.md ./
COPY src/ ./src/
COPY scripts/ ./scripts/
RUN pip install .

# Hard-coded paths in live-auto and scripts resolve to the volume and the app.
RUN mkdir -p /workspace /data \
    && ln -sfn /data /workspace/edgetrader-data \
    && ln -sfn /app /workspace/edgetrader-bot

COPY deploy/fly/entrypoint.sh /app/deploy/fly/entrypoint.sh
RUN chmod +x /app/deploy/fly/entrypoint.sh

VOLUME ["/data"]
ENTRYPOINT ["/app/deploy/fly/entrypoint.sh"]
