"""Whose data agents touched: the customers and records behind their reads and writes, from the signed ledger."""
from __future__ import annotations

from datetime import datetime, timedelta

from .config import Config
from .ledger import Ledger

BLOCKED = {"rejected": "refused by the SQL check", "db_refused": "refused by the database",
           "denied": "denied at the door", "stopped": "stopped by a pause, revoked token or rate limit",
           "write_refused": "writes run without approval"}
SHOWN_RECORDS = 10


def moment(text: str, end: bool = False) -> datetime:
    """A date or time from the command line, in local time when it names no zone. A date alone as the end of a
    window means the end of that day."""
    try:
        value = datetime.fromisoformat(text)
    except ValueError:
        raise ValueError(f"{text!r} should be a date like 2026-11-28 or a time like 2026-11-28T09:30") from None
    if end and len(text) == 10:
        value += timedelta(days=1)
    return value if value.tzinfo else value.astimezone()


def _group(entry: dict) -> tuple:
    scope = entry.get("row_scope")
    if scope is None:
        return ("unrecorded",)
    if not scope:
        return ("all",)
    column, values = next(iter(scope.items()))
    return ("scope", column, tuple(sorted(values, key=lambda v: (len(v), v))))


def _selected(entry: dict, agent, since, until, token, user, rows) -> bool:
    if agent and entry.get("agent") != agent:
        return False
    if token and entry.get("token_id") != token:
        return False
    if user and entry.get("on_behalf_of") != user:
        return False
    ts = datetime.fromisoformat(entry["ts"])
    if (since and ts < since) or (until and ts >= until):
        return False
    if rows:
        group = _group(entry)
        return group[0] != "scope" or rows in group[2]
    return True


def build(cfg: Config, agent: str | None = None, since: datetime | None = None, until: datetime | None = None,
          token: str | None = None, user: str | None = None, rows: str | None = None) -> dict:
    ledger = Ledger(cfg.ledger_path, cfg.signing_key())
    verified, count, message = ledger.verify()
    entries = [e for e in ledger.entries() if _selected(e, agent, since, until, token, user, rows)]
    groups: dict[tuple, dict] = {}
    writes: dict[str, dict] = {}
    blocked: dict[str, int] = {}
    for e in entries:
        event = e.get("event")
        if event in BLOCKED and e.get("agent"):
            blocked[event] = blocked.get(event, 0) + 1
            continue
        if event not in ("read", "write_proposed", "write_executed", "write_undone"):
            continue
        g = groups.setdefault(_group(e), {"reads": 0, "rows_read": 0, "unkeyed_reads": 0, "proposals": 0,
                                          "rows_shown": 0, "writes": 0, "rows_changed": 0, "masked": 0,
                                          "tables": set(), "records": {}, "agents": set(), "people": set(),
                                          "first": e["ts"], "last": e["ts"]})
        g["last"] = e["ts"]
        g["agents"].add(e.get("agent"))
        if e.get("on_behalf_of"):
            g["people"].add(e["on_behalf_of"])
        touched = e.get("keys") if event == "read" else e.get("changed")
        if event == "read":
            g["reads"] += 1
            g["rows_read"] += e.get("rows", 0)
            g["masked"] += sum((e.get("masked") or {}).values())
            g["tables"].update(e.get("tables") or [])
            if not touched and e.get("rows"):
                g["unkeyed_reads"] += 1
        elif event == "write_proposed":
            g["proposals"] += 1
            g["rows_shown"] += e.get("preview_rows", 0)
        elif event == "write_executed":
            g["writes"] += 1
            g["rows_changed"] += e.get("affected_rows", 0)
            writes[e["write_id"]] = {"write_id": e["write_id"], "ts": e["ts"], "agent": e.get("agent"),
                                     "on_behalf_of": e.get("on_behalf_of"), "approved_by": e.get("approved_by"),
                                     "rows": e.get("affected_rows", 0), "changed": touched, "undone_by": None}
        elif event == "write_undone" and e.get("write_id") in writes:
            writes[e["write_id"]]["undone_by"] = e.get("decided_by")
        if touched:
            g["tables"].add(touched["table"])
            record = g["records"].setdefault(touched["table"], {"key": touched["key"], "values": []})
            for value in touched["values"]:
                if value not in record["values"]:
                    record["values"].append(value)
    order = {"scope": 0, "all": 1, "unrecorded": 2}
    scopes = []
    for key in sorted(groups, key=lambda k: (order[k[0]], k[1:])):
        g = groups[key]
        scope = ({"column": key[1], "values": list(key[2])} if key[0] == "scope"
                 else "all rows" if key[0] == "all" else "not recorded")
        scopes.append({"scope": scope, **{k: sorted(v) if isinstance(v, set) else v for k, v in g.items()}})
    return {"filters": {"agent": agent, "since": since.isoformat() if since else None,
                        "until": until.isoformat() if until else None, "token": token, "user": user,
                        "rows": rows},
            "ledger": {"verified": verified, "entries": count, "message": message},
            "scopes": scopes, "writes": list(writes.values()), "blocked": blocked}


