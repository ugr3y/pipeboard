# syntax=docker/dockerfile:1

# --- Stage 1: Build Tailwind CSS & vendor HTMX (zero Node.js required) ---
FROM debian:bookworm-slim AS assets
ARG TARGETARCH
ARG TAILWIND_VERSION=v4.0.9
ARG HTMX_VERSION=2.0.4

RUN apt-get update && apt-get install -y --no-install-recommends curl ca-certificates \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /src
COPY app/ ./app/

RUN set -eux; \
    case "${TARGETARCH}" in \
      amd64) TW_ARCH="x64" ;; \
      arm64) TW_ARCH="arm64" ;; \
      *) echo "Unsupported arch: ${TARGETARCH}" && exit 1 ;; \
    esac; \
    curl -fsSL "https://github.com/tailwindlabs/tailwindcss/releases/download/${TAILWIND_VERSION}/tailwindcss-linux-${TW_ARCH}" \
      -o /usr/local/bin/tailwindcss; \
    chmod +x /usr/local/bin/tailwindcss; \
    /usr/local/bin/tailwindcss -i ./app/static/input.css -o ./app/static/app.css --minify; \
    mkdir -p ./app/static/vendor; \
    curl -fsSL "https://unpkg.com/htmx.org@${HTMX_VERSION}/dist/htmx.min.js" \
      -o ./app/static/vendor/htmx.min.js

# --- Stage 2: Build Python virtual environment ---
FROM python:3.12-slim AS builder

ENV PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /build
COPY pyproject.toml ./
COPY app/ ./app/

RUN python -m venv /opt/venv \
    && /opt/venv/bin/pip install --upgrade pip \
    && /opt/venv/bin/pip install .

# --- Stage 3: Minimal production runtime ---
FROM python:3.12-slim AS runtime

ENV PATH="/opt/venv/bin:$PATH" \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    DATABASE_PATH="/data/pipeboard.db"

RUN groupadd --gid 1000 pipeboard \
    && useradd --uid 1000 --gid pipeboard --shell /usr/sbin/nologin --create-home pipeboard \
    && mkdir -p /app /data \
    && chown -R pipeboard:pipeboard /app /data

WORKDIR /app

COPY --from=builder /opt/venv /opt/venv
COPY --chown=pipeboard:pipeboard app/ ./app/
COPY --from=assets --chown=pipeboard:pipeboard /src/app/static/app.css ./app/static/app.css
COPY --from=assets --chown=pipeboard:pipeboard /src/app/static/vendor/htmx.min.js ./app/static/vendor/htmx.min.js

USER pipeboard

EXPOSE 8000
VOLUME ["/data"]

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=3)" || exit 1

CMD ["uvicorn", "app.main:create_app", "--factory", "--host", "0.0.0.0", "--port", "8000"]
