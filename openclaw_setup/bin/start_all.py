"""Launch core services:
- Custom MCP server
- Workflow orchestrator
- Slack ingest (Socket Mode listener)
"""

import asyncio
import signal
import threading

from ..shared.config import config, ensure_runtime_dirs
from ..shared.logger import log


# Holds the MCP server instance created once in main(), run in the thread.
_mcp_instance = None


def _run_mcp_server() -> None:
    """Run the pre-created MCP server in a thread (blocking)."""
    if _mcp_instance is None:
        return
    log("custom-mcp", f"Starting MCP server on http://127.0.0.1:{config.mcp_port}")
    _mcp_instance.run(transport="streamable-http")


def _run_workflow_orchestrator() -> None:
    """Run the workflow orchestrator FastAPI server in a thread."""
    from ..services.workflow.orchestrator import start_workflow_orchestrator
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    loop.run_until_complete(start_workflow_orchestrator())


def _run_daily_report_scheduler() -> None:
    """Run the daily report scheduler in a thread."""
    from ..services.reporting import DailyReportService
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    loop.run_until_complete(DailyReportService().run_forever())


def main() -> None:
    global _mcp_instance

    ensure_runtime_dirs()
    log("launcher", "Starting core services...")

    # Create MCP server once — registers tools for in-process access
    # and produces the instance that the thread will serve over HTTP.
    from ..services.mcp.server import create_mcp_server
    _mcp_instance = create_mcp_server()

    # MCP server in daemon thread (serves HTTP for external agents)
    mcp_thread = threading.Thread(target=_run_mcp_server, daemon=True, name="mcp-server")
    mcp_thread.start()

    # Workflow orchestrator in daemon thread
    orchestrator_thread = threading.Thread(target=_run_workflow_orchestrator, daemon=True, name="orchestrator")
    orchestrator_thread.start()

    # Daily report scheduler in daemon thread
    report_thread = threading.Thread(target=_run_daily_report_scheduler, daemon=True, name="daily-report")
    report_thread.start()

    # Slack ingest on main thread (keeps process alive)
    log("launcher", "Core services starting...")

    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)

    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, loop.stop)

    from ..services.slack.ingest import start_slack_ingest

    try:
        loop.run_until_complete(start_slack_ingest())
    except (KeyboardInterrupt, SystemExit):
        pass
    finally:
        log("launcher", "Shutting down")
        loop.close()


if __name__ == "__main__":
    main()
