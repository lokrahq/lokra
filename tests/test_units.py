import json
import time
from pathlib import Path

import pytest

from lokra import introspect, sqlcheck, tokens
from lokra.ledger import Ledger
from lokra.masking import Masker, luhn_valid, medicare_valid

REJECT_READ = [
    "SELECT 1; DROP TABLE customers",
    "COMMIT; DROP TABLE customers",
    "WITH d AS (DELETE FROM orders RETURNING *) SELECT count(*) FROM d",
    "SELECT * INTO stolen FROM customers",
    "RESET ROLE",
    "SET ROLE postgres",
    "SELECT * FROM orders FOR UPDATE",
    "UPDATE orders SET status = 'x'",
    "COPY customers TO '/tmp/x'",
    "VACUUM",
    "",
    "SELEC broken",
]
ALLOW_READ = [
    "SELECT 1",
    "SELECT * FROM customers WHERE full_name LIKE '%a%'",
    "WITH x AS (SELECT id FROM customers) SELECT count(*) FROM x",
    "SELECT id FROM customers UNION SELECT id FROM orders",
    "SELECT 1;",
]


@pytest.mark.parametrize("sql", REJECT_READ)
def test_read_rejects(sql):
    with pytest.raises(sqlcheck.SqlRejected):
        sqlcheck.check_read(sql)


@pytest.mark.parametrize("sql", ALLOW_READ)
def test_read_allows(sql):
    assert sqlcheck.check_read(sql).kind == "read"


def test_write_checks():
    assert sqlcheck.check_write("UPDATE orders SET status='x' WHERE id=1").warnings == []
    assert sqlcheck.check_write("DELETE FROM orders").warnings
    for bad in ["DROP TABLE x", "SELECT 1", "UPDATE a SET b=1; DROP TABLE x"]:
        with pytest.raises(sqlcheck.SqlRejected):
            sqlcheck.check_write(bad)


def test_checksums():
    assert medicare_valid("4332 18195 7")
    assert not medicare_valid("4332 18194 7")
    assert luhn_valid("8003 6000 1338 9082")
    assert not luhn_valid("8003 6000 1338 9083")


def test_masker_columns_and_detectors():
    m = Masker({"medicare_number": "last4", "dob": "year_only", "email": "redact"},
               ["ihi", "medicare", "email", "au_phone"])
    rows, counts = m.mask_rows(
        ["medicare_number", "alias", "note", "dob"],
        [("4332 18195 7", "4332 18195 7",
          "IHI 8003 6000 1338 9082, call 0435 833 765 or a@b.com. Ref 1234 56789 0", "2006-07-12")],
    )
    medicare_col, alias, note, dob = rows[0]
    assert medicare_col == "******1957"
    assert alias == "[MEDICARE]"
    assert "[IHI]" in note and "[PHONE]" in note and "[EMAIL]" in note
    assert "1234 56789 0" in note
    assert dob == "2006"
    assert counts["medicare"] == 1


def test_tokens_roundtrip_expiry_and_tamper():
    key = b"k" * 32
    t = tokens.mint(key, "bot", "eshan", 60)
    assert tokens.verify(key, t)["agent"] == "bot"
    with pytest.raises(tokens.TokenError, match="expired"):
        tokens.verify(key, t, now=time.time() + 61)
    with pytest.raises(tokens.TokenError, match="signature"):
        tokens.verify(b"x" * 32, t)
    prefix, body, sig = t.split(".")
    forged = tokens._b64(json.dumps({"agent": "admin", "exp": 9e12}).encode())
    with pytest.raises(tokens.TokenError, match="signature"):
        tokens.verify(key, f"{prefix}.{forged}.{sig}")
    with pytest.raises(tokens.TokenError):
        tokens.mint(key, "bot", "eshan", 9 * 3600)


def _ledger(tmp_path: Path) -> Ledger:
    led = Ledger(tmp_path / "ledger.jsonl", b"k" * 32)
    for i in range(5):
        led.append({"event": "read", "agent": "bot", "rows": i})
    return led


def test_ledger_verifies(tmp_path):
    assert _ledger(tmp_path).verify()[0]


def test_ledger_detects_edit(tmp_path):
    led = _ledger(tmp_path)
    lines = led.path.read_text().splitlines()
    entry = json.loads(lines[2]); entry["rows"] = 999
    lines[2] = json.dumps(entry, sort_keys=True)
    led.path.write_text("\n".join(lines) + "\n")
    ok, n, msg = led.verify()
    assert not ok and n == 3 and "modified" in msg


def test_ledger_detects_deletion(tmp_path):
    led = _ledger(tmp_path)
    lines = led.path.read_text().splitlines()
    del lines[1]
    led.path.write_text("\n".join(lines) + "\n")
    ok, n, msg = led.verify()
    assert not ok and "chain broken" in msg


