"""Check that a standalone lokra build starts, serves MCP, parses SQL and verifies TLS, with no database needed.

    python scripts/smoke_standalone.py path/to/lokra

The release workflow runs this against the build on every platform before publishing it.
"""
from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import jwt
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

POLICY = """database: {host: 127.0.0.1, port: 1, dbname: shop}
agents:
  support-bot:
    read: {orders: "*"}
  portal-bot:
    rows: {column: account_id, claim: account}
    read: {orders: "*"}
issuers:
  smoke:
    agents: [portal-bot]
"""


async def serve(binary: str, config: str) -> None:
    params = StdioServerParameters(command=binary, args=["--config", config, "serve", "--dev-agent", "support-bot"])
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            names = {tool.name for tool in (await session.list_tools()).tools}
            assert {"list_tables", "query", "propose_write", "execute_write"} <= names, names
            result = await session.call_tool("query", {"sql": "DROP TABLE orders"})
            text = " ".join(getattr(part, "text", "") for part in result.content)
            assert "only SELECT" in text, text


async def who(binary: str, config: str, token: str) -> dict:
    params = StdioServerParameters(command=binary, args=["--config", config, "serve"],
                                   env={**os.environ, "LOKRA_TOKEN": token})
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            result = await session.call_tool("whoami", {})
            return json.loads(result.content[0].text)


def main() -> int:
    path = Path(sys.argv[1])
    if sys.platform == "win32" and path.suffix != ".exe":
        path = path.with_suffix(".exe")
    binary = str(path.resolve())
    print(subprocess.run([binary, "--version"], capture_output=True, text=True, check=True).stdout.strip())
    with tempfile.TemporaryDirectory() as tmp:
        config = Path(tmp) / "policies.yaml"
        config.write_text(POLICY, encoding="utf-8")
        asyncio.run(asyncio.wait_for(serve(binary, str(config)), 90))
        print("serves MCP over stdio and refuses a DROP without a database")
        key = subprocess.run([binary, "--config", str(config), "issuer-key", "smoke"], capture_output=True, text=True,
                             check=True).stdout.strip()
        token = jwt.encode({"agent": "portal-bot", "sub": "smoke-user", "account": 7, "exp": int(time.time()) + 300},
                           key, algorithm="HS256", headers={"kid": "smoke"})
        me = asyncio.run(asyncio.wait_for(who(binary, str(config), token), 90))
        assert me["on_behalf_of"] == "smoke-user" and me["rows"] == "rows where account_id in ['7']", me
        print("accepts a token an app signed, locked to the rows it names")
        sync = subprocess.run([binary, "--config", str(config), "cloud", "--once"], capture_output=True, text=True,
                              timeout=60, env={**os.environ, "LOKRA_CLOUD_TOKEN": "lkg_release_smoke_test"})
        output = sync.stdout + sync.stderr
        assert "does not recognise this gate token" in output, output
    print("reaches Lokra Cloud over verified TLS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
