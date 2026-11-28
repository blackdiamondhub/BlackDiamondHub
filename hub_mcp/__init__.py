"""The hub's MCP server: a fixed, permission-checked, audited tool set for coding agents.

Served by its own daphne process (``hub_mcp.asgi``, port ``MCP_PORT``); the main
hub process never routes ``/mcp``.
"""
