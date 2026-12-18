"""Run from the fork's environment with SolidWorks open. Uses one temporary part."""
import asyncio
import json
import sys

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client


async def check(client):
    async def call(tool, **args):
        response = await client.call_tool(tool, args)
        if response.isError:
            raise RuntimeError(response.content)
        data = response.structuredContent or json.loads(response.content[0].text)
        if not data["ok"]:
            raise RuntimeError(data)
        return data

    await client.initialize()
    tools = {t.name: t for t in (await client.list_tools()).tools}
    assert tools["add_revolved_profile"].inputSchema["properties"]["plane"]["default"] == "front"
    await call("new_part")
    try:
        profile = [[6.3, 77], [15, 77], [15, 6.5], [42.5, 6.5], [42.5, -3.5],
                   [31, -3.5], [31, 0], [15, 0], [15, -3], [6.3, -3]]
        await call("add_revolved_profile", profile_mm=profile, plane="top",
                   axis_mm=[[0, 77], [0, -3.5]], name="Revolve-Hub")
        await call("add_hole", diameter_mm=5.5, x_mm=36, y_mm=0, name="Hole-Bolt")
        await call("add_circular_pattern", count=12, center_x_mm=0, center_y_mm=0,
                   feature_name="Hole-Bolt")
        rebuilt = await call("rebuild")
        assert rebuilt["rebuild_ok"]
        bodies = (await call("list_bodies"))["bodies"]
        print(bodies)
        assert len(bodies) == 1
        assert abs(bodies[0]["volume_mm3"] - 85306.179) < 0.001
        box = (await call("get_bounding_box"))["bounding_box_mm"]
        assert box["min_mm"] == [-42.5, -42.5, -77]
        assert box["max_mm"] == [42.5, 42.5, 3.5]
        assert not (await call("list_features"))["under_defined_sketches"]
    finally:
        await call("close_part")


async def main():
    server = StdioServerParameters(command=sys.executable, args=["-m", "solidworks_mcp.server"])
    async with stdio_client(server) as streams, ClientSession(*streams) as client:
        await check(client)


if __name__ == "__main__":
    asyncio.run(main())