def test_ledger_detects_forged_rehash(tmp_path):
    import hashlib
    from lokra.ledger import _canonical
    led = _ledger(tmp_path)
    lines = led.path.read_text().splitlines()
    entry = json.loads(lines[-1]); entry["rows"] = 0
    body = {k: v for k, v in entry.items() if k not in ("hash", "sig")}
    entry["hash"] = hashlib.sha256(_canonical(body)).hexdigest()
    lines[-1] = json.dumps(entry, sort_keys=True)
    led.path.write_text("\n".join(lines) + "\n")
    ok, _, msg = led.verify()
    assert not ok and "signature" in msg


@pytest.mark.parametrize("sql", [
    "SELECT pg_read_file('/etc/hostname')",
    "SELECT lo_import('/etc/passwd')",
    "SELECT set_config('role', 'postgres', false)",
    "SELECT nextval('customers_id_seq')",
    "SELECT dblink_exec('x')",
    "SELECT pg_sleep(30)",
    "SELECT pg_terminate_backend(1)",
    "SELECT full_name FROM customers WHERE EXISTS (SELECT pg_read_file('/x'))",
])
def test_read_rejects_dangerous_functions(sql):
    with pytest.raises(sqlcheck.SqlRejected, match="not allowed"):
        sqlcheck.check_read(sql)


@pytest.mark.parametrize("sql", [
    "SELECT count(*) FROM customers",
    "SELECT upper(full_name), now() FROM customers",
    "SELECT coalesce(reason, 'none') FROM orders",
])
def test_read_allows_safe_functions(sql):
    assert sqlcheck.check_read(sql).kind == "read"


def test_write_rejects_dangerous_functions():
    with pytest.raises(sqlcheck.SqlRejected, match="not allowed"):
        sqlcheck.check_write("UPDATE orders SET reason = pg_read_file('/etc/hostname') WHERE id = 1")


# ---- report -----------------------------------------------------------
def test_report_aggregates_and_flags():
    from lokra.report import build_report, format_text, to_dict
    entries = []
    entries += [{"event": "read", "agent": "bot", "on_behalf_of": "sam", "rows": 600,
                 "masked": {"medicare": 30, "column:last4": 25}, "tables": ["customers"]}]
    entries += [{"event": "rejected", "agent": "bot", "reason": "x"} for _ in range(4)]
    entries += [{"event": "write_proposed", "agent": "bot", "would_affect_rows": 1,
                 "warnings": ["no WHERE clause"]}]
    entries += [{"event": "write_executed", "agent": "bot", "affected_rows": 1}]
    entries += [{"event": "denied", "tool": "query", "reason": "expired"}]
    r = build_report(entries)
    bot = r["agents"]["bot"]
    assert bot.reads == 1 and bot.rows_read == 600 and bot.blocked == 4
    assert bot.masked_total == 55 and bot.writes_executed == 1
    assert r["identity_denials"] == 1
    kinds = {k for k, _ in bot.flags}
    assert {"probing", "broad_read", "phi_volume", "unscoped_write"} <= kinds
    assert "probing" in str(bot.flags)
    text = format_text(r, chain_ok=True)
    assert "bot (for sam)" in text and "chain verified" in text
    d = to_dict(r, chain_ok=True)
    assert d["risk_flags"] >= 4 and d["agents"][0]["agent"] == "bot"


def test_report_quiet_when_nothing_risky():
    from lokra.report import build_report
    entries = [{"event": "read", "agent": "bot", "on_behalf_of": "sam", "rows": 3,
                "masked": {"medicare": 1}, "tables": ["customers"]}]
    r = build_report(entries)
    assert r["total_flags"] == 0 and r["identity_denials"] == 0


def test_introspect_matcher_and_build_policy():
    import yaml

    from lokra.config import dump_policy
    from lokra.introspect import _match, build_policy

    assert _match("customer_email") == ("redact", "email")
    assert _match("home_phone") == ("last3", "phone")
    assert _match("date_of_birth") == ("year_only", None)
    assert _match("medicare_number") == ("last4", "medicare")
    assert _match("full_name") is None
    assert _match("cardiology_notes") is None  # short keyword 'card' must not substring-match
    assert _match("phoneNumber") == ("last3", "phone") and _match("customerDob") == ("year_only", None)
    assert _match("IHINumber") == ("last4", "ihi") and _match("userSsn") == ("last4", "us_ssn")
    assert _match("accountId") is None and _match("account_id") is None
    assert _match("accountNumber") == ("redact", None) and _match("bank_account_no") == ("redact", None)

    tables = {
        "customers": [("id", "integer"), ("email", "text"), ("mobile", "text"), ("full_name", "text")],
        "orders": [("id", "integer"), ("total", "numeric")],
    }
    doc = build_policy("postgresql://u:p@db.example:5432/shop", tables)
    assert doc["database"] == {"host": "db.example", "port": 5432, "dbname": "shop"}
    assert set(doc["agents"]["app-reader"]["read"]) == {"customers", "orders"}
    assert "rows" not in doc["agents"]["app-reader"]
    assert doc["masking"]["columns"] == {"email": "redact", "mobile": "last3"}
    assert doc["masking"]["detectors"] == ["au_phone", "card", "email", "phone"]
    assert yaml.safe_load(dump_policy(doc))["agents"]["app-reader"]["max_rows"] == 500


