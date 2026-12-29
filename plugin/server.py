"""Backward-compat entrypoint. The MCP server now lives in adapters/mcp_server.py.
Existing Claude Desktop/Code registrations that run `python server.py` keep working."""

from adapters.mcp_server import main, mcp  # noqa: F401

if __name__ == "__main__":
    main()
