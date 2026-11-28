"""Settings for test_interop.py's daphne-mcp: its client is on loopback, which
production always refuses (MCP_DENY_OWN can't be turned off there)."""
from BlackDiamondHub.settings import *  # noqa: F401,F403

MCP_DENY_OWN = False