def test_evidence_pack(tmp_path):
    from lokra.config import load_config
    from lokra.evidence import build, format_markdown

    (tmp_path / "policies.yaml").write_text(
        "database: {host: 127.0.0.1, port: 5432, dbname: shop}\n"
        "agents:\n  bot:\n    read: {orders: \"*\"}\n    write: {orders: [update]}\n    max_rows: 100\n"
        "masking: {columns: {email: redact}, detectors: [email]}\n")
    cfg = load_config(tmp_path / "policies.yaml")
    entries = [
        {"event": "read", "agent": "bot", "rows": 3, "masked": {"column:redact": 2}, "tables": ["orders"]},
        {"event": "write_proposed", "agent": "bot", "would_affect_rows": 1},
        {"event": "write_approved", "agent": "bot", "decided_by": "alice"},
        {"event": "write_executed", "agent": "bot", "affected_rows": 1},
        {"event": "rejected", "agent": "bot", "reason": "nope"},
    ]
    ev = build(cfg, entries, True)
    assert ev["summary"] == {"agents": 1, "reads": 1, "blocked": 1, "writes_proposed": 1,
                             "writes_approved": 1, "writes_denied": 0, "writes_executed": 1, "writes_undone": 0,
                             "masked_total": 2}
    assert ev["change_control"]["approvers"] == ["alice"]
    assert ev["agents"][0]["role"] == "lokra_bot"
    md = format_markdown(ev)
    assert md.startswith("# Lokra evidence pack — shop")
    assert "Framework mapping" in md and "lokra_bot" in md and "alice" in md
    assert "ISO/IEC 27001:2022" in md and "Essential Eight" in md and "self-hosted" in md
    assert ev["health"] is False and "Healthcare Identifiers Act" not in md  # no IHI/Medicare here

    ev_broken = build(cfg, entries, False)
    assert "BROKEN" in format_markdown(ev_broken)

    # a policy that handles health identifiers gets the health-specific section
    (tmp_path / "health.yaml").write_text(
        "database: {host: 127.0.0.1, port: 5432, dbname: shop}\n"
        "agents:\n  bot:\n    read: {customers: \"*\"}\n    max_rows: 50\n"
        "masking: {columns: {medicare_number: last4}, detectors: [medicare]}\n")
    hcfg = load_config(tmp_path / "health.yaml")
    hmd = format_markdown(build(hcfg, entries, True))
    assert "Healthcare Identifiers Act" in hmd and "Notifiable Data Breaches" in hmd


def test_policy_check_analyze(tmp_path):
    from lokra.check import analyze
    from lokra.config import load_config

    (tmp_path / "policies.yaml").write_text(
        "database: {host: 127.0.0.1, port: 5432, dbname: shop}\n"
        "agents:\n  bot:\n    read: {customers: \"*\", ghost: \"*\"}\n    write: {orders: [update]}\n    max_rows: 50\n"
        "masking: {columns: {email: redact, missing_col: redact}, detectors: []}\n")
    cfg = load_config(tmp_path / "policies.yaml")
    colmap = {"customers": {"id", "email", "phone", "name"}, "orders": {"id", "total"}}
    findings = analyze(cfg, colmap)
    levels = [lvl for lvl, _ in findings]
    msgs = " ".join(m for _, m in findings)
    assert ("error", "bot: reads table 'ghost' which does not exist") in findings
    assert "customers.phone" in msgs and "no masking" in msgs   # phone flagged, unmasked
    assert "customers.email" not in msgs                        # email has a masking rule
    assert any(lvl == "warn" and "can write 'orders' but cannot read it" in m for lvl, m in findings)
    assert ("info", "masking rule for column 'missing_col' matches no column in the database") in findings
    assert "error" in levels and "warn" in levels and "info" in levels


def test_policy_check_clean(tmp_path):
    from lokra.check import analyze
    from lokra.config import load_config

    (tmp_path / "policies.yaml").write_text(
        "database: {host: 127.0.0.1, port: 5432, dbname: shop}\n"
        "agents:\n  bot:\n    read: {orders: [id, total]}\n    max_rows: 50\n"
        "masking: {columns: {}, detectors: []}\n")
    cfg = load_config(tmp_path / "policies.yaml")
    assert analyze(cfg, {"orders": {"id", "total", "note"}}) == []


