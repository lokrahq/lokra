"""What a write changes: the rows before and after, shown masked to the people who approve it, and kept for a
while after it runs so it can be undone."""
from __future__ import annotations

import json
import time
from dataclasses import dataclass, field

import psycopg
import sqlglot
from psycopg import pq, sql
from sqlglot import exp

from .config import Config
from .masking import Masker

PREVIEW_ROWS = 5
MAX_CAPTURE_ROWS = 1000
UNDO_SECONDS = 7 * 24 * 3600
FORMAT_SETTINGS = ("TimeZone", "DateStyle", "IntervalStyle", "extra_float_digits", "bytea_output")

_COLUMNS = """
SELECT a.attname, format_type(a.atttypid, a.atttypmod), has_column_privilege(c.oid, a.attnum, 'SELECT'),
       a.attgenerated <> '', a.attidentity = 'a',
       a.attnum = ANY (coalesce((SELECT i.indkey::int2[] FROM pg_index i
                                 WHERE i.indrelid = c.oid AND i.indisprimary), '{}'))
FROM pg_attribute a JOIN pg_class c ON c.oid = a.attrelid JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE n.nspname = %s AND c.relname = %s AND a.attnum > 0 AND NOT a.attisdropped
ORDER BY a.attnum
"""


class UndoError(Exception):
    pass


_PRIMARY_KEY = """
SELECT a.attname FROM pg_index i JOIN pg_attribute a ON a.attrelid = i.indrelid AND a.attnum = ANY (i.indkey)
JOIN pg_class c ON c.oid = i.indrelid JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE n.nspname = %s AND c.relname = %s AND i.indisprimary
ORDER BY array_position(i.indkey::int2[], a.attnum)
"""


def primary_key(conn: psycopg.Connection, table: str) -> list[str]:
    """The table's primary key columns, or none if Lokra cannot read them."""
    schema, _, name = table.rpartition(".")
    try:
        with _open(conn):
            return [r[0] for r in conn.execute(_PRIMARY_KEY, (schema or "public", name)).fetchall()]
    except psycopg.Error:
        return []


def record_keys(table: str, key: list[str], values: list[tuple], masker: Masker) -> dict:
    """Which records were touched, by primary key, masked like any other value, for the ledger."""
    masked, _ = masker.mask_rows(key, values)
    seen, unique = set(), []
    for row in masked:
        row = [None if v is None else str(v) for v in row]
        if tuple(row) not in seen:
            seen.add(tuple(row))
            unique.append(row)
    return {"table": table, "key": key, "values": unique}


@dataclass
class Plan:
    statement: str
    schema: str = ""
    table: str = ""
    ref: str = ""
    types: dict[str, str] = field(default_factory=dict)
    key: list[str] = field(default_factory=list)
    writable: list[str] = field(default_factory=list)
    identity_always: bool = False
    pre_select: str | None = None
    reason: str | None = None


@dataclass
class Capture:
    plan: Plan
    before: list[dict]
    after: list[dict]
    settings: dict[str, str] = field(default_factory=dict)


def _open(conn: psycopg.Connection):
    """A savepoint inside the write's transaction, so a failed capture never takes the write down with it."""
    if conn.info.transaction_status == pq.TransactionStatus.IDLE:
        conn.execute("SELECT 1")
    return conn.transaction()


def _text_columns(conn: psycopg.Connection, p: Plan) -> str:
    return sql.SQL(", ").join(
        sql.SQL("{}.{}::text AS {}").format(sql.Identifier(p.ref), sql.Identifier(c), sql.Identifier(c))
        for c in p.types).as_string(conn)


def _masked_value(tree: exp.Expression, masked: set[str]) -> str | None:
    """A masked column the write copies or computes from, which a preview of the new values would show. Using it
    to choose rows, or writing to it, is not."""
    for column in tree.find_all(exp.Column):
        if column.name.lower() not in masked:
            continue
        if isinstance(column.parent, exp.EQ) and column.arg_key == "this" and column.parent.parent is tree:
            continue
        node = column
        while node.parent is not None and node.arg_key != "where":
            node = node.parent
        if node.parent is None:
            return column.name
    return None


