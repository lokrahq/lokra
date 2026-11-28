import json
import time

import jwt
import psycopg
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa

from lokra import identity, scope, tokens
from lokra.config import LAB_ADMIN_DSN, load_config
from lokra.gateway import Gateway, GatewayError, decide
from lokra.provision import provision

ISSUER = "https://login.example.test/"

POLICY = f"""
database: {{host: 127.0.0.1, port: 55432, dbname: clinic}}
agents:
  test-frontdesk:
    rows: {{column: clinic_id, per_request: true, tables: {{clinics: id}}}}
    read:
      clinics: "*"
      patients: [id, clinic_id, full_name]
      appointments: "*"
    write:
      appointments: [update]
  test-portal:
    rows: {{column: clinic_id, claim: clinic}}
    read:
      patients: [id, clinic_id]
issuers:
  webapp:
    agents: [test-portal]
identity:
  issuer: {ISSUER}
  audience: lokra-tests
  jwks_url: {ISSUER}jwks
"""

ROLES = ("lokra_test_frontdesk", "lokra_test_portal")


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


def as_clinic(cfg, *clinics, agent="test-frontdesk"):
    return Gateway(cfg, tokens.mint(cfg.signing_key(), agent, "pytest", 300, rows=list(clinics) or None))


def raw(cfg, agent="test-frontdesk"):
    role = cfg.agent(agent).role
    return psycopg.connect(host="127.0.0.1", port=55432, dbname="clinic", user=role,
                           password=cfg.db_secrets()[role], autocommit=True)


def test_each_request_sees_only_the_clinic_it_names(cfg):
    sql = "SELECT DISTINCT clinic_id FROM patients ORDER BY 1"
    assert as_clinic(cfg, 1).query(sql)["rows"] == [[1]]
    assert as_clinic(cfg, 2).query(sql)["rows"] == [[2]]
    assert as_clinic(cfg, 1, 3).query(sql)["rows"] == [[1], [3]]
    assert as_clinic(cfg, 2).query("SELECT id FROM clinics")["rows"] == [[2]]
    assert "clinic_id in ['2']" in as_clinic(cfg, 2).list_tables()["note"]


def test_a_request_that_names_no_rows_is_refused_and_logged(cfg):
    with pytest.raises(GatewayError, match="names none"):
        as_clinic(cfg).query("SELECT count(*) FROM patients")
    last = cfg.ledger_path.read_text().splitlines()[-1]
    assert '"denied"' in last and "test-frontdesk" in last


def test_database_refuses_any_scope_the_gate_did_not_sign(cfg):
    key = scope.key(cfg.signing_key())
    role = cfg.agent("test-frontdesk").role
    good = scope.sign(key, role, ["1"])
    tampered = good.replace('"rows":["1"]', '"rows":["2"]')
    forged = json.dumps({"exp": int(time.time()) + 60, "kid": scope.key_id(key), "role": role,
                         "rows": ["2"]}, separators=(",", ":")) + "." + "0" * 64
    attempts = {
        "": "does not say whose rows",
        "not a scope at all": "does not say whose rows",
        tampered: "not valid",
        forged: "not valid",
        scope.sign(scope.key(b"another gate"), role, ["2"]): "not valid",
        scope.sign(key, cfg.agent("test-portal").role, ["2"]): "another agent",
        scope.sign(key, role, ["2"], ttl=-5): "expired",
    }
    with raw(cfg) as conn:
        with pytest.raises(psycopg.Error, match="does not say whose rows"):
            conn.execute("SELECT count(*) FROM patients")
        for value, error in attempts.items():
            conn.execute("SELECT set_config('lokra.scope', %s, false)", (value,))
            with pytest.raises(psycopg.Error, match=error):
                conn.execute("SELECT count(*) FROM patients")
        conn.execute("SELECT set_config('lokra.scope', %s, false)", (scope.sign(key, role, ["2"]),))
        assert conn.execute("SELECT DISTINCT clinic_id FROM patients").fetchall() == [(2,)]