def test_policy_check_views_under_a_row_lock(tmp_path):
    from lokra.check import analyze
    from lokra.config import load_config

    (tmp_path / "policies.yaml").write_text(
        "agents:\n"
        "  locked:\n    rows: {column: org, values: [1]}\n"
        "    read: {orders: '*', order_totals: '*', order_stats: '*', my_orders: '*'}\n"
        "  open:\n    read: {order_totals: '*', order_stats: '*'}\n")
    cfg = load_config(tmp_path / "policies.yaml")
    colmap = {"orders": {"id", "org"}, "order_totals": {"total"}, "order_stats": {"n"}, "my_orders": {"id"}}
    views = {"order_totals": "view", "order_stats": "materialized", "my_orders": "invoker_view"}
    findings = analyze(cfg, colmap, views)
    errors = " | ".join(m for lvl, m in findings if lvl == "error")
    assert len([1 for lvl, _ in findings if lvl == "error"]) == 2
    assert "locked: order_totals is a view, which runs with its owner's rights" in errors
    assert "SET (security_invoker = true)" in errors
    assert "locked: order_stats is a materialized view" in errors
    assert not any("my_orders" in m or m.startswith("open:") for _, m in findings)


def test_token_carries_purpose():
    key = b"k" * 32
    t = tokens.mint(key, "bot", "sam", 300, purpose="billing")
    assert tokens.verify(key, t)["purpose"] == "billing"
    assert "purpose" not in tokens.verify(key, tokens.mint(key, "bot", "sam", 300))


def test_purpose_of_use_enforced(tmp_path):
    from lokra.config import load_config
    from lokra.gateway import Gateway, GatewayError

    (tmp_path / "policies.yaml").write_text(
        "require_purpose: true\n"
        "database: {host: 127.0.0.1, port: 5432, dbname: shop}\n"
        "agents:\n  bot:\n    read: {orders: \"*\"}\n    purposes: [scheduling, billing]\n    max_rows: 10\n"
        "masking: {columns: {}, detectors: []}\n")
    cfg = load_config(tmp_path / "policies.yaml")
    key = cfg.signing_key()

    def who(purpose):
        return Gateway(cfg, tokens.mint(key, "bot", "sam", 300, purpose=purpose)).whoami()

    with pytest.raises(GatewayError):
        who(None)              # required but missing
    with pytest.raises(GatewayError):
        who("research")        # not in the agent's allowlist
    assert who("billing")["purpose"] == "billing"


def test_rows_config_and_check(tmp_path):
    from lokra.check import analyze
    from lokra.config import ConfigError, load_config
    p = tmp_path / "policies.yaml"
    p.write_text("agents:\n  bot:\n    rows: {column: org_id, values: [1, 'a'], tables: {orgs: id}}\n"
                 "    read: {orgs: '*', orders: '*', products: '*'}\n")
    a = load_config(p).agents["bot"]
    assert a.rows.column_for("orgs") == "id" and a.rows.column_for("orders") == "org_id"
    assert a.rows.describe() == "rows where org_id in [1, 'a'] (orgs: id)"
    findings = analyze(load_config(p), {"orgs": {"id"}, "orders": {"id", "org_id"}, "products": {"id"}})
    assert ("warn", "bot: sees every row of 'products', which has no 'org_id' column to lock rows by") in findings
    assert not any("'orders'" in m or "'orgs'" in m for _, m in findings)
    for bad in ("rows: {column: org_id}", "rows: {values: [1]}", "rows: {column: x, values: [true]}", "clinic_ids: [1]"):
        p.write_text(f"agents:\n  bot:\n    {bad}\n")
        with pytest.raises(ConfigError):
            load_config(p)


def test_schema_qualified_table_names(tmp_path):
    from lokra.config import ConfigError, load_config, normalize_table, split_table
    assert split_table("orders") == ("public", "orders")
    assert split_table("billing.invoices") == ("billing", "invoices")
    assert normalize_table("public.orders") == "orders"
    with pytest.raises(ConfigError):
        split_table("a.b.c")
    p = tmp_path / "policies.yaml"
    p.write_text("agents:\n  bot:\n    rows: {column: org_id, values: [1], tables: {public.orgs: id}}\n"
                 "    read: {public.orgs: '*', billing.invoices: '*'}\n    write: {billing.invoices: [update]}\n")
    a = load_config(p).agents["bot"]
    assert a.tables == ["billing.invoices", "orgs"] and a.schemas == ["billing", "public"]
    assert a.rows.column_for("orgs") == "id"
    assert sqlcheck.check_read("SELECT * FROM billing.invoices JOIN public.orgs o ON true").tables == \
        ["billing.invoices", "orgs"]


