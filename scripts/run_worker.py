#!/usr/bin/env python3
"""Start Arq worker for processing background jobs."""

import argparse
import logging
import sys
from pathlib import Path

# Add project root to path
sys.path.insert(0, str(Path(__file__).parent.parent))

from app.queue import JobPriority, QueueConfig, create_arq_worker
from rich.console import Console
from rich.logging import RichHandler

console = Console()

# Configure logging with Rich
logging.basicConfig(
    level=logging.INFO,
    format="%(message)s",
    handlers=[RichHandler(rich_tracebacks=True, console=console)],
)

LOGGER = logging.getLogger(__name__)


def main():
    """Run the Arq worker."""
    console.print("\n🚀 [bold cyan]Starting Arq Worker for Markdown Web Browser[/bold cyan]\n")

    config = QueueConfig.from_env()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--priority",
        choices=[p.name.lower() for p in JobPriority],
        default="normal",
        help="Priority queue to consume (default: normal)",
    )
    args = parser.parse_args()
    worker = create_arq_worker(config, priority=JobPriority[args.priority.upper()])
    console.print(f"Redis: {config.redis_host}:{config.redis_port}, queue: {worker.queue_name}")
    console.print(f"Concurrent jobs: {config.max_jobs}, timeout: {config.job_timeout}s")

    try:
        # Run the worker (blocks until shutdown)
        worker.run()
    except KeyboardInterrupt:
        console.print("\n⚠️  [yellow]Worker shutdown requested[/yellow]")
    except Exception as e:
        console.print(f"\n❌ [bold red]Worker error: {e}[/bold red]")
        LOGGER.exception("Worker failed")
        sys.exit(1)

    console.print("\n👋 [dim]Worker stopped[/dim]\n")


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        sys.exit(0)
