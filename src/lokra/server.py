from __future__ import annotations

import os

import anyio
from mcp.server import MCPServer
from mcp.server.mcpserver import Context
from mcp.server.mcpserver.exceptions import ToolError

from .config import Config, load_config
from .gateway import Gateway, GatewayError

INSTRUCTIONS = (
    "You are connected to a database through Lokra, a policy proxy. "
    "Call list_tables first to see what you may read. Use query for one SELECT at a time. "
    "Rows outside your scope are invisible, and sensitive values are masked. "
    "To change data, call propose_write. Small writes may be approved, or even run, by the policy at once. "
    "Otherwise one or two people must approve it, and the next_step field says where. While it waits, tell "
    "the user and carry on with other work. Call write_status with wait_seconds to wait for the decision "
    "instead of calling it repeatedly. Once approved, call execute_write, unless the policy runs approved "
    "writes itself, in which case write_status shows the result."
)


def _headers(ctx: Context):
    try:
        request = ctx.request_context.request
    except ValueError:
        return {}
    return {} if request is None else request.headers


def bearer_token(ctx: Context) -> str | None:
    scheme, _, value = _headers(ctx).get("authorization", "").partition(" ")
    if scheme.lower() != "bearer":
        return None
    return value.strip() or None


def user_token(ctx: Context) -> str | None:
    """The end user's login token, which a server-side agent forwards so Lokra knows whose rows to show."""
    return _headers(ctx).get("x-lokra-user", "").strip() or None


def build_server(cfg: Config, token: str | None = None, http: bool = False) -> MCPServer:
    """Over stdio every call uses `token`; over HTTP each request must carry its own bearer token."""
    server = MCPServer("lokra", instructions=INSTRUCTIONS)

    def call(ctx: Context, method: str, *args):
        gw = Gateway(cfg, bearer_token(ctx), user_token(ctx)) if http else Gateway(cfg, token)
        try:
            return getattr(gw, method)(*args)
        except GatewayError as e:
            raise ToolError(str(e)) from None

    @server.tool()
    def whoami(ctx: Context) -> dict:
        """Show which agent identity and human you are acting for, and when your access expires."""
        return call(ctx, "whoami")

    @server.tool()
    def list_tables(ctx: Context) -> dict:
        """List the tables and columns this agent may read or write."""
        return call(ctx, "list_tables")

    @server.tool()
    def query(sql: str, ctx: Context) -> dict:
        """Run ONE read-only SQL SELECT. Rows outside your scope are invisible and sensitive values are masked."""
        return call(ctx, "query", sql)

    @server.tool()
    def propose_write(sql: str, reason: str, ctx: Context) -> dict:
        """Propose ONE INSERT, UPDATE or DELETE. It is dry-run first. Small writes may be approved by policy at
        once (status approved, or executed if the policy runs approved writes); others wait for one or two
        people, and next_step says where and what to do meanwhile."""
        return call(ctx, "propose_write", sql, reason)

    @server.tool()
    async def write_status(write_id: str, ctx: Context, wait_seconds: int = 0) -> dict:
        """Check whether a proposed write is pending, approved, denied, executed, failed or expired. While it is
        pending, pass wait_seconds (up to 60) to wait for a decision instead of calling this repeatedly."""
        return await anyio.to_thread.run_sync(call, ctx, "write_status", write_id, wait_seconds)

    @server.tool()
    def execute_write(write_id: str, ctx: Context) -> dict:
        """Execute an approved write. It is refused, and nothing changes, if it would now change more rows
        than were approved."""
        return call(ctx, "execute_write", write_id)

    return server


def main() -> None:
    build_server(load_config(), os.environ.get("LOKRA_TOKEN")).run("stdio")


def main_http(host: str, port: int) -> None:
    build_server(load_config(), http=True).run("streamable-http", host=host, port=port,
                                               stateless_http=True, json_response=True)
