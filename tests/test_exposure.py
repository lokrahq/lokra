import json
from datetime import datetime, timedelta

import psycopg
import pytest

from lokra import tokens
from lokra.cli import main
from lokra.config import LAB_ADMIN_DSN, load_config
from lokra.exposure import build, moment, render
from lokra.gateway import Gateway, decide, undo_write
from lokra.ledger import Ledger
from lokra.provision import provision


@pytest.fixture
def cfg(tmp_path):
    (tmp_path / "policies.yaml").write_text("agents:\n  bot:\n    read: {orders: '*'}\n")
    return load_config(tmp_path / "policies.yaml")


def write(cfg, *events):
    ledger = Ledger(cfg.ledger_path, cfg.signing_key())
    for event in events:
        ledger.append(event)


def read(agent="desk", scope=None, rows=3, keys=None, token="t1", user="ann", **extra):
    entry = {"event": "read", "agent": agent, "token_id": token, "on_behalf_of": user, "tables": ["orders"],
             "rows": rows, "masked": {"email": 1}, **extra}
    if scope is not None:
        entry["row_scope"] = scope
    if keys:
        entry["keys"] = {"table": "orders", "key": ["id"], "values": [[k] for k in keys]}
    return entry


def test_groups_reads_and_writes_by_whose_rows_they_touched(cfg):
    write(cfg,
          read(scope={"account_id": ["42"]}, keys=["1", "2"]),
          read(scope={"account_id": ["42"]}, keys=["2", "5"], user="bo"),
          read(scope={"account_id": ["57"]}, rows=1),
          read(agent="stats", scope={}, rows=10),
          read(agent="old", rows=4),
          {"event": "write_executed", "agent": "desk", "write_id": "w_1", "row_scope": {"account_id": ["42"]},
           "approved_by": "dana", "affected_rows": 2,
           "changed": {"table": "orders", "key": ["id"], "values": [["5"], ["9"]]}},
          {"event": "write_undone", "agent": "desk", "write_id": "w_1", "decided_by": "eve",
           "row_scope": {"account_id": ["42"]}, "changed": {"table": "orders", "key": ["id"], "values": [["5"], ["9"]]}},
          {"event": "rejected", "agent": "desk", "row_scope": {"account_id": ["42"]}},
          {"event": "denied", "reason": "token signature is invalid"})
    report = build(cfg)
    assert report["ledger"]["verified"]
    scopes = [s["scope"] for s in report["scopes"]]
    assert scopes == [{"column": "account_id", "values": ["42"]}, {"column": "account_id", "values": ["57"]},
                      "all rows", "not recorded"]
    first = report["scopes"][0]
    assert first["reads"] == 2 and first["rows_read"] == 6 and first["masked"] == 2 and first["writes"] == 1
    assert first["records"]["orders"]["values"] == [["1"], ["2"], ["5"], ["9"]]
    assert first["people"] == ["ann", "bo"]
    assert report["scopes"][1]["unkeyed_reads"] == 1
    assert report["writes"][0]["undone_by"] == "eve"
    assert report["blocked"] == {"rejected": 1}
    text = "\n".join(render(report))
    assert "account_id 42\n    2 reads returned 6 rows from orders · 2 values masked" in text
    assert "Records: orders id 1, 2, 5, 9" in text
    assert "All rows: agents without a row lock" in text and "Not recorded: entries written before" in text
    assert "w_1" in text and "undone by eve" in text and "Blocked: 1 (1 refused by the SQL check)" in text


def test_filters(cfg):
    write(cfg,
          read(scope={"account_id": ["42"]}, token="t1", user="ann"),
          read(scope={"account_id": ["57"]}, token="t2", user="bo"),
          read(agent="stats", scope={}, token="t3", user="cron"),
          read(agent="old", token="t4", user="cron"))
    assert [s["scope"]["values"] for s in build(cfg, token="t2")["scopes"]] == [["57"]]
    assert [s["scope"]["values"] for s in build(cfg, user="ann")["scopes"]] == [["42"]]
    assert [s["scope"] for s in build(cfg, agent="stats")["scopes"]] == ["all rows"]
    could = [s["scope"] for s in build(cfg, rows="42")["scopes"]]
    assert could == [{"column": "account_id", "values": ["42"]}, "all rows", "not recorded"]
    now = datetime.now().astimezone()
    assert build(cfg, since=now + timedelta(minutes=1))["scopes"] == []
    assert build(cfg, until=now - timedelta(minutes=1))["scopes"] == []
    assert len(build(cfg, since=moment(now.date().isoformat()))["scopes"]) == 4
    assert len(build(cfg, until=moment(now.date().isoformat(), end=True))["scopes"]) == 4


def test_moment_reads_dates_and_times():
    assert moment("2026-11-28", end=True) - moment("2026-11-28") == timedelta(days=1)
    assert moment("2026-11-28T09:30+00:00").utcoffset() == timedelta(0)
    with pytest.raises(ValueError, match="should be a date"):
        moment("last week")


def test_cli_warns_and_fails_when_the_ledger_was_edited(cfg, capsys):
    write(cfg, read(scope={"account_id": ["42"]}), read(scope={"account_id": ["42"]}))
    conf = str(cfg.path)
    assert main(["--config", conf, "exposure"]) == 0
    assert "Ledger: verified, 2 entries" in capsys.readouterr().out
    lines = cfg.ledger_path.read_text().splitlines()
    entry = json.loads(lines[0])
    entry["rows"] = 0
    cfg.ledger_path.write_text(json.dumps(entry) + "\n" + lines[1] + "\n")
    assert main(["--config", conf, "exposure", "--json"]) == 1
    assert json.loads(capsys.readouterr().out)["ledger"]["verified"] is False


