import json

import psycopg
import pytest

from lokra import tokens
from lokra.changes import preview_lines
from lokra.cli import main
from lokra.config import LAB_ADMIN_DSN, load_config
from lokra.gateway import Gateway, GatewayError, decide, undo_write
from lokra.provision import provision

POLICY = """
database: {host: 127.0.0.1, port: 55432, dbname: clinic}
agents:
  test-changer:
    rows: {column: clinic_id, values: [2]}
    read:
      appointments: "*"
      patients: [id, clinic_id, full_name]
    write:
      appointments: [insert, update, delete]
      patients: [update]
  test-desk:
    rows: {column: clinic_id, per_request: true}
    read:
      appointments: "*"
    write:
      appointments: [update]
masking:
  columns: {reason: redact}
"""

ROLES = ("lokra_test_changer", "lokra_test_desk")
COLUMNS = "id, clinic_id, patient_id, starts_at, reason, status"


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


def agent(cfg, name="test-changer", rows=None):
    return Gateway(cfg, tokens.mint(cfg.signing_key(), name, "pytest", 300, rows=rows))


def clinic2(admin, n=2):
    return [r[0] for r in admin.execute("SELECT id FROM appointments WHERE clinic_id = 2 ORDER BY id LIMIT %s", (n,))]


def snapshot(admin, ids):
    return admin.execute(f"SELECT {COLUMNS} FROM appointments WHERE id = ANY(%s) ORDER BY id", (ids,)).fetchall()


def approve_and_run(cfg, gw, sql, reason="pytest"):
    write_id = gw.propose_write(sql, reason)["write_id"]
    decide(cfg, write_id, True, "pytest")
    return write_id, gw.execute_write(write_id)


def test_update_preview_shows_each_row_before_and_after_with_masking(cfg, admin):
    ids = clinic2(admin)
    before = snapshot(admin, ids)
    out = agent(cfg).propose_write(
        f"UPDATE appointments SET status = 'cancelled', reason = 'moved online' WHERE id IN ({ids[0]}, {ids[1]})",
        "clinic closed")
    p = out["preview"]
    assert p["statement"] == "update" and p["table"] == "appointments" and p["key"] == ["id"]
    assert p["columns"] == ["id", "reason", "status"] and p["total"] == 2
    for row, original in zip(p["rows"], before):
        assert row["before"] == [str(original[0]), "[REDACTED]", original[5]]
        assert row["after"] == [str(original[0]), "[REDACTED]", "cancelled"]
    assert snapshot(admin, ids) == before
    lines = preview_lines(p)
    assert lines[0] == f"id {ids[0]}: reason [REDACTED] → [REDACTED], status {before[0][5]} → cancelled"
    status = agent(cfg).write_status(out["write_id"])
    assert status["preview"] == p


def test_an_executed_update_can_be_undone_once(cfg, admin):
    ids = clinic2(admin)
    before = snapshot(admin, ids)
    write_id, done = approve_and_run(cfg, agent(cfg),
                                     f"UPDATE appointments SET status = 'no_show' WHERE id IN ({ids[0]}, {ids[1]})")
    assert done["status"] == "executed"
    assert [r[5] for r in snapshot(admin, ids)] == ["no_show", "no_show"]
    record = json.loads((cfg.pending_dir / f"{write_id}.json").read_text())
    assert record["undo_until"] > record["executed_at"]
    assert oct((cfg.home / "undo" / f"{write_id}.json").stat().st_mode)[-3:] == "600"
    undone = undo_write(cfg, write_id, LAB_ADMIN_DSN, "pytest")
    assert undone["status"] == "undone" and undone["undone_by"] == "pytest"
    assert snapshot(admin, ids) == before
    assert not (cfg.home / "undo" / f"{write_id}.json").exists()
    with pytest.raises(GatewayError, match="is 'undone'"):
        undo_write(cfg, write_id, LAB_ADMIN_DSN, "pytest")
    entry = json.loads(cfg.ledger_path.read_text().splitlines()[-1])
    assert entry["event"] == "write_undone" and entry["restored_rows"] == 2


def test_undo_changes_nothing_when_a_row_changed_again(cfg, admin):
    ids = clinic2(admin)
    before = snapshot(admin, ids)
    write_id, _ = approve_and_run(cfg, agent(cfg),
                                  f"UPDATE appointments SET status = 'rescheduled' WHERE id IN ({ids[0]}, {ids[1]})")
    admin.execute("UPDATE appointments SET status = 'confirmed' WHERE id = %s", (ids[1],))
    try:
        with pytest.raises(GatewayError, match=f"changed again since it ran \\(id {ids[1]}\\); nothing was changed"):
            undo_write(cfg, write_id, LAB_ADMIN_DSN, "pytest")
        assert [r[5] for r in snapshot(admin, ids)] == ["rescheduled", "confirmed"]
        entry = json.loads(cfg.ledger_path.read_text().splitlines()[-1])
        assert entry["event"] == "undo_refused"
    finally:
        for original in before:
            admin.execute("UPDATE appointments SET status = %s WHERE id = %s", (original[5], original[0]))


def test_an_insert_is_previewed_and_undone_by_removing_the_row(cfg, admin, monkeypatch):
    patient = admin.execute("SELECT id FROM patients WHERE clinic_id = 2 ORDER BY id LIMIT 1").fetchone()[0]
    sql = (f"INSERT INTO appointments (clinic_id, patient_id, starts_at, reason) "
           f"VALUES (2, {patient}, '2027-01-04 09:00+00', 'pytest visit')")
    gw = agent(cfg)
    p = gw.propose_write(sql, "book")["preview"]
    assert p["statement"] == "insert" and p["rows"][0].get("before") is None
    assert preview_lines(p)[0].startswith("new: id ")
    write_id, done = approve_and_run(cfg, gw, sql)
    count = "SELECT count(*) FROM appointments WHERE reason = 'pytest visit'"
    assert admin.execute(count).fetchone()[0] == 1
    monkeypatch.setenv("PGTZ", "Australia/Sydney")
    monkeypatch.setenv("PGDATESTYLE", "SQL, DMY")
    undo_write(cfg, write_id, LAB_ADMIN_DSN, "pytest")
    assert admin.execute(count).fetchone()[0] == 0