def plan(conn: psycopg.Connection, sql_text: str, masked: set[str] = frozenset()) -> Plan:
    """Work out, as the agent, which table a write changes and whether Lokra can show and undo the change."""
    tree = sqlglot.parse_one(sql_text, read="postgres")
    target = tree.this.this if isinstance(tree.this, exp.Schema) else tree.this
    p = Plan(type(tree).__name__.lower())
    leak = _masked_value(tree, {m.lower() for m in masked})
    if not isinstance(target, exp.Table) or not target.name:
        p.reason = "Lokra could not tell which table it changes"
    elif leak:
        p.reason = f"it copies or computes from the masked column {leak}, so its rows are not shown"
    elif tree.args.get("returning"):
        p.reason = "it has its own RETURNING clause"
    elif "--" in sql_text or "/*" in sql_text:
        p.reason = "it contains SQL comments"
    elif isinstance(tree, exp.Update) and tree.args.get("from_"):
        p.reason = "it updates from other tables"
    elif isinstance(tree, exp.Insert) and tree.args.get("conflict"):
        p.reason = "it has ON CONFLICT, so it may change rows that already exist"
    if p.reason:
        return p
    p.schema, p.table, p.ref = target.db or "public", target.name, target.alias or target.name
    try:
        with _open(conn):
            columns = conn.execute(_COLUMNS, (p.schema, p.table)).fetchall()
    except psycopg.Error:
        columns = []
    if not columns:
        p.reason = "Lokra could not read the table's columns"
        return p
    p.types = {name: kind for name, kind, readable, *_ in columns if readable}
    p.key = [name for name, *_, is_key in columns if is_key]
    p.writable = [name for name, _, _, generated, *_ in columns if not generated]
    p.identity_always = any(always for *_, always, _ in columns)
    if not p.key:
        p.reason = "the table has no primary key"
    elif not set(p.key) <= set(p.types):
        p.reason = "this agent cannot read the table's primary key"
    elif isinstance(tree, exp.Update):
        changed = {e.this.name for e in tree.expressions if isinstance(e, exp.EQ) and isinstance(e.this, exp.Column)}
        unreadable = sorted(changed - set(p.types))
        if unreadable:
            p.reason = f"this agent cannot read {', '.join(unreadable)}, which it changes"
        else:
            where = tree.args.get("where")
            p.pre_select = (f"SELECT {_text_columns(conn, p)} FROM {target.sql(dialect='postgres')}"
                            f"{' ' + where.sql(dialect='postgres') if where else ''} FOR UPDATE")
    elif isinstance(tree, exp.Delete) and not set(p.writable) <= set(p.types):
        p.reason = "this agent cannot read every column, so a deleted row could not be put back"
    return p


def dry_run(conn: psycopg.Connection, p: Plan, sql_text: str) -> tuple[int, Capture | None]:
    """Count the rows a write would change, then capture them when there are few enough to show and keep. The
    caller rolls the whole transaction back."""
    with _open(conn):
        count = conn.execute(sql_text, prepare=True).rowcount
        raise psycopg.Rollback()
    if p.reason is None and count > MAX_CAPTURE_ROWS:
        p.reason = f"it changes more than {MAX_CAPTURE_ROWS} rows"
    if p.reason:
        return count, None
    return run(conn, p, sql_text, capture=True)


def run(conn: psycopg.Connection, p: Plan, sql_text: str, capture: bool) -> tuple[int, Capture | None]:
    """Run the write as approved. When `capture` is set, also record the rows it changes; if that fails, the write
    runs exactly as written."""
    if capture and p.reason is None:
        try:
            with _open(conn):
                settings = dict(zip(FORMAT_SETTINGS, conn.execute(
                    "SELECT " + ", ".join(f"current_setting('{name}')" for name in FORMAT_SETTINGS)).fetchone()))
                before = []
                if p.pre_select:
                    cur = conn.execute(p.pre_select, prepare=True)
                    before = [dict(zip([d.name for d in cur.description], row)) for row in cur.fetchall()]
                statement = sql_text.rstrip().rstrip(";").rstrip() + "\nRETURNING " + _text_columns(conn, p)
                cur = conn.execute(statement, prepare=True)
                returned = [dict(zip([d.name for d in cur.description], row)) for row in cur.fetchall()]
                count = cur.rowcount
            if p.statement == "delete":
                before, returned = returned, []
            if p.statement == "update" and not _same_keys(p, before, returned):
                p.reason = "Lokra could not match the rows before and after"
                return count, None
            return count, Capture(p, before, returned, settings)
        except psycopg.Error:
            p.reason = "Lokra could not record the rows it changes"
    return conn.execute(sql_text, prepare=True).rowcount, None


