"""Compare remote MCP tools with deployed Setwise and verify disposable writes."""

import argparse
import asyncio
import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from uuid import uuid4

import httpx
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.client.streamable_http import streamable_http_client


async def tool_catalog(client):
    catalog = {}
    cursor = None
    seen_cursors = set()
    while True:
        page = await client.list_tools(cursor=cursor)
        for tool in page.tools:
            if tool.name in catalog:
                raise ValueError(f"Duplicate tool: {tool.name}")
            catalog[tool.name] = {
                "inputSchema": tool.inputSchema,
                "outputSchema": tool.outputSchema,
            }
        cursor = page.nextCursor
        if cursor is None:
            return catalog
        if cursor in seen_cursors:
            raise ValueError("Repeated tools/list cursor")
        seen_cursors.add(cursor)


def compare_catalogs(expected, actual):
    missing = sorted(expected.keys() - actual.keys())
    extra = sorted(actual.keys() - expected.keys())
    changed = sorted(name for name in expected.keys() & actual.keys()
                     if expected[name] != actual[name])
    if missing or extra or changed:
        raise ValueError(f"Tool parity failed: missing={missing}, extra={extra}, schema changes={changed}")


async def call(client, name, arguments=None):
    result = await client.call_tool(name, arguments or {})
    if result.isError:
        raise ValueError(f"{name} returned an MCP error")
    if result.structuredContent is not None:
        return result.structuredContent
    if len(result.content) == 1 and result.content[0].type == "text":
        return json.loads(result.content[0].text)
    raise ValueError(f"{name} returned no JSON result")


async def verify_writes(client):
    state = await call(client, "workout_state")
    if state["active_session"] is not None or state["sessions"]:
        raise ValueError("Write checks require an empty disposable workout database")

    await call(client, "start_session", {
        "request_id": str(uuid4()), "title": "Synthetic MCP verification",
    })
    session = (await call(client, "workout_state"))["active_session"]
    request = {
        "request_id": str(uuid4()),
        "session_id": session["id"],
        "expected_revision": session["revision"],
        "exercise": "Row",
        "load": "40",
        "unit": "lb",
        "reps": 10,
    }
    missing_unit = {key: value for key, value in request.items() if key != "unit"}
    if not (await client.call_tool("log_set", missing_unit)).isError:
        raise ValueError("log_set accepted a missing unit")
    if (await call(client, "workout_state"))["active_session"] != session:
        raise ValueError("Missing-unit request changed the session")

    await call(client, "log_set", request)
    saved = (await call(client, "workout_state"))["active_session"]
    if len(saved["sets"]) != 1 or saved["sets"][0]["unit"] != "lb":
        raise ValueError("Expected exactly one saved lb set")
    if saved["revision"] <= session["revision"]:
        raise ValueError("Saving the set did not advance the revision")

    await call(client, "log_set", request)
    if (await call(client, "workout_state"))["active_session"] != saved:
        raise ValueError("Replaying the request changed the session")

    stale = await client.call_tool("log_set", {**request, "request_id": str(uuid4())})
    if not stale.isError or not any("revision_conflict" in getattr(item, "text", "")
                                    for item in stale.content):
        raise ValueError("Expected a revision_conflict for a new request with a stale revision")
    if (await call(client, "workout_state"))["active_session"] != saved:
        raise ValueError("Stale request changed the session")

    await call(client, "log_set", {
        **request, "request_id": str(uuid4()), "expected_revision": saved["revision"], "unit": "kg",
    })
    sets = (await call(client, "workout_state"))["active_session"]["sets"]
    if len(sets) != 2 or {item["unit"] for item in sets} != {"kg", "lb"}:
        raise ValueError("Expected one saved set in each explicit unit")


async def main(args, token):
    install = args.install_dir.resolve()
    app_dir = Path(__file__).resolve().parents[1] if args.checkout else install / "app"
    python = sys.executable if args.checkout else str(install / "venv/bin/python")
    with TemporaryDirectory(prefix="setwise-mcp-verification-") as temp:
        workouts = str(Path(temp) / "workouts.sqlite3")
        nutrition = str(Path(temp) / "nutrition.sqlite3")
        stdio_args = ["-m", "workout.mcp_server", "--nutrition-db", nutrition]
        if not args.checkout:
            stdio_args.extend(["--history-db", workouts])
        params = StdioServerParameters(
            command=python,
            args=stdio_args,
            cwd=app_dir,
            env={"WORKOUT_DB": workouts, "PYTHONSAFEPATH": "", "PYTHONPATH": ""},
        )
        async with stdio_client(params) as (read, write):
            async with ClientSession(read, write) as client:
                await client.initialize()
                expected = await tool_catalog(client)
                await verify_writes(client)

    if args.snapshot:
        with args.snapshot.open("x", encoding="utf-8") as output:
            json.dump(expected, output, indent=2, sort_keys=True)
            output.write("\n")
    baseline = "Checkout stdio" if args.checkout else "Deployed stdio"
    print(f"{baseline}: {len(expected)} tools. Disposable write checks passed.")

    if args.http_url:
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        async with httpx.AsyncClient(headers=headers, timeout=30) as http:
            async with streamable_http_client(args.http_url, http_client=http) as (read, write, _):
                async with ClientSession(read, write) as client:
                    await client.initialize()
                    actual = await tool_catalog(client)
                    compare_catalogs(expected, actual)
                    print(f"Remote HTTP: all {len(actual)} tools and schemas match.")
                    if args.write_check_disposable_http:
                        await verify_writes(client)
                        print("Remote HTTP: disposable write checks passed. Synthetic session left in the test database.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--checkout", action="store_true", help="Use this checkout as the stdio baseline.")
    source.add_argument("--install-dir", type=Path, default=Path.home() / ".local/share/setwise")
    parser.add_argument("--snapshot", type=Path, help="Write the baseline catalog to a new JSON file.")
    parser.add_argument("--http-url", help="Compare tools over HTTP. Set SETWISE_VERIFY_BEARER_TOKEN for auth.")
    parser.add_argument(
        "--write-check-disposable-http", action="store_true",
        help="Also write a synthetic workout to an empty disposable HTTP database. Requires a bearer token.",
    )
    args = parser.parse_args()
    token = os.environ.get("SETWISE_VERIFY_BEARER_TOKEN")
    if args.write_check_disposable_http and not (args.http_url and token):
        parser.error("--write-check-disposable-http requires --http-url and SETWISE_VERIFY_BEARER_TOKEN")
    if args.http_url and token:
        url = httpx.URL(args.http_url)
        if url.scheme != "https" and not (url.scheme == "http" and url.host in {"127.0.0.1", "::1"}):
            parser.error("Bearer tokens require HTTPS or a literal loopback HTTP address")
    try:
        asyncio.run(main(args, token))
    except (ValueError, OSError) as error:
        sys.exit(str(error))
