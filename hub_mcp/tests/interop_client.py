"""Run by test_interop.py with the official ``mcp`` client (requirements-interop.txt),
in its own virtualenv: ``python interop_client.py <url> <token>``.

Prints one JSON line: the negotiated version, the tool names and hub_status.
"""
import asyncio
import json
import sys

from mcp import ClientSession


def _transport(url, token):
    headers = {"Authorization": f"Bearer {token}"}
    try:
        from mcp.client.streamable_http import streamable_http_client
    except ImportError:  # mcp 1.x
        from mcp.client.streamable_http import streamablehttp_client

        return streamablehttp_client(url, headers=headers), None
    try:
        import httpx2 as httpx
    except ImportError:
        import httpx
    client = httpx.AsyncClient(headers=headers, timeout=30)
    return streamable_http_client(url, http_client=client), client


async def main(url, token):
    transport, http_client = _transport(url, token)
    try:
        async with transport as streams:
            read, write = streams[0], streams[1]
            async with ClientSession(read, write) as session:
                init = await session.initialize()
                listed = await session.list_tools()
                called = await session.call_tool("hub_status", {})
    finally:
        if http_client is not None:
            await http_client.aclose()
    version = getattr(init, "protocol_version", None) or getattr(init, "protocolVersion", None)
    server = getattr(init, "server_info", None) or getattr(init, "serverInfo", None)
    is_error = getattr(called, "is_error", None)
    if is_error is None:
        is_error = getattr(called, "isError", None)
    print(json.dumps({
        "protocol_version": version,
        "server": getattr(server, "name", None),
        "tools": sorted(t.name for t in listed.tools),
        "is_error": is_error,
        "status": json.loads(called.content[0].text),
    }))


if __name__ == "__main__":
    asyncio.run(main(sys.argv[1], sys.argv[2]))
