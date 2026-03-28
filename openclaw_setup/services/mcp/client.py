"""In-process MCP client that calls MCP tool functions directly.

Routes all context access through the MCP tool layer — same functions
that external agents (OpenClaw) call via HTTP, but without the transport overhead.
This ensures the orchestrator uses the same code path as any MCP consumer.
"""

from __future__ import annotations

from ...shared.logger import log


# Singleton reference to the MCP server's tool functions.
# Set by create_mcp_server() so the client can call tools in-process.
_tool_registry: dict[str, callable] = {}


def register_tools(tools: dict[str, callable]) -> None:
    """Called by MCP server on startup to register tool functions."""
    global _tool_registry
    _tool_registry = tools
    log("mcp-client", f"Registered {len(tools)} MCP tools for in-process access")


class MCPClient:
    """Calls MCP tool functions in-process."""

    async def get_activity_log(self) -> str:
        return self._call("context_get_activity_log") or ""

    async def get_role(self) -> str:
        return self._call("context_get_role") or ""

    async def get_responsibilities(self) -> str:
        return self._call("context_get_responsibilities") or ""

    async def get_time_breakdown(self, query: str = "", period: str = "today") -> str:
        return self._call("context_get_time_breakdown", query=query, period=period) or "{}"

    async def post_slack_thread(self, channel_id: str, thread_ts: str, text: str) -> str | None:
        fn = _tool_registry.get("slack_post_thread_update")
        if fn:
            import asyncio
            if asyncio.iscoroutinefunction(fn):
                return await fn(channel_id=channel_id, thread_ts=thread_ts, text=text)
            return fn(channel_id=channel_id, thread_ts=thread_ts, text=text)
        return None

    async def resolve_repo(self, query: str) -> str | None:
        return self._call("repo_resolve", query=query)

    def _call(self, tool_name: str, **kwargs) -> str | None:
        fn = _tool_registry.get(tool_name)
        if not fn:
            return None
        try:
            return fn(**kwargs)
        except Exception:
            return None
