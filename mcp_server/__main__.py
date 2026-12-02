"""Run the read-only MCP server with a dedicated protocol stream."""

import asyncio
import logging
import sys

from mcp.server.stdio import stdio_server


async def serve() -> None:
    # The SDK claims stdout for JSON-RPC and diverts other writes to stderr.
    async with stdio_server() as (reader, writer):
        from mcp_server.server import create_server

        server = create_server()
        await server.run(reader, writer, server.create_initialization_options())


def main() -> int:
    logging.basicConfig(level=logging.WARNING, stream=sys.stderr)
    # The shared tool package imports this logger. Install a handler before
    # that import so this entry point never opens the operator's log file.
    agent_logger = logging.getLogger("agent")
    agent_logger.addHandler(logging.StreamHandler(sys.stderr))
    agent_logger.propagate = False
    try:
        asyncio.run(serve())
    except Exception:
        # Startup failures can include values from the operator's environment.
        logging.getLogger(__name__).error(
            "MCP server failed. Check the service and timeout configuration."
        )
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