@pytest.mark.parametrize("text,label", [
    ("Card 4111 1111 1111 1111 on file", "[CARD]"),
    ("amex 3782-822463-10005", "[CARD]"),
    ("pay GB82 WEST 1234 5698 7654 32 today", "[IBAN]"),
    ("DE89370400440532013000", "[IBAN]"),
    ("SSN 078-05-1120", "[SSN]"),
    ("call +1 415 555 0132", "[PHONE]"),
    ("+44 20 7946 0958", "[PHONE]"),
    ("(415) 555-0132", "[PHONE]"),
])
def test_international_detectors_mask(text, label):
    from lokra.masking import DETECTORS
    assert label in Masker({}, list(DETECTORS)).scrub_text(text)


@pytest.mark.parametrize("text", [
    "bad card 4111 1111 1111 1112",
    "GB82 WEST 1234 5698 7654 33",
    "SSN 000-12-3456", "id 666-12-3456", "id 912-12-3456",
    "on 2026-11-25 at 10:30", "order 123456789", "ref 1234-5678",
    "version 1.2.3.4", "total 1,250,000.00", "ip 192.168.100.1",
])
def test_international_detectors_leave_ordinary_numbers(text):
    from lokra.masking import DETECTORS
    assert Masker({}, list(DETECTORS)).scrub_text(text) == text


def test_ihi_is_not_read_as_a_card():
    from collections import Counter
    from lokra.masking import DETECTORS
    counts = Counter()
    assert Masker({}, list(DETECTORS)).scrub_text("IHI 8003 6000 1338 9082", counts) == "IHI [IHI]"
    assert counts == {"ihi": 1}


MASKED = {"email", "phonenumber", "dob"}


@pytest.mark.parametrize("sql", [
    'SELECT * FROM "User"',
    'SELECT u.email AS email, u.* FROM "User" u',
    'SELECT id FROM "User" WHERE email = \'ana@acme.example\' ORDER BY lower(email)',
    'SELECT count(*) FROM "User" GROUP BY email',
    'SELECT x.email FROM (SELECT email FROM "User") x',
    'WITH x AS (SELECT email FROM "User") SELECT email FROM x',
    'SELECT id FROM "User" WHERE id IN (SELECT id FROM "User" WHERE lower(email) LIKE \'a%\')',
    'SELECT name FROM "Organization" UNION SELECT subject FROM "SupportTicket"',
])
def test_masked_columns_allowed_as_themselves(sql):
    sqlcheck.check_read(sql, MASKED)


@pytest.mark.parametrize("sql", [
    'SELECT row_to_json(u) FROM "User" u',
    'SELECT to_jsonb(u.*) FROM "User" u',
    'SELECT u FROM "User" u',
    'SELECT array_agg(email) FROM "User"',
    'SELECT email AS contact FROM "User"',
    'SELECT email::text FROM "User"',
    'SELECT (SELECT email FROM "User" LIMIT 1) AS x',
    'SELECT name FROM "Organization" UNION SELECT email FROM "User"',
    'SELECT e FROM (SELECT email FROM "User") AS t(e)',
    'WITH x(e) AS (SELECT email FROM "User") SELECT e FROM x',
    'SELECT x FROM "User", unnest(ARRAY[email]) AS x',
    'SELECT j.value FROM "User" u, LATERAL jsonb_each_text(to_jsonb(u)) j',
    'SELECT json_build_object(\'e\', "phoneNumber") FROM "User"',
    'SELECT row_number() OVER (ORDER BY dob) FROM "User"',
    'SELECT table_to_xml(\'"User"\', true, false, \'\')',
    'SELECT query_to_xml(\'select email from "User"\', true, false, \'\')',
])
def test_masked_columns_cannot_leave_under_another_name(sql):
    with pytest.raises(sqlcheck.SqlRejected):
        sqlcheck.check_read(sql, MASKED)


def test_masking_walks_json_and_arrays():
    m = Masker({"email": "redact", "dob": "year_only"}, ["email", "card"])
    rows, counts = m.mask_rows(["metadata", "tags"], [(
        {"email": "a@b.example", "profile": {"dob": "1990-04-02", "note": "card 4111 1111 1111 1111"},
         "ana@acme.example": 1},
        ["ok", "mail me at c@d.example"])])
    meta, tags = rows[0]
    assert meta == {"email": "[REDACTED]", "profile": {"dob": "1990", "note": "card [CARD]"}, "[EMAIL]": 1}
    assert tags == ["ok", "mail me at [EMAIL]"]
    assert counts == {"column:redact": 1, "column:year_only": 1, "card": 1, "email": 2}