def _key(p: Plan, row: dict) -> tuple:
    return tuple(row[k] for k in p.key)


def _same_keys(p: Plan, before: list[dict], after: list[dict]) -> bool:
    keys = [_key(p, r) for r in before]
    return len(keys) == len(after) == len(set(keys)) and set(keys) == {_key(p, r) for r in after}


def _order(values: tuple) -> tuple:
    return tuple((0, int(v), "") if v is not None and v.lstrip("-").isdigit() else (1, 0, v or "") for v in values)


def _pairs(c: Capture) -> list[tuple[dict | None, dict | None]]:
    """Rows before and after, in key order, so the preview reads the same however Postgres returned them."""
    if c.plan.statement == "update":
        after = {_key(c.plan, r): r for r in c.after}
        pairs = [(row, after[_key(c.plan, row)]) for row in c.before]
    elif c.plan.statement == "insert":
        pairs = [(None, row) for row in c.after]
    else:
        pairs = [(row, None) for row in c.before]
    return sorted(pairs, key=lambda pair: _order(_key(c.plan, pair[1] or pair[0])))


def changed_keys(c: Capture, masker: Masker) -> dict:
    p = c.plan
    table = p.table if p.schema == "public" else f"{p.schema}.{p.table}"
    return record_keys(table, p.key, [_key(p, after or before) for before, after in _pairs(c)], masker)


def preview(c: Capture, masker: Masker) -> dict:
    """The first rows a write changes, masked, for the people who approve it."""
    pairs = _pairs(c)
    p = c.plan
    if p.statement == "update":
        changed = [col for col in p.types if col not in p.key and any(b[col] != a[col] for b, a in pairs)]
        columns = p.key + changed
    else:
        columns = list(p.types)
    shown = pairs[:PREVIEW_ROWS]
    rows = []
    for before, after in shown:
        row = {}
        for side, values in (("before", before), ("after", after)):
            if values is not None:
                masked, _ = masker.mask_rows(columns, [tuple(values[col] for col in columns)])
                row[side] = masked[0]
        rows.append(row)
    return {"statement": p.statement, "table": p.table if p.schema == "public" else f"{p.schema}.{p.table}",
            "key": p.key, "columns": columns, "rows": rows, "total": len(pairs)}


def _short(value) -> str:
    text = "NULL" if value is None else str(value)
    return text if len(text) <= 40 else text[:39] + "…"


def preview_lines(view: dict | None) -> list[str]:
    """The preview as plain lines, for the terminal and Slack."""
    if not view:
        return []
    columns, nkey = view["columns"], len(view["key"])
    lines = []
    for row in view["rows"]:
        before, after = row.get("before"), row.get("after")
        if before is not None and after is not None:
            key = ", ".join(f"{c} {_short(v)}" for c, v in zip(columns[:nkey], after[:nkey]))
            changes = ", ".join(f"{c} {_short(b)} → {_short(a)}"
                                for c, b, a in zip(columns[nkey:], before[nkey:], after[nkey:]))
            lines.append(f"{key}: {changes or 'no visible change'}")
        else:
            values = after if after is not None else before
            word = "new" if after is not None else "remove"
            lines.append(f"{word}: " + ", ".join(f"{c} {_short(v)}" for c, v in zip(columns, values)))
    more = view["total"] - len(view["rows"])
    if more > 0:
        lines.append(f"… and {more} more row{'s' if more != 1 else ''}")
    return lines


def _undo_path(cfg: Config, write_id: str):
    return cfg.home / "undo" / f"{write_id}.json"


