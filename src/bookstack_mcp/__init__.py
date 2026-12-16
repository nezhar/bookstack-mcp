"""MCP server for BookStack."""

import importlib.metadata
import os

# FastMCP reads `.env` in the working directory for its own FASTMCP_* settings when it is first
# imported, unless FASTMCP_ENV_FILE names another file. Like the server's settings
# (`config.py`), no file is read unless one is named: point it at the null device before any
# module of this package imports fastmcp (each import of one runs this file first). A
# FASTMCP_ENV_FILE set in the environment is kept.
os.environ.setdefault("FASTMCP_ENV_FILE", os.devnull)

__version__ = importlib.metadata.version("bookstack-mcp")

__all__ = ["__version__"]