def test_approval_rules_parse_and_decide(tmp_path):
    from lokra.config import ConfigError, load_config

    def agent(block):
        (tmp_path / "policies.yaml").write_text(
            "agents:\n  bot:\n    read: {orders: '*'}\n    write: {orders: [insert, update, delete]}\n" + block)
        return load_config(tmp_path / "policies.yaml").agent("bot").approval

    plain = agent("")
    assert not plain.automatic("update", 0) and plain.needed("delete") == 1
    rule = agent("    approval: {auto_max_rows: 5, auto_statements: [update, delete], two_people: [delete]}\n")
    assert rule.automatic("update", 5) and not rule.automatic("update", 6)
    assert not rule.automatic("insert", 1)
    assert not rule.automatic("delete", 1) and rule.needed("delete") == 2
    assert agent("    approval: {auto_max_rows: 2}\n").auto_statements == ("insert", "update")
    for bad, message in (("{auto_max_rows: -1}", "whole number"), ("{auto_max_rows: yes}", "whole number"),
                         ("{two_people: [drop]}", "insert, update and delete"), ("{auto: 5}", "unknown approval"),
                         ("[delete]", "should look like")):
        with pytest.raises(ConfigError, match=message):
            agent(f"    approval: {bad}\n")


def test_two_people_must_be_different_people(tmp_path):
    from lokra.config import load_config
    from lokra.gateway import GatewayError, _save_pending, decide

    (tmp_path / "policies.yaml").write_text("agents:\n  bot:\n    read: {orders: '*'}\n")
    cfg = load_config(tmp_path / "policies.yaml")
    _save_pending(cfg, {"id": "w_0001", "status": "pending", "agent": "bot", "sql": "DELETE FROM orders",
                        "approvals_needed": 2, "approvals": [], "created_at": time.time()})
    assert decide(cfg, "w_0001", True, "alice")["status"] == "pending"
    for same in ("alice", "Alice (cloud)", "alice (slack)"):
        with pytest.raises(GatewayError, match="needs a different person"):
            decide(cfg, "w_0001", True, same)
    record = decide(cfg, "w_0001", True, "bob (slack)")
    assert record["status"] == "approved" and record["approved_by"] == "alice, bob (slack)"
    events = [e["event"] for e in Ledger(cfg.ledger_path, cfg.signing_key()).entries()]
    assert events == ["write_partly_approved", "write_approved"]


def test_check_strict_fails_on_warnings(tmp_path, monkeypatch):
    import lokra.check
    from lokra.cli import main

    (tmp_path / "policies.yaml").write_text("agents:\n  bot:\n    read: {orders: '*'}\n")
    monkeypatch.setattr(lokra.check, "check", lambda cfg, dsn: [("warn", "bot: can read 'orders.phone' unmasked")])
    args = ["--config", str(tmp_path / "policies.yaml"), "check", "--dsn", "postgresql://db/shop"]
    assert main(args) == 0
    assert main(args + ["--strict"]) == 1



def test_a_write_that_only_changes_no_rows_is_not_flagged_unscoped():
    from lokra.report import build_report
    entries = [{"event": "write_proposed", "agent": "bot", "would_affect_rows": 0,
                "warnings": ["changes no rows: they may not exist, or be outside this agent's scope"]}]
    assert "unscoped_write" not in {k for k, _ in build_report(entries)["agents"]["bot"].flags}


def test_policy_editor_keeps_settings_it_does_not_show(tmp_path):
    from lokra.config import load_config
    from lokra.dashboard import _build_doc, policy_payload

    (tmp_path / "policies.yaml").write_text(
        "agents:\n  bot:\n    read: {orders: '*'}\n    write: {orders: [update]}\n"
        "    rate_limit: 30\n    approval: {auto_max_rows: 2, two_people: [delete]}\n")
    cfg = load_config(tmp_path / "policies.yaml")
    doc = _build_doc(cfg, policy_payload(cfg))
    assert doc["agents"]["bot"]["rate_limit"] == 30
    assert doc["agents"]["bot"]["approval"] == {"auto_max_rows": 2, "two_people": ["delete"]}


