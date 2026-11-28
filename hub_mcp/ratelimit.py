"""MCP rate limits, in memory in the daphne-mcp process (§10 of the design).

v1 has one bucket: any request per client, 5/s with a burst of 30.
"""
import time

from broker.ratelimit import Limiter

PER_CLIENT = (5.0, 30.0)


class McpLimiter(Limiter):
    def allow_client(self, client_id, now=None):
        now = time.monotonic() if now is None else now
        with self._lock:
            return self._take(("mcp-client", client_id), *PER_CLIENT, now)


limiter = McpLimiter()

RETRY_AFTER = "1"
