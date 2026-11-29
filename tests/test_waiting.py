import json
import threading
import time

import psycopg
import pytest

from lokra import controls, tokens
from lokra.config import LAB_ADMIN_DSN, load_config
from lokra.dashboard import writes_payload
from lokra.gateway import Gateway, GatewayError, _load_pending, _save_pending, decide
from lokra.provision import provision

POLICY = """
database: {host: 127.0.0.1, port: 55432, dbname: shop}
agents:
  test-runner:
    rows: {column: account_id, values: [3]}
    read: {orders: "*"}
    write: {orders: [update]}
    approval: {run_when_approved: true}
  test-auto-runner:
    rows: {column: account_id, values: [3]}
    read: {orders: "*"}
    write: {orders: [update]}
    approval: {auto_max_rows: 1, run_when_approved: true}
  test-waiter:
    rows: {column: account_id, values: [3]}
    read: {orders: "*"}
    write: {orders: [update]}
"""

ROLES = ("lokra_test_runner", "lokra_test_auto_runner", "lokra_test_waiter")


def _db_up() -> bool:
    try:
        psycopg.connect(LAB_ADMIN_DSN, connect_timeout=2).close()
        return True
    except psycopg.Error:
        return False


pytestmark = pytest.mark.skipif(not _db_up(), reason="lab database not running (docker compose up -d)")


@pytest.fixture(scope="module")
def cfg(tmp_path_factory):
    d = tmp_path_factory.mktemp("lokra")
    (d / "policies.yaml").write_text(POLICY)
    c = load_config(d / "policies.yaml")
    provision(c, LAB_ADMIN_DSN)
    yield c
    with psycopg.connect(LAB_ADMIN_DSN, autocommit=True) as admin:
        for role in ROLES:
            admin.execute(f"DROP OWNED BY {role}")
            admin.execute(f"DROP ROLE {role}")


@pytest.fixture
def admin():
    with psycopg.connect(LAB_ADMIN_DSN, autocommit=True) as c:
        yield c


def agent(cfg, name):
    return Gateway(cfg, tokens.mint(cfg.signing_key(), name, "pytest", 300))


def order(admin, n=0):
    return admin.execute("SELECT id FROM orders WHERE account_id = 3 ORDER BY id OFFSET %s LIMIT 1", (n,)).fetchone()[0]


def status(admin, order_id):
    return admin.execute("SELECT status FROM orders WHERE id = %s", (order_id,)).fetchone()[0]


def test_an_approved_write_runs_without_the_agent_coming_back(cfg, admin):
    oid = order(admin, 0)
    proposed = agent(cfg, "test-runner").propose_write(f"UPDATE orders SET status = 'shipped' WHERE id = {oid}", "ship it")
    assert proposed["status"] == "pending"
    assert "Lokra runs it as soon as it is approved" in proposed["next_step"]
    record = decide(cfg, proposed["write_id"], True, "pat")
    assert record["status"] == "executed" and record["affected_rows"] == 1 and record["undo_until"]
    assert status(admin, oid) == "shipped"
    later = agent(cfg, "test-runner").write_status(proposed["write_id"])
    assert later["status"] == "executed" and later["undo_until"]
    with pytest.raises(GatewayError, match="'executed', not approved"):
        agent(cfg, "test-runner").execute_write(proposed["write_id"])
    entries = [json.loads(line) for line in cfg.ledger_path.read_text().splitlines()]
    ran = [e for e in entries if e.get("write_id") == proposed["write_id"] and e["event"] == "write_executed"]
    assert len(ran) == 1 and ran[0]["tool"] == "run_when_approved" and ran[0]["approved_by"] == "pat"


def test_a_write_the_policy_approves_runs_straight_away(cfg, admin):
    oid = order(admin, 1)
    out = agent(cfg, "test-auto-runner").propose_write(f"UPDATE orders SET status = 'packed' WHERE id = {oid}", "pack")
    assert out["status"] == "executed" and out["affected_rows"] == 1
    assert out["next_step"] == "Approved by policy and run: it changed 1 row(s)."
    assert status(admin, oid) == "packed"


def test_an_approved_write_waits_while_the_agent_is_paused(cfg, admin):
    oid = order(admin, 2)
    before = status(admin, oid)
    proposed = agent(cfg, "test-runner").propose_write(f"UPDATE orders SET status = 'held' WHERE id = {oid}", "hold")
    controls.pause(cfg, "test-runner", "pytest")
    try:
        record = decide(cfg, proposed["write_id"], True, "pat")
        assert record["status"] == "approved" and status(admin, oid) == before
    finally:
        controls.resume(cfg, "test-runner")
    assert agent(cfg, "test-runner").execute_write(proposed["write_id"])["status"] == "executed"