def test_an_unapproved_or_expired_write_is_refused_on_the_record(tmp_path):
    from lokra.config import load_config
    from lokra.gateway import Gateway, GatewayError, _save_pending

    (tmp_path / "policies.yaml").write_text("agents:\n  bot:\n    read: {orders: '*'}\n    write: {orders: [update]}\n")
    cfg = load_config(tmp_path / "policies.yaml")
    gw = Gateway(cfg, tokens.mint(cfg.signing_key(), "bot", "sam", 300))
    base = {"agent": "bot", "sql": "UPDATE orders SET x = 1 WHERE id = 1", "statement": "update",
            "tables": ["orders"], "created_at": time.time()}
    _save_pending(cfg, {**base, "id": "w_0002", "status": "pending"})
    _save_pending(cfg, {**base, "id": "w_0003", "status": "approved", "approved_at": time.time() - 7200})
    assert gw.write_status("w_0003")["status"] == "expired"
    for write_id, message in (("w_0002", "not approved"), ("w_0003", "expired")):
        with pytest.raises(GatewayError, match=message):
            gw.execute_write(write_id)
    refused = [e for e in Ledger(cfg.ledger_path, cfg.signing_key()).entries() if e["event"] == "write_refused"]
    assert [e["write_id"] for e in refused] == ["w_0002", "w_0003"]


@pytest.mark.parametrize("policy, message", [
    ("agents:\n  bot:\n    read: {orders: '*'}\n    max_row: 10\n", "unknown setting max_row"),
    ("agents:\n  bot:\n    read: {orders: 'id, name'}\n", "should be \"\\*\" or a list of columns"),
    ("agents:\n  bot:\n    read: {orders: '*'}\n    write: {orders: update}\n", "should list operations"),
    ("agents:\n  bot:\n    read: {orders: '*'}\n    write: {orders: [drop]}\n", "should list operations"),
    ("agents:\n  bot:\n    read: {orders: '*'}\n    max_rows: 0\n", "max_rows should be a whole number, 1 or more"),
    ("agents:\n  bot:\n    read: {orders: '*'}\n    rate_limit: -5\n", "rate_limit should be a whole number, 0 or more"),
    ("agents:\n  bot:\n    read: {orders: '*'}\nmasking: {columns: {card: last0}}\n", "unknown strategy 'last0'"),
    ("agents:\n  bot:\n    read: {orders: '*'}\nmasking: {columns: {card: lastx}}\n", "unknown strategy 'lastx'"),
    ("agents:\n  ops-bot:\n    read: {orders: '*'}\n  ops_bot:\n    read: {orders: '*'}\n", "would share the database role lokra_ops_bot"),
])
def test_policy_mistakes_are_refused_with_a_fix(tmp_path, policy, message):
    from lokra.config import ConfigError, load_config
    (tmp_path / "policies.yaml").write_text(policy)
    with pytest.raises(ConfigError, match=message):
        load_config(tmp_path / "policies.yaml")


def test_the_dashboard_counts_as_the_same_person_too(tmp_path):
    from lokra.config import load_config
    from lokra.gateway import GatewayError, _save_pending, decide

    (tmp_path / "policies.yaml").write_text("agents:\n  bot:\n    read: {orders: '*'}\n")
    cfg = load_config(tmp_path / "policies.yaml")
    _save_pending(cfg, {"id": "w_0004", "status": "pending", "agent": "bot", "sql": "DELETE FROM orders",
                        "approvals_needed": 2, "approvals": [], "created_at": time.time()})
    decide(cfg, "w_0004", True, "dana (dashboard)")
    with pytest.raises(GatewayError, match="needs a different person"):
        decide(cfg, "w_0004", True, "dana (cloud)")


def _append_many(path: str, worker: int) -> None:
    ledger = Ledger(Path(path), b"k")
    for i in range(25):
        ledger.append({"event": "read", "agent": f"w{worker}", "n": i})


def test_ledger_stays_one_chain_when_processes_append_at_once(tmp_path):
    import multiprocessing

    path = tmp_path / "ledger.jsonl"
    workers = [multiprocessing.get_context("spawn").Process(target=_append_many, args=(str(path), w)) for w in range(4)]
    for p in workers:
        p.start()
    for p in workers:
        p.join(60)
        assert p.exitcode == 0
    ledger = Ledger(path, b"k")
    assert [e["seq"] for e in ledger.entries()] == list(range(1, 101))
    assert ledger.verify()[0]


def test_admin_connections_give_up_after_ten_seconds_unless_told_otherwise(monkeypatch):
    seen = []
    monkeypatch.setattr(introspect.psycopg, "connect", lambda dsn, **kw: seen.append(kw.get("connect_timeout")))
    monkeypatch.delenv("PGCONNECT_TIMEOUT", raising=False)
    introspect.connect("postgresql://admin@db.internal/shop")
    introspect.connect("postgresql://admin@db.internal/shop?connect_timeout=30")
    monkeypatch.setenv("PGCONNECT_TIMEOUT", "3")
    introspect.connect("postgresql://admin@db.internal/shop")
    assert seen == [10, None, None]