def test_a_delete_is_undone_by_putting_the_row_back_with_its_own_id(cfg, admin):
    target = clinic2(admin, 3)[2]
    before = snapshot(admin, [target])
    gw = agent(cfg)
    p = gw.propose_write(f"DELETE FROM appointments WHERE id = {target}", "duplicate")["preview"]
    assert p["statement"] == "delete" and p["rows"][0].get("after") is None
    assert preview_lines(p)[0].startswith(f"remove: id {target}, clinic_id 2")
    write_id, _ = approve_and_run(cfg, gw, f"DELETE FROM appointments WHERE id = {target}")
    assert snapshot(admin, [target]) == []
    undo_write(cfg, write_id, LAB_ADMIN_DSN, "pytest")
    assert snapshot(admin, [target]) == before


def test_approvers_are_told_why_a_write_has_no_preview(cfg, admin):
    gw = agent(cfg)
    phone = gw.propose_write("UPDATE patients SET phone = '0400000000' WHERE id = 1", "fix phone")
    assert "preview" not in phone
    note = json.loads((cfg.pending_dir / f"{phone['write_id']}.json").read_text())["preview_note"]
    assert note == "no row preview: this agent cannot read phone, which it changes"
    copied = gw.propose_write(f"UPDATE appointments SET status = reason WHERE id = {clinic2(admin, 1)[0]}", "copy")
    assert "preview" not in copied
    note = json.loads((cfg.pending_dir / f"{copied['write_id']}.json").read_text())["preview_note"]
    assert note.endswith("it copies or computes from the masked column reason, so its rows are not shown")
    for sql in ("UPDATE appointments SET status = 'x' WHERE reason LIKE 'Check%'",
                "UPDATE appointments SET reason = 'moved' WHERE id = 1"):
        assert "preview" in gw.propose_write(sql, "fine")
    commented = gw.propose_write("UPDATE appointments SET status = status -- no-op\nWHERE id = 1", "check")
    note = json.loads((cfg.pending_dir / f"{commented['write_id']}.json").read_text())["preview_note"]
    assert note.endswith("it contains SQL comments")


def test_a_per_request_preview_stays_inside_that_customer(cfg, admin):
    out = agent(cfg, "test-desk", rows=[3]).propose_write(
        "UPDATE appointments SET status = 'confirmed' WHERE id IN (SELECT id FROM appointments ORDER BY id LIMIT 4)",
        "confirm")
    ids = [int(row["before"][0]) for row in out["preview"]["rows"]]
    clinics = {r[0] for r in admin.execute("SELECT clinic_id FROM appointments WHERE id = ANY(%s)", (ids,))}
    assert clinics == {3} and out["preview"]["total"] == 4


def test_cli_shows_the_preview_and_undoes(cfg, admin, capsys):
    ids = clinic2(admin, 1)
    before = snapshot(admin, ids)
    write_id, _ = approve_and_run(cfg, agent(cfg), f"UPDATE appointments SET status = 'arrived' WHERE id = {ids[0]}")
    conf = str(cfg.path)
    assert main(["--config", conf, "pending", "--all"]) == 0
    out = capsys.readouterr().out
    assert f"id {ids[0]}: status {before[0][5]} → arrived" in out and f"lokra undo {write_id}" in out
    assert main(["--config", conf, "undo", write_id, "--admin-dsn", LAB_ADMIN_DSN, "--yes"]) == 0
    assert "put back as they were" in capsys.readouterr().out
    assert snapshot(admin, ids) == before


def test_dashboard_undoes_a_write(cfg, admin):
    import http.server
    import threading
    import urllib.request

    from lokra.dashboard import make_handler, writes_payload

    ids = clinic2(admin, 1)
    before = snapshot(admin, ids)
    write_id, _ = approve_and_run(cfg, agent(cfg), f"UPDATE appointments SET status = 'late' WHERE id = {ids[0]}")
    recent = {w["id"]: w for w in writes_payload(cfg)["recent"]}
    assert recent[write_id]["undo_until"] and recent[write_id]["preview"]["rows"]
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), make_handler(cfg, LAB_ADMIN_DSN))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        req = urllib.request.Request(f"http://127.0.0.1:{server.server_address[1]}/api/writes/{write_id}/undo",
                                     data=b"", method="POST")
        with urllib.request.urlopen(req) as r:
            body = json.loads(r.read())
    finally:
        server.shutdown()
    assert body["ok"] and body["write"]["status"] == "undone" and body["write"]["undone_by"].endswith("(dashboard)")
    assert snapshot(admin, ids) == before


def test_slack_message_carries_the_preview():
    from lokra.slack import _detail_blocks

    preview = {"statement": "update", "table": "orders", "key": ["id"], "columns": ["id", "status"],
               "rows": [{"before": ["7", "active"], "after": ["7", "cancelled"]}], "total": 3}
    w = {"id": "w_1", "agent": "ops-bot", "statement": "update", "tables": ["orders"], "sql": "UPDATE orders …",
         "reason": "refund", "would_affect_rows": 3, "preview": preview, "status": "pending"}
    text = json.dumps(_detail_blocks(w), ensure_ascii=False)
    assert "id 7: status active → cancelled" in text and "and 2 more rows" in text
