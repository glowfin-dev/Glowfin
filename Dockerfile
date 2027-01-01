# Glowfin multi-stage build.
#   1. frontend : build the React SPA
#   2. builder  : bake the SPA into the package and build the wheel
#   3. runtime  : slim image with only the installed wheel + its deps

# --- Stage 1: build the React frontend -------------------------------------
FROM node:22-slim@sha256:c88745c2d38bc82ba20d2bdfdb18423b1d2b8968dbcfc6dbae140044ed14b31e AS frontend
WORKDIR /app/frontend
COPY frontend/package*.json ./
RUN npm ci
COPY frontend/ ./
RUN npm run build

# --- Stage 2: build the Python wheel ---------------------------------------
FROM python:3.12-slim@sha256:df5f432ededef71dda688441d1e57f631b2427541ac6cce5cf65da41745d3f76 AS builder
COPY --from=ghcr.io/astral-sh/uv:latest /uv /bin/uv
WORKDIR /app
COPY . .
# Drop the built SPA into the package so it ships inside the wheel for `glowfin serve`.
COPY --from=frontend /app/frontend/dist ./src/glowfin/static
RUN uv build --wheel --out-dir /dist

# --- Stage 3: slim runtime image -------------------------------------------
FROM python:3.12-slim@sha256:df5f432ededef71dda688441d1e57f631b2427541ac6cce5cf65da41745d3f76 AS runtime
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
