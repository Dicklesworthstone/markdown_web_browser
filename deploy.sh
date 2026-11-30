#!/usr/bin/env bash
# Production Deployment Script for Markdown Web Browser

set -euo pipefail

# Configuration
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR"

# Colors for output
RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
BLUE='\033[0;34m'
NC='\033[0m' # No Color

# Default values
ENVIRONMENT="production"
ACTION="deploy"
DOCKER_REGISTRY=""
IMAGE_TAG="latest"
NAMESPACE="mdwb"
DRY_RUN=false

# Print colored output
print_color() {
    local color=$1
    shift
    echo -e "${color}$@${NC}"
}

# Print usage
usage() {
    cat << EOF
Markdown Web Browser - Deployment Script

Usage: $0 [OPTIONS] ACTION

Actions:
    deploy          Deploy the application
    update          Update existing deployment
    rollback        Rollback to previous version
    status          Show deployment status
    logs            Show application logs
    stop            Stop the deployment
    clean           Clean up resources

Options:
    --env ENV           Environment (development|staging|production) [default: production]
    --tag TAG           Docker image tag [default: latest]
    --registry REG      Docker registry URL
    --namespace NS      Kubernetes namespace [default: mdwb]
    --compose           Use Docker Compose instead of Kubernetes
    --dry-run           Show what would be done without doing it
    --help, -h          Show this help message

Examples:
    # Deploy to production with Docker Compose
    $0 --compose deploy

    # Deploy the checked-in Kubernetes manifests with an accessible image
    $0 --registry ghcr.io/YOUR_ACCOUNT --tag v1.2.3 deploy

    # Update with specific tag
    $0 --tag v1.2.3 update

    # Check status
    $0 status

EOF
    exit 0
}

fail() {
    print_color "$RED" "$*" >&2
    exit 1
}

# Keep every mutating command behind the same dry-run boundary.
run() {
    if [ "$DRY_RUN" = true ]; then
        printf 'DRY RUN:'
        printf ' %q' "$@"
        printf '\n'
    else
        "$@"
    fi
}

# Parse arguments
USE_COMPOSE=false

while [[ $# -gt 0 ]]; do
    case $1 in
        --env)
            [ "$#" -ge 2 ] || fail "--env requires a value"
            ENVIRONMENT="$2"
            shift 2
            ;;
        --tag)
            [ "$#" -ge 2 ] || fail "--tag requires a value"
            IMAGE_TAG="$2"
            shift 2
            ;;
        --registry)
            [ "$#" -ge 2 ] || fail "--registry requires a value"
            DOCKER_REGISTRY="$2"
            shift 2
            ;;
        --namespace)
            [ "$#" -ge 2 ] || fail "--namespace requires a value"
            NAMESPACE="$2"
            shift 2
            ;;
        --compose)
            USE_COMPOSE=true
            shift
            ;;
        --dry-run)
            DRY_RUN=true
            shift
            ;;
        --help|-h)
            usage
            ;;
        deploy|update|rollback|status|logs|stop|clean)
            ACTION="$1"
            shift
            ;;
        *)
            fail "Unknown option: $1 (use --help for usage)"
            ;;
    esac
done

case "$ENVIRONMENT" in
    development|staging|production) ;;
    *) fail "--env must be development, staging, or production" ;;