def test_write_status_waits_for_the_decision(cfg, admin):
    oid = order(admin, 3)
    gw = agent(cfg, "test-waiter")
    proposed = gw.propose_write(f"UPDATE orders SET status = 'cancelled' WHERE id = {oid}", "customer asked")
    assert "Once it is approved, call execute_write" in proposed["next_step"]
    assert "wait_seconds" in proposed["next_step"] and "within 24 hours" in proposed["next_step"]
    threading.Timer(1.0, decide, (cfg, proposed["write_id"], True, "pat")).start()
    started = time.monotonic()
    out = gw.write_status(proposed["write_id"], wait_seconds=10)
    assert out["status"] == "approved" and 0.8 < time.monotonic() - started < 5
    started = time.monotonic()
    assert gw.write_status(proposed["write_id"], wait_seconds=10)["status"] == "approved"
    assert time.monotonic() - started < 0.5
    for bad in (-1, 61, True):
        with pytest.raises(GatewayError, match="wait_seconds should be a whole number from 0 to 60"):
            gw.write_status(proposed["write_id"], wait_seconds=bad)


def test_a_write_left_waiting_expires(cfg, admin):
    gw = agent(cfg, "test-waiter")
    proposed = gw.propose_write(f"UPDATE orders SET status = 'cancelled' WHERE id = {order(admin, 4)}", "old")
    record = _load_pending(cfg, proposed["write_id"])
    record["created_at"] -= cfg.pending_ttl_seconds + 1
    _save_pending(cfg, record)
    assert gw.write_status(proposed["write_id"])["status"] == "expired"
    with pytest.raises(GatewayError, match="expired after waiting 24 hours for a decision; the agent has to propose it again"):
        decide(cfg, proposed["write_id"], True, "pat")
    with pytest.raises(GatewayError, match="'expired', not approved"):
        gw.execute_write(proposed["write_id"])
    writes = writes_payload(cfg, recent=50)
    assert proposed["write_id"] not in [w["id"] for w in writes["pending"]]
    assert {"id": proposed["write_id"], "status": "expired"}.items() <= next(
        w for w in writes["recent"] if w["id"] == proposed["write_id"]).items()


def test_next_step_names_where_people_approve(cfg, admin, tmp_path):
    policy = POLICY.replace("agents:", "slack: {channel: C1, approvers: [U1]}\npending_ttl_seconds: 5400\nagents:", 1)
    (tmp_path / "policies.yaml").write_text(policy)
    other = load_config(tmp_path / "policies.yaml", home=cfg.home)
    (cfg.home / "cloud.json").write_text("{}")
    try:
        out = agent(other, "test-waiter").propose_write(f"UPDATE orders SET status = 'x' WHERE id = {order(admin, 5)}", "x")
    finally:
        (cfg.home / "cloud.json").unlink()
    assert f"approve it in Slack, in Lokra Cloud or with `lokra approve {out['write_id']}`" in out["next_step"]
    assert "within 90 minutes" in out["next_step"]


def test_waiting_over_http_does_not_hold_up_other_requests(cfg, admin):
    import asyncio
    import socket

    import uvicorn
    from mcp import ClientSession
    from mcp.client.streamable_http import create_mcp_http_client, streamable_http_client

    from lokra.server import build_server

    app = build_server(cfg, http=True).streamable_http_app(stateless_http=True, json_response=True)
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    threading.Thread(target=server.run, daemon=True).start()
    deadline = time.time() + 10
    while not server.started and time.time() < deadline:
        time.sleep(0.05)
    token = tokens.mint(cfg.signing_key(), "test-waiter", "pytest", 60)
    proposed = agent(cfg, "test-waiter").propose_write(
        f"UPDATE orders SET status = 'cancelled' WHERE id = {order(admin, 6)}", "over http")

    async def call(tool: str, args: dict):
        async with create_mcp_http_client(headers={"Authorization": f"Bearer {token}"}) as http:
            async with streamable_http_client(f"http://127.0.0.1:{port}/mcp", http_client=http) as (read, write):
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    if tool == "list":
                        return (await session.list_tools()).tools
                    started = time.monotonic()
                    result = await session.call_tool(tool, args)
                    return json.loads(result.content[0].text), time.monotonic() - started

    async def both():
        waiting = asyncio.create_task(call("write_status", {"write_id": proposed["write_id"], "wait_seconds": 3}))
        await asyncio.sleep(0.3)
        quick = await call("query", {"sql": "SELECT count(*) FROM orders"})
        return quick, await waiting

    try:
        tools = {t.name: t for t in asyncio.run(call("list", {}))}
        assert "wait_seconds" in tools["write_status"].input_schema["properties"]
        (rows, quick_time), (status_out, waited) = asyncio.run(both())
        assert rows["rows"] and quick_time < 1.5
        assert status_out["status"] == "pending" and waited >= 2.5
    finally:
        server.should_exit = True


def test_whoami_says_how_writes_get_approved(cfg):
    assert agent(cfg, "test-auto-runner").whoami()["writes"] == {
        "approved_in": ["with `lokra approve <write_id>`"], "approved_by_policy": "update changing up to 1 row(s)",
        "two_people": [], "run_when_approved": True, "waits_up_to": "24 hours"}
    assert agent(cfg, "test-waiter").whoami()["writes"]["approved_by_policy"] is None