def test_other_roles_still_see_every_row(cfg):
    with psycopg.connect(LAB_ADMIN_DSN) as admin:
        assert admin.execute("SELECT count(DISTINCT clinic_id) FROM patients").fetchone()[0] >= 3


def test_a_write_stays_with_the_clinic_it_was_proposed_for(cfg):
    sql = "UPDATE appointments SET reason = reason WHERE id IN (SELECT id FROM appointments ORDER BY id LIMIT 2)"
    proposed = as_clinic(cfg, 1).propose_write(sql, "touch two appointments")
    write_id = proposed["write_id"]
    with psycopg.connect(LAB_ADMIN_DSN) as admin:
        first_two = admin.execute("SELECT clinic_id FROM appointments WHERE clinic_id = 1 ORDER BY id LIMIT 2").fetchall()
    assert proposed["would_affect_rows"] == len(first_two) == 2
    decide(cfg, write_id, True, "pytest")
    for wrong in (as_clinic(cfg, 2), as_clinic(cfg, 1, 2)):
        with pytest.raises(GatewayError, match="unknown write_id"):
            wrong.write_status(write_id)
        with pytest.raises(GatewayError, match="unknown write_id"):
            wrong.execute_write(write_id)
    done = as_clinic(cfg, 1).execute_write(write_id)
    assert done["status"] == "executed" and done["affected_rows"] == 2 and done["scope"] == "clinic_id 1"


def test_tokens_an_app_signs_with_its_issuer_key(cfg):
    key = identity.issuer_key(cfg, "webapp")

    def app_token(claims, secret=key, kid="webapp"):
        return jwt.encode({"exp": int(time.time()) + 300, **claims}, secret, algorithm="HS256", headers={"kid": kid})

    portal = Gateway(cfg, app_token({"agent": "test-portal", "sub": "ann@clinic2", "clinic": 2}))
    assert portal.query("SELECT DISTINCT clinic_id FROM patients")["rows"] == [[2]]
    assert portal.whoami()["on_behalf_of"] == "ann@clinic2"
    refused = {
        "not valid": app_token({"agent": "test-portal", "clinic": 2}, secret="not the key the gate gave this app, but long"),
        "may not mint tokens for test-frontdesk": app_token({"agent": "test-frontdesk", "rows": [2]}),
        "longer than 8 hours": app_token({"agent": "test-portal", "clinic": 2, "exp": int(time.time()) + 9 * 3600}),
        "does not know": app_token({"agent": "test-portal", "clinic": 2}, kid="otherapp"),
        "expired": app_token({"agent": "test-portal", "clinic": 2, "exp": int(time.time()) - 120}),
        "names none": app_token({"agent": "test-portal"}),
    }
    for error, token in refused.items():
        with pytest.raises(GatewayError, match=error):
            Gateway(cfg, token).query("SELECT count(*) FROM patients")
    old = key
    assert identity.issuer_key(cfg, "webapp", rotate=True) != old
    with pytest.raises(GatewayError, match="not valid"):
        Gateway(cfg, app_token({"agent": "test-portal", "clinic": 2}, secret=old)).query("SELECT 1")


@pytest.fixture
def provider(monkeypatch):
    private = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    public = jwt.PyJWK.from_dict({**json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(private.public_key())),
                                  "kid": "k1", "alg": "RS256"})

    class Keys:
        def get_signing_key_from_jwt(self, token):
            return public

    monkeypatch.setattr(identity, "_key_client", lambda login: Keys())

    def login(claims, issuer=ISSUER, audience="lokra-tests", key=private, algorithm="RS256"):
        body = {"iss": issuer, "aud": audience, "sub": "user-7", "exp": int(time.time()) + 300, **claims}
        return jwt.encode(body, key, algorithm=algorithm, headers={"kid": "k1"})

    return login