def save_undo(cfg: Config, write_id: str, c: Capture) -> float:
    """Keep the changed rows, unmasked and readable only by the gate's user, until they can no longer be undone."""
    purge(cfg)
    folder = cfg.home / "undo"
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    until = time.time() + UNDO_SECONDS
    p = c.plan
    data = {"id": write_id, "statement": p.statement, "schema": p.schema, "table": p.table, "key": p.key,
            "types": p.types, "writable": p.writable, "identity_always": p.identity_always, "until": until,
            "settings": c.settings,
            "rows": [{"before": before, "after": after} for before, after in _pairs(c)]}
    path = _undo_path(cfg, write_id)
    path.write_text(json.dumps(data), encoding="utf-8")
    path.chmod(0o600)
    return until


def purge(cfg: Config) -> None:
    folder = cfg.home / "undo"
    if not folder.exists():
        return
    for path in folder.glob("w_*.json"):
        try:
            if json.loads(path.read_text(encoding="utf-8")).get("until", 0) < time.time():
                path.unlink()
        except (OSError, ValueError):
            continue


def _match(columns, values: dict) -> tuple[sql.Composable, list]:
    """Compare as text, which every type has, under the formatting settings the values were captured with."""
    parts = [sql.SQL("{}::text IS NOT DISTINCT FROM %s").format(sql.Identifier(c)) for c in columns]
    return sql.SQL(" AND ").join(parts), [values[c] for c in columns]


def undo(conn: psycopg.Connection, cfg: Config, write_id: str) -> tuple[str, list[str], list[tuple]]:
    """Put back the rows an executed write changed, in one transaction. Nothing changes if any of them has been
    changed again since, or a deleted row's key is taken."""
    path = _undo_path(cfg, write_id)
    if not path.exists():
        raise UndoError(f"{write_id} cannot be undone: Lokra keeps what it needs for "
                        f"{UNDO_SECONDS // 86400} days after a write runs")
    data = json.loads(path.read_text(encoding="utf-8"))
    if data["until"] < time.time():
        path.unlink()
        raise UndoError(f"{write_id} can no longer be undone; it ran more than {UNDO_SECONDS // 86400} days ago")
    table, types, key = sql.Identifier(data["schema"], data["table"]), data["types"], data["key"]
    conflicts = []
    try:
        with conn.transaction():
            for name, value in data.get("settings", {}).items():
                conn.execute("SELECT set_config(%s, %s, true)", (name, value))
            for row in data["rows"]:
                before, after = row["before"], row["after"]
                if data["statement"] == "update":
                    changed = [c for c in types if before[c] != after[c]]
                    if not changed:
                        continue
                    sets = sql.SQL(", ").join(sql.SQL("{} = %s::" + types[c]).format(sql.Identifier(c)) for c in changed)
                    where, params = _match(key + changed, after)
                    cur = conn.execute(sql.SQL("UPDATE {} SET {} WHERE {}").format(table, sets, where),
                                       [before[c] for c in changed] + params)
                elif data["statement"] == "insert":
                    where, params = _match(list(types), after)
                    cur = conn.execute(sql.SQL("DELETE FROM {} WHERE {}").format(table, where), params)
                else:
                    columns = data["writable"]
                    cur = conn.execute(
                        sql.SQL("INSERT INTO {} ({}) " + ("OVERRIDING SYSTEM VALUE " if data["identity_always"] else "")
                                + "VALUES ({})").format(
                            table, sql.SQL(", ").join(map(sql.Identifier, columns)),
                            sql.SQL(", ").join(sql.SQL("%s::" + types[c]) for c in columns)),
                        [before[c] for c in columns])
                if cur.rowcount != 1:
                    conflicts.append(", ".join(f"{k} {(after or before)[k]}" for k in key))
            if conflicts:
                raise UndoError(f"{write_id} was not undone, because {len(conflicts)} of its rows changed again "
                                f"since it ran ({'; '.join(conflicts[:5])}); nothing was changed")
    except psycopg.errors.UniqueViolation:
        raise UndoError(f"{write_id} was not undone, because a deleted row's key is in use again; "
                        f"nothing was changed") from None
    path.unlink()
    table = data["table"] if data["schema"] == "public" else f"{data['schema']}.{data['table']}"
    return table, key, [tuple((row["after"] or row["before"])[k] for k in key) for row in data["rows"]]
