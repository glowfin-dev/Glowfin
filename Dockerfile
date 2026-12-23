# Glowfin multi-stage build.
#   1. frontend : build the React SPA
#   2. builder  : bake the SPA into the package and build the wheel
#   3. runtime  : slim image with only the installed wheel + its deps

# --- Stage 1: build the React frontend -------------------------------------
FROM node:22-slim@sha256:bb1bfa8eeb0ecbb463fc52f1b689d147b73f53cc57ab6cf0d22eb27504e27070 AS frontend
WORKDIR /app/frontend
COPY frontend/package*.json ./
RUN npm ci
COPY frontend/ ./
RUN npm run build

# --- Stage 2: build the Python wheel ---------------------------------------
FROM python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016 AS builder
COPY --from=ghcr.io/astral-sh/uv:latest /uv /bin/uv
WORKDIR /app
COPY . .
# Drop the built SPA into the package so it ships inside the wheel for `glowfin serve`.
COPY --from=frontend /app/frontend/dist ./src/glowfin/static
RUN uv build --wheel --out-dir /dist

# --- Stage 3: slim runtime image -------------------------------------------
FROM python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016 AS runtime
# Glowfin runs git to clone repositories and to read their history; the slim image has none.
RUN apt-get update \
    && apt-get install --yes --no-install-recommends git \
    && rm -rf /var/lib/apt/lists/*
RUN useradd --create-home --uid 1000 app
WORKDIR /home/app

COPY --from=builder /dist/*.whl /tmp/
RUN pip install --no-cache-dir /tmp/*.whl && rm -rf /tmp/*.whl

# Settings and API keys saved from the web app go to the volume too, so they outlive the
# container.
ENV GLOWFIN_DATA_DIR=/data \
    GLOWFIN_CONFIG_DIR=/data/config \
    GLOWFIN_LOG_LEVEL=INFO \
    HF_HOME=/data/.cache/huggingface
RUN mkdir -p /data && chown -R app:app /data
USER app
VOLUME ["/data"]
EXPOSE 8000

CMD ["glowfin", "serve", "--host", "0.0.0.0", "--port", "8000"]
