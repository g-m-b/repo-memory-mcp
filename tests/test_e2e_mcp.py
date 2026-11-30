"""Run: python tests/test_e2e_mcp.py — starts `repomem serve` as a real MCP stdio server and drives it with the MCP client."""
import asyncio, os, sys, tempfile
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


async def main():
    env = {**os.environ, "REPOMEM_DB": os.path.join(tempfile.mkdtemp(), "mem.db"), "REPOMEM_REPO": ROOT}
    params = StdioServerParameters(command=sys.executable, args=["-m", "repomem", "serve"], env=env)
    async with stdio_client(params) as (r, w), ClientSession(r, w) as s:
        await s.initialize()
        tools = [t.name for t in (await s.list_tools()).tools]
        print("tools:", tools)
        assert {"recall_memory", "remember_memory", "update_memory"} <= set(tools)
        saved = (await s.call_tool("remember_memory", {"text": "All MCP tools live in server.serve()", "kind": "location",
                                                       "anchors": ["src/repomem/server.py::serve"]})).content[0].text
        print("remember_memory ->", saved)
        got = (await s.call_tool("recall_memory", {"query": "where are the mcp tools"})).content[0].text
        print("recall_memory   ->", got.replace("\n", " ")[:160], "...")
        assert saved == "saved" and "serve()" in got
        # anticipated failures must reach the agent as readable messages, not "Error executing tool"
        bad = await s.call_tool("forget_memory", {"id": 999999})
        assert bad.is_error and "no memory #999999" in bad.content[0].text, bad
        bad = await s.call_tool("remember_memory", {"text": "x", "kind": "gotcha", "anchors": ["nope.py::f"]})
        assert bad.is_error and "does not resolve" in bad.content[0].text, bad
        print("errors seen by agent ->", bad.content[0].text[:70])
    print("✓ MCP stdio round trip passed")


asyncio.run(main())
