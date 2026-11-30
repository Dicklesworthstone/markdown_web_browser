#!/usr/bin/env python3
"""Start bounded Arq consumers for all capture priorities."""

import argparse
import asyncio
import logging
import signal
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from app.queue import JobPriority, QueueConfig, create_arq_worker, run_arq_workers
from rich.console import Console
from rich.logging import RichHandler

console = Console()
logging.basicConfig(
    level=logging.INFO,
    format="%(message)s",
    handlers=[RichHandler(rich_tracebacks=True, console=console)],
)
LOGGER = logging.getLogger(__name__)


async def _run_all(config: QueueConfig) -> None:
    """Give all child consumers one signal/cancellation boundary."""
    loop = asyncio.get_running_loop()
    task = asyncio.current_task()
    assert task is not None
    installed = False
    try:
        loop.add_signal_handler(signal.SIGTERM, task.cancel)
        installed = True
    except (NotImplementedError, RuntimeError):
        # asyncio.run handles Ctrl-C; process exit still releases OS slots on
        # platforms without Unix signal handlers.
        pass
    try:
        await run_arq_workers(config)
    finally:
        if installed:
            loop.remove_signal_handler(signal.SIGTERM)


def main():
    """Run the supervisor, or one explicitly selected priority."""
    console.print("\n🚀 [bold cyan]Starting Arq Worker for Markdown Web Browser[/bold cyan]\n")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--priority",
        choices=["all", *[priority.name.lower() for priority in JobPriority]],
        default="all",
        help="Queues to consume (default: all, with fair admission across ready queues)",
    )
    args = parser.parse_args()
    config = QueueConfig.from_env()
    console.print(f"Redis: {config.redis_host}:{config.redis_port}, priority: {args.priority}")
    console.print(
        f"Shared capture limit: {min(config.max_jobs, config.max_browsers)}, "
        f"timeout: {config.job_timeout}s"
    )

    try:
        if args.priority == "all":
            asyncio.run(_run_all(config))
        else:
            worker = create_arq_worker(config, priority=JobPriority[args.priority.upper()])
            worker.run()
    except (KeyboardInterrupt, asyncio.CancelledError):
        console.print("\n⚠️  [yellow]Worker shutdown requested[/yellow]")
    except Exception:
        console.print("\n❌ [bold red]Worker failed[/bold red]")
        LOGGER.exception("Worker failed")
        sys.exit(1)
    console.print("\n👋 [dim]Worker stopped[/dim]\n")


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        sys.exit(0)