def _when(ts: str) -> str:
    local = datetime.fromisoformat(ts).astimezone()
    return f"{local.day} {local:%b %Y %H:%M}"


def _plural(n: int, word: str) -> str:
    return f"{n} {word}{'' if n == 1 else 's'}"


def _records(table: str, record: dict) -> str:
    keys = [", ".join(v or "NULL" for v in value) for value in record["values"]]
    shown = "; ".join(keys[:SHOWN_RECORDS]) if len(record["key"]) > 1 else ", ".join(keys[:SHOWN_RECORDS])
    more = f" and {len(keys) - SHOWN_RECORDS} more" if len(keys) > SHOWN_RECORDS else ""
    return f"{table} {', '.join(record['key'])} {shown}{more}"


def render(report: dict) -> list[str]:
    f = report["filters"]
    window = [part for part in (
        f"agent {f['agent']}" if f["agent"] else "every agent",
        f"from {_when(f['since'])}" if f["since"] else None,
        f"until {_when(f['until'])}" if f["until"] else None,
        f"token {f['token']}" if f["token"] else None,
        f"on behalf of {f['user']}" if f["user"] else None,
        f"rows that could include {f['rows']}" if f["rows"] else None) if part]
    led = report["ledger"]
    lines = ["Whose data was touched", "  " + " · ".join(window),
             f"  Ledger: verified, {led['entries']} entr{'y' if led['entries'] == 1 else 'ies'}"
             if led["verified"] else f"  WARNING: the ledger does not verify ({led['message']}); "
                                     f"entries from that point on cannot be trusted", ""]
    if not report["scopes"] and not report["writes"]:
        lines.append("  No reads or writes match.")
    for s in report["scopes"]:
        scope = s["scope"]
        if isinstance(scope, dict):
            lines.append(f"  {scope['column']} {', '.join(scope['values']) or '(none named)'}")
        elif scope == "all rows":
            lines.append("  All rows: agents without a row lock, which could see every customer")
        else:
            lines.append("  Not recorded: entries written before Lokra 0.8.5, which did not record whose rows")
        if s["reads"]:
            masked = f" · {_plural(s['masked'], 'value')} masked" if s["masked"] else ""
            lines.append(f"    {_plural(s['reads'], 'read')} returned {_plural(s['rows_read'], 'row')} "
                         f"from {', '.join(s['tables'])}{masked}")
        if s["proposals"]:
            lines.append(f"    {_plural(s['proposals'], 'proposed write')} showed it "
                         f"{_plural(s['rows_shown'], 'row')}")
        if s["writes"]:
            lines.append(f"    {_plural(s['writes'], 'write')} changed {_plural(s['rows_changed'], 'row')}")
        for table, record in s["records"].items():
            lines.append(f"    Records: {_records(table, record)}")
        if s["unkeyed_reads"]:
            lines.append(f"    {_plural(s['unkeyed_reads'], 'read')} did not return the table's primary key, "
                         f"so which records it saw is not known")
        people = f"for {', '.join(s['people'])} · " if s["people"] else ""
        lines.append(f"    {people}by {', '.join(a for a in s['agents'] if a)} · "
                     f"{_when(s['first'])} to {_when(s['last'])}")
        lines.append("")
    if report["writes"]:
        lines.append("  Writes that changed rows")
        for w in report["writes"]:
            changed = _records(w["changed"]["table"], w["changed"]) if w["changed"] else _plural(w["rows"], "row")
            after = f" · undone by {w['undone_by']}" if w["undone_by"] else ""
            lines.append(f"    {w['write_id']}  {_when(w['ts'])}  {w['agent']}  {changed}  "
                         f"approved by {w['approved_by']}{after}")
        lines.append("")
    if report["blocked"]:
        total = sum(report["blocked"].values())
        detail = ", ".join(f"{n} {BLOCKED[event]}" for event, n in sorted(report["blocked"].items()))
        lines.append(f"  Blocked: {total} ({detail})")
    return lines
