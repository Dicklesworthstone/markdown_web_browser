# Multi-stage Dockerfile for Markdown Web Browser
# Stage 1: Builder
FROM python:3.13-slim-bookworm AS builder

# Install build dependencies
RUN apt-get update && apt-get install -y \
    gcc \
    g++ \
    make \
    libvips-dev \
    pkg-config \
    git \
    curl \
    && rm -rf /var/lib/apt/lists/*

# Install uv for fast dependency installation
COPY --from=ghcr.io/astral-sh/uv:0.13.0 /uv /usr/local/bin/uv

# Set working directory
WORKDIR /app

ENV UV_PYTHON=/usr/local/bin/python3.13 UV_PYTHON_DOWNLOADS=never
COPY pyproject.toml uv.lock README.md LICENSE ./
RUN uv sync --locked --no-dev --no-install-project
COPY app ./app
COPY scripts ./scripts
COPY web ./web
COPY docs/models.yaml ./docs/models.yaml
COPY config ./config
RUN uv sync --locked --no-dev --no-editable

# Match the verified linux64 build used by the source installer.
RUN test "$(dpkg --print-architecture)" = amd64 && \
    python -m scripts.install_helpers install-cft --root /opt/cft \
      --build 130.0.6723.69 \
      --sha256 f789d53911a50cfa4a2bc1f09cde57567247f52515436d92b1aa9de93c2787d0

# Stage 2: Runtime
FROM python:3.13-slim-bookworm

# Install runtime dependencies
RUN apt-get update && apt-get install -y \
    libvips42 \
    tesseract-ocr \
    tesseract-ocr-eng \
    libglib2.0-0 \
    libnss3 \
    libnspr4 \
    libatk1.0-0 \
    libatk-bridge2.0-0 \
    libcups2 \
    libdrm2 \
    libdbus-1-3 \
    libatspi2.0-0 \
    libx11-6 \
    libxcomposite1 \
    libxdamage1 \
    libxext6 \
    libxfixes3 \
    libxrandr2 \
    libgbm1 \
    libxcb1 \
    libxkbcommon0 \
    libpango-1.0-0 \
    libcairo2 \
    libasound2 \
    fontconfig \
    fonts-liberation \
    fonts-noto-color-emoji \
    && rm -rf /var/lib/apt/lists/*

# Create non-root user
RUN useradd -m -u 1000 appuser

# Set working directory
WORKDIR /app

# Copy virtual environment from builder
COPY --from=builder /app/.venv /app/.venv

COPY --from=builder /opt/cft /opt/cft
COPY config ./config
COPY scripts ./scripts
RUN install -d -o appuser -g appuser /app/data /app/.cache /app/ops

# Switch to non-root user
USER appuser

# Set environment variables
ENV PATH="/app/.venv/bin:$PATH"
ENV PYTHONUNBUFFERED=1
ENV CFT_EXECUTABLE=/opt/cft/130.0.6723.69/chrome-linux64/chrome \
    RUNS_DB_PATH=/app/data/runs.db \
    CACHE_ROOT=/app/.cache \
    WARNING_LOG_PATH=/app/ops/warnings.jsonl

RUN "$CFT_EXECUTABLE" --version && mdwb serve --help > /dev/null

# Expose ports
EXPOSE 8000 9000

# Health check
HEALTHCHECK --interval=30s --timeout=10s --start-period=5s --retries=3 \
    CMD python -c "from urllib.request import urlopen; urlopen('http://127.0.0.1:8000/health/ready', timeout=5).close()"

# Default command
CMD ["mdwb", "serve", "--host", "0.0.0.0", "--port", "8000", "--no-reload"]