esac
[[ "$NAMESPACE" =~ ^[a-z0-9]([-a-z0-9]*[a-z0-9])?$ && ${#NAMESPACE} -le 63 ]] || \
    fail "--namespace must be a Kubernetes namespace name"
[[ "$IMAGE_TAG" =~ ^[a-zA-Z0-9_][a-zA-Z0-9_.-]*$ && ${#IMAGE_TAG} -le 128 ]] || \
    fail "--tag must be a Docker image tag"
[[ -z "$DOCKER_REGISTRY" || "$DOCKER_REGISTRY" =~ ^[a-zA-Z0-9][a-zA-Z0-9._:/-]*[a-zA-Z0-9]$ ]] || \
    fail "--registry must be a registry/repository prefix without a URL scheme"
[[ "$DOCKER_REGISTRY" != *"://"* ]] || fail "--registry does not accept a URL scheme"
IMAGE_NAME="markdown-web-browser:${IMAGE_TAG}"
if [ -n "$DOCKER_REGISTRY" ]; then
    IMAGE_NAME="${DOCKER_REGISTRY}/markdown-web-browser:${IMAGE_TAG}"
fi

# Build Docker image
build_image() {
    print_color "$BLUE" "Building Docker image..."

    run docker build --platform linux/amd64 -t "$IMAGE_NAME" .

    if [ -n "$DOCKER_REGISTRY" ]; then
        print_color "$BLUE" "Pushing image to registry..."
        run docker push "$IMAGE_NAME"
    fi

    print_color "$GREEN" "Image: $IMAGE_NAME"
}

# Deploy with Docker Compose
deploy_compose() {
    print_color "$BLUE" "Deploying with Docker Compose..."

    local -a profiles=()

    case $ENVIRONMENT in
        development)
            profiles=(--profile dev)
            ;;
        staging)
            profiles=()
            ;;
        production)
            profiles=(--profile production --profile monitoring)
            ;;
    esac

    # Check if .env file exists
    if [ ! -f .env ] && [ "$DRY_RUN" = false ]; then
        print_color "$YELLOW" "Creating .env from .env.example..."
        cp .env.example .env
        print_color "$YELLOW" "Please edit .env with your configuration"
    fi

    # Build and start services
    run docker compose "${profiles[@]}" build
    run docker compose "${profiles[@]}" up -d

    print_color "$GREEN" "✓ Services deployed with Docker Compose"

    # Show status
    run docker compose ps
}

# Validate the same single-host storage contract documented by k8s/README.md.
# Only field names are returned for missing secrets; never print secret values.
check_kubernetes() {
    command -v kubectl >/dev/null || fail "kubectl is required (including its kustomize command)"
    if [ "$DRY_RUN" = true ]; then
        print_color "$YELLOW" "DRY RUN: Cluster checks omitted; deployment requires one mdwb-storage=true Linux amd64 node and configured mdwb-secrets in $NAMESPACE."
        return
    fi
    local node_rows node_name node_os node_arch missing mode
    local -a nodes=()
    node_rows=$(kubectl get nodes -l mdwb-storage=true -o \
        'jsonpath={range .items[*]}{.metadata.name}{"\t"}{.metadata.labels.kubernetes\.io/os}{"\t"}{.metadata.labels.kubernetes\.io/arch}{"\n"}{end}')
    while IFS= read -r row; do
        [ -z "$row" ] || nodes+=("$row")
    done <<< "$node_rows"
    [ "${#nodes[@]}" -eq 1 ] || fail "Label exactly one storage node mdwb-storage=true; found ${#nodes[@]}. See k8s/README.md."
    IFS=$'\t' read -r node_name node_os node_arch <<< "${nodes[0]}"
    [ "$node_os" = linux ] && [ "$node_arch" = amd64 ] || \
        fail "Storage node $node_name must be Linux amd64 for the pinned browser image."
    missing=$(kubectl get secret mdwb-secrets -n "$NAMESPACE" -o \
        'go-template={{if not .data.OLMOCR_API_KEY}}OLMOCR_API_KEY {{end}}{{if not .data.OLMOCR_SERVER}}OLMOCR_SERVER {{end}}{{if not .data.WEBHOOK_SECRET}}WEBHOOK_SECRET {{end}}') || \
        fail "Create namespace $NAMESPACE and its mdwb-secrets first; see k8s/README.md."
    [ -z "$missing" ] || fail "mdwb-secrets is missing required values: $missing"
    mode=$(kubectl get pvc mdwb-data -n "$NAMESPACE" --ignore-not-found -o \
        'jsonpath={.spec.accessModes[0]}')
    [ -z "$mode" ] || [ "$mode" = ReadWriteOnce ] || \
        fail "Existing mdwb-data uses $mode. Preserve existing data and follow the migration notes in k8s/README.md before deploying."
}

# Render copies of the checked-in files. Namespace/image overlays do not rewrite
# repository manifests, operator secrets, or the existing data volumes.
render_kubernetes() {
    local render_dir manifest
    render_dir=$(mktemp -d "${TMPDIR:-/tmp}/mdwb-deploy.XXXXXX")
    for manifest in configmap.yaml redis.yaml deployment.yaml deployment-worker.yaml service.yaml; do
        [ -f "$SCRIPT_DIR/k8s/$manifest" ] || fail "Missing checked-in manifest: k8s/$manifest"
        cp "$SCRIPT_DIR/k8s/$manifest" "$render_dir/$manifest"
    done
    cat > "$render_dir/kustomization.yaml" << EOF
apiVersion: kustomize.config.k8s.io/v1beta1
kind: Kustomization
namespace: $NAMESPACE
resources:
  - configmap.yaml
  - redis.yaml
  - deployment.yaml
  - deployment-worker.yaml
  - service.yaml
patches:
  - target:
      kind: Deployment
      name: mdwb-web
    patch: |-
      apiVersion: apps/v1
      kind: Deployment
      metadata:
        name: mdwb-web
      spec:
        template:
          spec:
            containers:
              - name: web
                image: $IMAGE_NAME
  - target:
      kind: Deployment
      name: mdwb-worker
    patch: |-
      apiVersion: apps/v1
      kind: Deployment
      metadata:
        name: mdwb-worker
      spec:
        template:
          spec:
            containers:
              - name: worker
                image: $IMAGE_NAME
EOF
    kubectl kustomize "$render_dir" > "$render_dir/rendered.yaml"
    RENDERED_MANIFEST="$render_dir/rendered.yaml"
    print_color "$BLUE" "Rendered Kubernetes configuration: $RENDERED_MANIFEST"
}

deploy_kubernetes() {
    print_color "$BLUE" "Deploying the checked-in durable Kubernetes configuration..."
    run kubectl apply -f "$RENDERED_MANIFEST" -n "$NAMESPACE"
    run kubectl rollout status deployment/mdwb-redis -n "$NAMESPACE" --timeout=300s
    run kubectl rollout status deployment/mdwb-worker -n "$NAMESPACE" --timeout=300s
    run kubectl rollout status deployment/mdwb-web -n "$NAMESPACE" --timeout=300s
}

# Show status
show_status() {
    if [ "$USE_COMPOSE" = true ]; then
        print_color "$BLUE" "Docker Compose Status:"
        run docker compose ps
    else
        print_color "$BLUE" "Kubernetes Status:"
        run kubectl get all -n "$NAMESPACE" -l app=markdown-web-browser
    fi
}

# Show logs
show_logs() {
    if [ "$USE_COMPOSE" = true ]; then
        run docker compose logs -f --tail=100
    else
        run kubectl logs -f -n "$NAMESPACE" -l app=markdown-web-browser --max-log-requests=10
    fi
}

# Stop deployment
stop_deployment() {
    if [ "$USE_COMPOSE" = true ]; then
        print_color "$YELLOW" "Stopping Docker Compose services..."
        run docker compose down
    else
        print_color "$YELLOW" "Scaling down Kubernetes deployment..."
        run kubectl scale deployment mdwb-web mdwb-worker -n "$NAMESPACE" --replicas=0
    fi
    print_color "$GREEN" "✓ Services stopped"
}

# Clean up resources
cleanup() {
    if [ "$USE_COMPOSE" = true ]; then
        print_color "$YELLOW" "Cleaning Docker Compose resources..."
        run docker compose down --remove-orphans
    else
        print_color "$YELLOW" "Cleaning Kubernetes resources..."
        run kubectl delete all -n "$NAMESPACE" -l app=markdown-web-browser
    fi
    print_color "$GREEN" "Runtime resources removed; persistent volumes and secrets retained."
}

# Main execution
main() {
    print_color "$BLUE" "═══════════════════════════════════════════"
    print_color "$BLUE" "  Markdown Web Browser Deployment"
    print_color "$BLUE" "═══════════════════════════════════════════"
    print_color "$YELLOW" "  Environment: $ENVIRONMENT"
    print_color "$YELLOW" "  Action: $ACTION"
    print_color "$YELLOW" "  Method: $([ "$USE_COMPOSE" = true ] && echo "Docker Compose" || echo "Kubernetes")"

    if [ "$DRY_RUN" = true ]; then
        print_color "$YELLOW" "  Mode: DRY RUN"
    fi

    echo

    case $ACTION in
        deploy|update)
            if [ "$USE_COMPOSE" = false ]; then
                check_kubernetes
                render_kubernetes
            fi
            build_image
            if [ "$USE_COMPOSE" = true ]; then
                deploy_compose
            else
                deploy_kubernetes
            fi
            ;;
        rollback)
            if [ "$USE_COMPOSE" = true ]; then
                print_color "$RED" "Rollback not supported with Docker Compose"
                exit 1
            else
                run kubectl rollout undo deployment/mdwb-worker -n "$NAMESPACE"
                run kubectl rollout undo deployment/mdwb-web -n "$NAMESPACE"
                run kubectl rollout status deployment/mdwb-worker -n "$NAMESPACE" --timeout=300s
                run kubectl rollout status deployment/mdwb-web -n "$NAMESPACE" --timeout=300s
            fi
            print_color "$GREEN" "✓ Rollback complete"
            ;;
        status)
            show_status
            ;;
        logs)
            show_logs
            ;;
        stop)
            stop_deployment
            ;;
        clean)
            cleanup
            ;;
        *)
            print_color "$RED" "Unknown action: $ACTION"
            usage
            ;;
    esac

    echo
    print_color "$GREEN" "═══════════════════════════════════════════"
    print_color "$GREEN" "  Deployment Complete!"
    print_color "$GREEN" "═══════════════════════════════════════════"
}

# Run main function
main
