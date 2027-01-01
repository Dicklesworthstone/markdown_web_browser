# Multi-stage Dockerfile for Markdown Web Browser
# Stage 1: Builder
FROM python:3.13-slim-bookworm AS builder

# Install build dependencies
RUN apt-get update && apt-get install -y \
    gcc \
    g++ \
    make \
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

# Match the verified builds used by the source installer.
RUN case "$(dpkg --print-architecture)" in \
      amd64) sha256=6b10f4a9d82f26bff4c2ad4884f3ff955245de7cd8c9ec0745eee485fdd2f4eb ;; \
      arm64) sha256=e843c235a8544e90d5db31d8113d49b3cffc40e57e3701280791a455c2994b5d ;; \
      *) echo "Chrome for Testing has no build for this processor." >&2; exit 1 ;; \
    esac && \
    .venv/bin/python -m scripts.install_helpers install-cft --root /opt/cft \
      --build 159.0.8154.112 --sha256 "$sha256" && \
    cd /opt/cft && ln -s 159.0.8154.112/chrome-linux*/chrome chrome

# HTML and PDF exports; goes into the virtual environment, checksum verified.
RUN .venv/bin/python -m scripts.install_helpers install-fmd

# Stage 2: Runtime
FROM python:3.13-slim-bookworm

# Install runtime dependencies
RUN apt-get update && apt-get install -y \
    tesseract-ocr \
    tesseract-ocr-eng \
    tesseract-ocr-ara tesseract-ocr-chi-sim tesseract-ocr-chi-tra tesseract-ocr-deu \
    tesseract-ocr-ell tesseract-ocr-fra tesseract-ocr-heb tesseract-ocr-hin tesseract-ocr-ita \
    tesseract-ocr-jpn tesseract-ocr-kor tesseract-ocr-nld tesseract-ocr-pol tesseract-ocr-por \
    tesseract-ocr-rus tesseract-ocr-spa tesseract-ocr-tha tesseract-ocr-tur tesseract-ocr-ukr \
    tesseract-ocr-vie \
    libatomic1 \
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
    fonts-freefont-ttf fonts-ipafont-gothic fonts-nanum fonts-tlwg-loma-otf fonts-unifont \
    fonts-wqy-zenhei \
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
ENV CFT_EXECUTABLE=/opt/cft/chrome \
    RUNS_DB_PATH=/app/data/runs.db \
    CACHE_ROOT=/app/.cache \
    WARNING_LOG_PATH=/app/ops/warnings.jsonl

RUN "$CFT_EXECUTABLE" --version && fmd --version && mdwb serve --help > /dev/null

# Expose ports
EXPOSE 8000 9000

# Health check
HEALTHCHECK --interval=30s --timeout=10s --start-period=5s --retries=3 \
    CMD python -c "from urllib.request import urlopen; urlopen('http://127.0.0.1:8000/health/ready', timeout=5).close()"

# Default command
CMD ["mdwb", "serve", "--host", "0.0.0.0", "--port", "8000", "--no-reload"]
