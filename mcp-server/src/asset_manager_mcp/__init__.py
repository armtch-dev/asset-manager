"""MCP server for a self-hosted Asset Manager instance.

The server is a thin, standalone client of the instance's REST API (``/api/v1``);
it shares no code and no dependencies with the application itself.
"""

from asset_manager_mcp.server import main, mcp

__version__ = "0.1.0"
__all__ = ["__version__", "main", "mcp"]