def test_cli_filters_by_a_whole_token(cfg, capsys):
    token = tokens.mint(cfg.signing_key(), "bot", "ann", 60)
    jti = tokens.verify(cfg.signing_key(), token)["jti"]
    write(cfg, read(scope={}, token=jti), read(scope={}, token="other"))
    assert main(["--config", str(cfg.path), "exposure", "--token", token, "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["scopes"][0]["reads"] == 1


def _db_up() -> bool:
    try:
        psycopg.connect(LAB_ADMIN_DSN, connect_timeout=2).close()
        return True
    except psycopg.Error:
        return False


LAB_POLICY = """
database: {host: 127.0.0.1, port: 55432, dbname: clinic}
agents:
  test-exposure:
    rows: {column: clinic_id, per_request: true}
    read:
      patients: [id, clinic_id, full_name, medicare_number]
      appointments: "*"
    write:
      appointments: [update]
  test-exposure-fixed:
    rows: {column: clinic_id, values: [3]}
    read:
      patients: [id, clinic_id]
masking:
  columns: {medicare_number: last4}
"""


@pytest.mark.skipif(not _db_up(), reason="lab database not running (docker compose up -d)")
def test_the_gateway_records_whose_rows_and_which_records(tmp_path):
    (tmp_path / "policies.yaml").write_text(LAB_POLICY)
    cfg = load_config(tmp_path / "policies.yaml")
    provision(cfg, LAB_ADMIN_DSN)

    def gw(agent="test-exposure", rows=None):
        return Gateway(cfg, tokens.mint(cfg.signing_key(), agent, "pytest", 60, rows=rows))

    def last():
        return json.loads(cfg.ledger_path.read_text().splitlines()[-1])

    try:
        gw(rows=[2]).query("SELECT id, full_name FROM patients ORDER BY id LIMIT 3")
        entry = last()
        assert entry["row_scope"] == {"clinic_id": ["2"]} and entry["rows"] == 3
        assert entry["keys"]["table"] == "patients" and len(entry["keys"]["values"]) == 3
        gw(rows=[2]).query("SELECT p.id, a.id FROM patients p JOIN appointments a ON a.patient_id = p.id LIMIT 2")
        assert "keys" not in last()
        gw(rows=[2]).query("SELECT full_name FROM patients LIMIT 2")
        assert "keys" not in last() and last()["row_scope"] == {"clinic_id": ["2"]}
        gw("test-exposure-fixed").query("SELECT id FROM patients LIMIT 2")
        assert last()["row_scope"] == {"clinic_id": ["3"]}
        with psycopg.connect(LAB_ADMIN_DSN) as admin:
            target, status = admin.execute(
                "SELECT id, status FROM appointments WHERE clinic_id = 2 ORDER BY id LIMIT 1").fetchone()
        desk = gw(rows=[2])
        write_id = desk.propose_write(f"UPDATE appointments SET status = 'seen' WHERE id = {target}", "seen")["write_id"]
        assert last()["preview_rows"] == 1 and last()["row_scope"] == {"clinic_id": ["2"]}
        decide(cfg, write_id, True, "pytest")
        desk.execute_write(write_id)
        assert last()["changed"] == {"table": "appointments", "key": ["id"], "values": [[str(target)]]}
        undo_write(cfg, write_id, LAB_ADMIN_DSN, "pytest")
        assert last()["event"] == "write_undone" and last()["changed"]["values"] == [[str(target)]]
        report = build(cfg, rows="2")
        clinic2 = report["scopes"][0]
        assert clinic2["scope"] == {"column": "clinic_id", "values": ["2"]}
        assert [str(target)] in clinic2["records"]["appointments"]["values"]
        assert report["writes"][0]["undone_by"] == "pytest"
        with psycopg.connect(LAB_ADMIN_DSN) as admin:
            assert admin.execute("SELECT status FROM appointments WHERE id = %s", (target,)).fetchone()[0] == status
    finally:
        with psycopg.connect(LAB_ADMIN_DSN, autocommit=True) as admin:
            for role in ("lokra_test_exposure", "lokra_test_exposure_fixed"):
                admin.execute(f"DROP OWNED BY {role}")
                admin.execute(f"DROP ROLE {role}")


def test_record_keys_are_masked_like_any_other_value():
    from lokra.changes import record_keys
    from lokra.masking import Masker

    keys = record_keys("members", ["email"], [("ann@example.com",), ("ann@example.com",), ("bo@example.com",)],
                       Masker({"email": "hash"}, []))
    assert keys["key"] == ["email"] and len(keys["values"]) == 2
    assert all(v[0].startswith("h:") and "@" not in v[0] for v in keys["values"])


def test_dashboard_serves_the_same_report(cfg):
    import http.server
    import threading
    import urllib.error
    import urllib.request

    from lokra.dashboard import make_handler

    write(cfg, read(scope={"account_id": ["42"]}, keys=["1"]), read(scope={"account_id": ["57"]}, token="t2"))
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), make_handler(cfg, None))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_address[1]}/api/exposure"
    try:
        with urllib.request.urlopen(base + "?rows=42") as r:
            report = json.loads(r.read())
        assert report == build(cfg, rows="42")
        assert [s["scope"]["values"] for s in report["scopes"]] == [["42"]]
        with pytest.raises(urllib.error.HTTPError) as bad:
            urllib.request.urlopen(base + "?since=yesterday")
        assert bad.value.code == 400 and "should be a date" in json.loads(bad.value.read())["error"]
    finally:
        server.shutdown()