def test_login_tokens_from_the_apps_identity_provider(cfg, provider):
    agent = tokens.mint(cfg.signing_key(), "test-portal", "portal-backend", 300)
    gw = Gateway(cfg, agent, provider({"clinic": 3, "email": "bo@clinic3.example"}))
    assert gw.query("SELECT DISTINCT clinic_id FROM patients")["rows"] == [[3]]
    assert gw.whoami()["on_behalf_of"] == "bo@clinic3.example"
    assert '"on_behalf_of": "bo@clinic3.example"' in cfg.ledger_path.read_text().splitlines()[-1]
    refused = {
        "Audience": provider({"clinic": 3}, audience="another-app"),
        "does not trust": provider({"clinic": 3}, issuer="https://evil.example/"),
        "not valid": provider({"clinic": 3}, key="a shared secret pretending to be the provider", algorithm="HS256"),
        "has no clinic claim": provider({}),
        "expired": provider({"clinic": 3, "exp": int(time.time()) - 120}),
    }
    for error, login in refused.items():
        with pytest.raises(GatewayError, match=error):
            Gateway(cfg, agent, login).query("SELECT count(*) FROM patients")
    mismatched = tokens.mint(cfg.signing_key(), "test-frontdesk", "pytest", 300, rows=[1])
    with pytest.raises(GatewayError, match="name different rows"):
        Gateway(cfg, mismatched, provider({"rows": [3]})).query("SELECT 1")


def test_login_token_reaches_the_gate_over_http(cfg, provider):
    import asyncio
    import socket
    import threading

    import uvicorn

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
    from mcp import ClientSession
    from mcp.client.streamable_http import create_mcp_http_client, streamable_http_client

    async def ask_lokra(sql: str, agent_token: str, login_token: str):
        headers = {"Authorization": f"Bearer {agent_token}", "X-Lokra-User": login_token}
        async with create_mcp_http_client(headers=headers) as http:
            async with streamable_http_client(f"http://127.0.0.1:{port}/mcp", http_client=http) as (read, write):
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    return await session.call_tool("query", {"sql": sql})

    agent = tokens.mint(cfg.signing_key(), "test-portal", "portal-backend", 60)
    try:
        result = asyncio.run(ask_lokra("SELECT DISTINCT clinic_id FROM patients", agent, provider({"clinic": 2})))
        assert not result.is_error and json.loads(result.content[0].text)["rows"] == [[2]]
    finally:
        server.should_exit = True


def test_switching_back_to_a_fixed_lock_takes_the_scope_function_away(tmp_path):
    policy = POLICY.replace("test-frontdesk", "test-switcher").replace("test-portal", "test-switcher-portal")
    (tmp_path / "policies.yaml").write_text(policy)
    cfg = load_config(tmp_path / "policies.yaml")
    provision(cfg, LAB_ADMIN_DSN)
    check = "SELECT has_function_privilege('lokra_test_switcher', 'lokra.rows()', 'EXECUTE')"
    try:
        with psycopg.connect(LAB_ADMIN_DSN) as admin:
            assert admin.execute(check).fetchone()[0]
        (tmp_path / "policies.yaml").write_text(policy.replace("per_request: true", "values: [1]"))
        cfg = load_config(tmp_path / "policies.yaml")
        provision(cfg, LAB_ADMIN_DSN)
        with psycopg.connect(LAB_ADMIN_DSN) as admin:
            assert not admin.execute(check).fetchone()[0]
        out = Gateway(cfg, tokens.mint(cfg.signing_key(), "test-switcher", "pytest", 60)).query(
            "SELECT DISTINCT clinic_id FROM patients")
        assert out["rows"] == [[1]]
    finally:
        with psycopg.connect(LAB_ADMIN_DSN, autocommit=True) as admin:
            for role in ("lokra_test_switcher", "lokra_test_switcher_portal"):
                admin.execute(f"DROP OWNED BY {role}")
                admin.execute(f"DROP ROLE {role}")
