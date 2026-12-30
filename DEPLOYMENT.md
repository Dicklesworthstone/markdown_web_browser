# Markdown Web Browser - Production Deployment Guide

## Quick Start

### One-Line Installation
```bash
curl -fsSL https://raw.githubusercontent.com/Dicklesworthstone/markdown_web_browser/main/install.sh | bash -s -- --yes
```

### Deploy with Docker Compose

From the checkout, with the storage directories created as described below, start the API and check its readiness. The image reads pages itself with Tesseract; [another engine](#configuration) is optional.

```bash
docker compose up --build -d web
curl -fsS http://127.0.0.1:8000/health/ready
```

### Deploy to Kubernetes

Complete the node, storage, and secret setup in [k8s/README.md](k8s/README.md),
then deploy an image from a registry reachable by the cluster:

```bash
./deploy.sh --registry ghcr.io/YOUR_ACCOUNT --tag v1.2.3 --dry-run deploy
./deploy.sh --registry ghcr.io/YOUR_ACCOUNT --tag v1.2.3 deploy
```

## Table of Contents
- [Prerequisites](#prerequisites)
- [Installation Methods](#installation-methods)
- [Configuration](#configuration)
- [Deployment Options](#deployment-options)
- [Monitoring](#monitoring)
- [Security](#security)
- [Troubleshooting](#troubleshooting)

## Prerequisites

### System Requirements
- **CPU**: 2+ cores recommended (4+ for production)
- **Memory**: 4GB minimum (8GB+ recommended)
- **Storage**: 20GB+ for cache and artifacts
- **OS**: Ubuntu 20.04+, Debian 11+, RHEL 8+, or macOS

### Software Dependencies
- Docker 20.10+ or Podman
- Docker Compose v2+ (for compose deployment)
- Kubernetes 1.24+ (for k8s deployment)
- libvips 8.10+ (installed automatically)

## Installation Methods

### 1. Automated Installation (Recommended)

The installer script handles all dependencies:

```bash
# Interactive installation
curl -fsSL https://raw.githubusercontent.com/Dicklesworthstone/markdown_web_browser/main/install.sh | bash

# Non-interactive with custom directory
curl -fsSL https://raw.githubusercontent.com/Dicklesworthstone/markdown_web_browser/main/install.sh | bash -s -- \
  --yes --dir=/opt/mdwb
```

### 2. Docker Installation

#### Build from source:
```bash
docker build -t markdown-web-browser:latest .
```

#### Run container:

The image targets Linux amd64 and includes the verified Chrome for Testing build. For bind mounts, create the storage directories before startup and grant UID 1000 write access. SQLite creates `data/runs.db` on first launch.

```bash
mkdir -p data .cache ops
docker run -d \
  --name mdwb \
  -p 127.0.0.1:8000:8000 \
  -v $(pwd)/data:/app/data \
  -v $(pwd)/.cache:/app/.cache \
  -v $(pwd)/ops:/app/ops \
  -e MDWB_OCR_BACKEND=tesseract \
  markdown-web-browser:latest
```

Docker's published ports bypass `ufw`. Set up [API keys](#api-authentication) before you publish port 8000 on another address.

### 3. Docker Compose Deployment

#### Authenticated API with durable capture workers

Use the standalone worker configuration on one Linux amd64 Docker host. It
starts Redis and the all-priority Arq consumer before the API. The API and
worker share the run database, file locks and capture artifacts on local named
volumes. This creates a separate deployment with its own storage. Existing
captures from the bind-mounted Compose deployment stay in their original paths.

From the checkout, prepare a private `.env` from `.env.example` if needed.
It reads pages with Tesseract unless you choose [another engine](#configuration).
Set `WEBHOOK_SECRET` to a private random value of at least 32 bytes if using
signed sharing or callbacks.

```bash
docker compose -f compose.workers.yaml up --build --wait -d
docker compose -f compose.workers.yaml exec web python -m scripts.manage_api_keys create "Capture client"
curl -fsS http://127.0.0.1:8000/health/ready
```

Supply the generated key in the browser, or set `MDWB_API_KEY` for the CLI.
The API listens on the host loopback address. Redis stays on the internal
Compose network. Check the worker independently with
`docker compose -f compose.workers.yaml exec worker python -m scripts.run_worker --check`.
Use `docker compose -f compose.workers.yaml down` to stop the stack and retain
the named volumes for the next start.

#### Development:
```bash
docker compose up --build -d web
```

#### Production with monitoring:
```bash
docker-compose --profile production --profile monitoring up -d
```

### 4. Kubernetes Deployment

The checked-in manifests live directly in `k8s/`. They run the API and capture
workers on **exactly one Linux amd64 node** labeled `mdwb-storage=true`, with
one shared filesystem for SQLite, its operating-system locks, and all capture
artifacts. Redis uses a separate persistent volume. This supports pod restart
recovery; it does not provide multi-node high availability.

Follow the [Kubernetes guide](k8s/README.md) to select compatible storage, label
the node, and create the namespace and populated `mdwb-secrets` Secret. Existing
installations must preserve their database and artifact paths before applying
the new layout; the launcher does not migrate data or change PVC access modes.

`deploy.sh deploy` and `deploy.sh update` render the checked-in ConfigMap, Redis,
API, worker, and service manifests, then build/push the selected image and apply
that configuration. `--registry` and `--tag` select the same image for both API
and worker. `--namespace` defaults to `mdwb` and applies to every rendered
resource; create the namespace and its Secret there before using a custom name.
`--env` selects Compose profiles and does not select a separate Kubernetes tree.

`--dry-run` renders a reviewable manifest and prints the commands without
building, pushing, changing the cluster, or accessing its secrets. The temporary
render directory is retained, and repository files and populated secret files
remain intact. Normal deployment checks the storage-node topology and required
Secret keys before building. HPA and ingress remain explicit optional steps in
the Kubernetes guide.

After deployment, create a stored API key and reach the service locally:

```bash
kubectl exec -n mdwb deployment/mdwb-web -- \
  python -m scripts.manage_api_keys create production --owner operator
kubectl port-forward -n mdwb service/mdwb-web 8000:80
```

## Configuration

### Environment Variables

Create a `.env` file from the example:
```bash
cp .env.example .env
```

The example needs no changes to read pages with Tesseract. To use the hosted
olmOCR service instead:
```env
MDWB_OCR_BACKEND=auto
OLMOCR_SERVER=https://ai2endpoints.cirrascale.ai/api
OLMOCR_API_KEY=your-api-key-here
OLMOCR_MODEL=olmOCR-2-7B-1025-FP8
```

Restart the API and the workers after a change. Captures that still wait then run
with the new settings.

**Production optimizations:**
```env
# Server Configuration
MDWB_SERVER_IMPL=granian  # Use Granian for production
MDWB_SERVER_WORKERS=1      # Capture admission and cancellation are per process
MDWB_GRANIAN_RUNTIME_THREADS=2  # Threads per worker

# Performance Tuning
OCR_MAX_CONCURRENCY=8      # Max parallel OCR requests
OCR_MIN_CONCURRENCY=2      # Min parallel OCR requests
MAX_VIEWPORT_SWEEPS=200    # Max screenshots per page
SCROLL_SETTLE_MS=350       # Time to wait after scrolling

# Cache Configuration
CACHE_ROOT=/app/.cache     # Cache directory
```

### SSL/TLS Configuration

For HTTPS support, use a reverse proxy:

#### Nginx example:
```nginx
server {
    listen 443 ssl http2;
    server_name your-domain.com;

    ssl_certificate /etc/nginx/ssl/cert.pem;
    ssl_certificate_key /etc/nginx/ssl/key.pem;

    location / {
        proxy_pass http://localhost:8000;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
    }
}
```

## Deployment Options

### Small Scale (1-10 users)
- Single Docker container
- SQLite database
- Local cache storage
- 2 CPU cores, 4GB RAM

```bash
./deploy.sh --compose --env staging deploy
```

### Medium Scale (10-100 users)
- Docker Compose with multiple workers
- Redis for job queue
- Shared cache volume
- 4-8 CPU cores, 8-16GB RAM

```bash
docker compose -f compose.workers.yaml up --build --wait -d
```

### Kubernetes with a Shared Storage Node

The supplied Kubernetes deployment uses SQLite, a persistent Redis instance,
and a shared filesystem. Optional HPA can add API and worker pods on the same
selected node. Pod counts are limited by that node's capacity and the shared
capture limit; the manifests do not supply PostgreSQL, object storage, or
multi-node failover.

```bash
./deploy.sh --registry ghcr.io/YOUR_ACCOUNT --tag v1.2.3 --namespace mdwb deploy
```

## Monitoring

### Prometheus Metrics

Metrics exposed on port 9000:
- Request latency
- OCR processing time
- Cache hit rates
- Error rates
- Concurrent jobs

### Health Checks

- **Liveness**: `GET /health/live`
- **Readiness**: `GET /health/ready`
- **Worker readiness**: `python -m scripts.run_worker --check`
- **Metrics**: `GET /metrics`

### Logging

Configure structured logging:
```env
MDWB_SERVER_LOG_LEVEL=info
LOG_FORMAT=json
```

View logs:
```bash
# Docker
docker logs -f mdwb

# Docker Compose
docker-compose logs -f web

# Kubernetes
kubectl logs -f -n mdwb deployment/mdwb-web
```

## Security

### API Authentication
The API accepts everyone until you set `REQUIRE_API_KEY=true` in `.env` and
restart it. `compose.workers.yaml` and the Kubernetes manifests already set it.
Then create a key where the server runs:

```bash
docker compose exec web python -m scripts.manage_api_keys create "Capture client" --rate-limit 600
```

Clients send it as `X-API-Key`. The CLI reads it from `MDWB_API_KEY`; on the
server that variable protects nothing. A key without `--rate-limit` may send
`RATE_LIMIT_PER_MINUTE` requests per minute, 60 by default.

### Network Security
- Use HTTPS in production
- Keep port 8000 on `127.0.0.1` behind the reverse proxy
- Use firewall rules; Docker's published ports bypass `ufw`

### Container Security
- Run as non-root user
- Use read-only filesystem where possible
- Scan images for vulnerabilities
- Keep dependencies updated

## Troubleshooting

### Common Issues

#### 1. PNG Encoding Errors
```
Error: unable to call VipsForeignSaveSpngTarget
```
**Solution**: Update libvips or restart the service

#### 2. OCR Connection Failed
```
Error: olmOCR request failed after 3 attempts
```
**Solution**: Check API credentials and network connectivity

#### 3. Playwright Browser Issues
```
Error: Executable doesn't exist at /home/ubuntu/.cache/ms-playwright
```
**Solution**: Run `playwright install chromium`

#### 4. High Memory Usage
**Solution**: Adjust worker count and concurrency settings:
```env
MDWB_SERVER_WORKERS=2
OCR_MAX_CONCURRENCY=4
```

### Performance Tuning

#### For faster captures:
```env
SCROLL_SETTLE_MS=200      # Reduce scroll wait time
MAX_VIEWPORT_SWEEPS=100   # Limit screenshots
OCR_MAX_BATCH_TILES=5     # Larger OCR batches
```

#### For better quality:
```env
SCROLL_SETTLE_MS=500      # More time for content to load
DEVICE_SCALE_FACTOR=3     # Higher resolution
CAPTURE_LONG_SIDE_PX=1920 # Larger tiles
```

## Maintenance

### Backup
```bash
# Backup data and cache
tar -czf backup-$(date +%Y%m%d).tar.gz data/ .cache/ ops/

# Backup database (if using PostgreSQL)
pg_dump markdown_web_browser > backup.sql
```

### Updates
```bash
# Pull latest changes
git pull origin main

# Rebuild and deploy
./deploy.sh --compose update
```

### Cleanup
```bash
# Remove old cache files (older than 30 days)
find .cache -type f -mtime +30 -delete

# Clean Docker resources
docker system prune -af
```

## Support

- **Documentation**: See `/docs` directory
- **Issues**: GitHub Issues
- **Logs**: Check `/ops/warnings.jsonl` for capture warnings
- **Metrics**: Monitor Prometheus endpoint at `:9000/metrics`

## License

See LICENSE file for details.