def test_per_request_row_locks_issuers_and_logins_in_the_policy(tmp_path):
    from lokra.config import ConfigError, load_config

    def load(rows: str, extra: str = ""):
        (tmp_path / "policies.yaml").write_text(
            f"agents:\n  bot:\n    rows: {rows}\n    read: {{orders: '*'}}\n{extra}")
        return load_config(tmp_path / "policies.yaml")

    lock = load("{column: account_id, per_request: true}").agent("bot").rows
    assert lock.per_request and lock.claim == "rows" and lock.values == []
    assert lock.describe() == "rows where account_id is the one each request names"
    assert lock.describe(["42"]) == "rows where account_id in ['42']"
    assert load("{column: account_id, claim: org_id}").agent("bot").rows.per_request
    assert not load("{column: account_id, values: [1]}").agent("bot").rows.per_request
    cfg = load("{column: account_id, per_request: true}",
               "issuers: {webapp: {agents: [bot]}}\n"
               "identity: [{issuer: 'https://a.example/', audience: api}, {issuer: 'https://b.example/'}]\n")
    assert cfg.issuers == {"webapp": ["bot"]}
    assert [(l.issuer, l.audience) for l in cfg.logins] == [("https://a.example/", "api"), ("https://b.example/", None)]
    for rows, extra, message in (
            ("{column: account_id, per_request: true, values: [1]}", "", "both values and per_request"),
            ("{column: account_id}", "", "needs at least one value"),
            ("{column: account_id, per_request: yes please}", "", "true or false"),
            ("{column: account_id, per_request: true, claims: org}", "", "unknown rows setting claims"),
            ("{column: account_id, claim: ''}", "", "rows.claim names"),
            ("{column: account_id, per_request: true}", "issuers: {webapp: {agents: [nobody]}}\n", "does not define"),
            ("{column: account_id, per_request: true}", "issuers: {'web app': {agents: [bot]}}\n", "letters, numbers"),
            ("{column: account_id, per_request: true}", "issuers: {webapp: [bot]}\n", "should list the agents"),
            ("{column: account_id, per_request: true}", "identity: {issuer: 'http://a.example/'}\n", "https://"),
            ("{column: account_id, per_request: true}", "identity: {issuer: 'https://a/', scope: x}\n", "should look like")):
        with pytest.raises(ConfigError, match=message):
            load(rows, extra)


def test_scope_signature_matches_what_postgres_checks():
    import hashlib

    from lokra import scope

    key = scope.key(b"gate signing key")
    signed = scope.sign(key, "lokra_bot", [42, "a.b"])
    body, sig = signed[:-65], signed[-64:]
    inner, outer = scope._pads(key)
    assert signed[-65] == "."
    assert hashlib.sha256(outer + hashlib.sha256(inner + body.encode()).digest()).hexdigest() == sig
    assert json.loads(body)["rows"] == ["42", "a.b"] and json.loads(body)["role"] == "lokra_bot"
    assert scope.key(b"another gate") != key and len(scope.key_id(key)) == 16


def test_dashboard_editor_keeps_per_request_locks_and_identity_settings(tmp_path):
    from lokra.config import load_config
    from lokra.dashboard import _build_doc, policy_payload

    (tmp_path / "policies.yaml").write_text(
        "database: {host: 127.0.0.1, port: 5432, dbname: shop}\n"
        "agents:\n  bot:\n    rows: {column: account_id, claim: org_id}\n    read: {orders: '*'}\n"
        "issuers: {webapp: {agents: [bot]}}\n"
        "identity: {issuer: 'https://a.example/', audience: api}\n"
        "slack: {channel: C123}\n")
    cfg = load_config(tmp_path / "policies.yaml")
    payload = policy_payload(cfg)
    payload["agents"][0]["rows"] = {**payload["agents"][0]["rows"], "values": ""}
    doc = _build_doc(cfg, payload)
    assert doc["agents"]["bot"]["rows"] == {"column": "account_id", "per_request": True, "claim": "org_id"}
    assert doc["issuers"] == {"webapp": {"agents": ["bot"]}}
    assert doc["identity"] == {"issuer": "https://a.example/", "audience": "api"}
    assert doc["slack"] == {"channel": "C123"}
    assert "require_purpose" not in doc


def test_the_policy_checks_the_new_settings(tmp_path):
    from lokra.config import ConfigError, load_config
    for bad, message in (("approval: {run_when_approved: yes please}", "run_when_approved should be true or false"),
                         ("approval: {run_on_approve: true}", "unknown approval setting run_on_approve")):
        (tmp_path / "policies.yaml").write_text(f"agents:\n  a:\n    read: {{orders: '*'}}\n    {bad}\n")
        with pytest.raises(ConfigError, match=message):
            load_config(tmp_path / "policies.yaml")
    (tmp_path / "policies.yaml").write_text("pending_ttl_seconds: 0\nagents: {}\n")
    with pytest.raises(ConfigError, match="pending_ttl_seconds should be a whole number of seconds"):
        load_config(tmp_path / "policies.yaml")
