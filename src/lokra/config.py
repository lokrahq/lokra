from __future__ import annotations

import json
import os
import re
import secrets
from dataclasses import dataclass, field
from pathlib import Path

import yaml

LAB_ADMIN_DSN = "postgresql://postgres:postgres@127.0.0.1:55432/shop"


class ConfigError(Exception):
    pass


def split_table(name: str) -> tuple[str, str]:
    """'billing.invoices' -> ('billing', 'invoices'); an unqualified name is in the public schema."""
    schema, dot, table = str(name).strip().partition(".")
    if not dot:
        return "public", schema
    if not schema or not table or "." in table:
        raise ConfigError(f"table name '{name}' should be 'table' or 'schema.table'")
    return schema, table


def table_key(schema: str, table: str) -> str:
    return table if schema == "public" else f"{schema}.{table}"


def normalize_table(name: str) -> str:
    return table_key(*split_table(name))


@dataclass
class RowLock:
    column: str
    values: list[int | str]
    tables: dict[str, str] = field(default_factory=dict)
    per_request: bool = False
    claim: str = "rows"

    def column_for(self, table: str) -> str:
        return self.tables.get(table, self.column)

    def describe(self, values: list | None = None) -> str:
        if self.per_request and values is None:
            text = f"rows where {self.column} is the one each request names"
        else:
            text = f"rows where {self.column} in {self.values if values is None else values}"
        for table, column in sorted(self.tables.items()):
            text += f" ({table}: {column})"
        return text


@dataclass
class Login:
    """An identity provider whose login tokens say which user, and so which rows, a request is for."""
    issuer: str
    audience: str | None = None
    jwks_url: str | None = None


STATEMENTS = ("insert", "update", "delete")
AGENT_KEYS = ("description", "rows", "read", "write", "max_rows", "purposes", "rate_limit", "approval")


def valid_strategy(strategy: str) -> bool:
    """redact, none, year_only, hash, or lastN for N of 1 or more; last0 would reveal the whole value."""
    s = str(strategy)
    return s in ("none", "redact", "year_only", "hash") or (s.startswith("last") and s[4:].isdigit() and int(s[4:]) > 0)


@dataclass
class Approval:
    """Which writes can run without a person, and which need two."""
    auto_max_rows: int | None = None
    auto_statements: tuple[str, ...] = ("insert", "update")
    two_people: tuple[str, ...] = ()
    run_when_approved: bool = False

    def automatic(self, statement: str, rows: int) -> bool:
        return (self.auto_max_rows is not None and statement in self.auto_statements
                and statement not in self.two_people and 0 <= rows <= self.auto_max_rows)

    def needed(self, statement: str) -> int:
        return 2 if statement in self.two_people else 1


@dataclass
class AgentPolicy:
    name: str
    description: str = ""
    rows: RowLock | None = None
    read: dict[str, list[str] | str] = field(default_factory=dict)
    write: dict[str, list[str]] = field(default_factory=dict)
    max_rows: int = 200
    purposes: list[str] = field(default_factory=list)
    rate_limit: int = 0
    approval: Approval = field(default_factory=Approval)

    @property
    def role(self) -> str:
        return "lokra_" + re.sub(r"[^a-z0-9]+", "_", self.name.lower()).strip("_")

    @property
    def tables(self) -> list[str]:
        return sorted(set(self.read) | set(self.write))

    @property
    def schemas(self) -> list[str]:
        return sorted({split_table(t)[0] for t in self.tables} | {"public"})


@dataclass
class Config:
    path: Path
    home: Path
    db_host: str
    db_port: int
    db_name: str
    agents: dict[str, AgentPolicy]
    masking_columns: dict[str, str]
    masking_detectors: list[str]
    approval_ttl_seconds: int = 3600
    pending_ttl_seconds: int = 86400
    require_purpose: bool = False
    slack_channel: str | None = None
    slack_approvers: list[str] = field(default_factory=list)
    issuers: dict[str, list[str]] = field(default_factory=dict)
    logins: list[Login] = field(default_factory=list)

    @property
    def ledger_path(self) -> Path:
        return self.home / "ledger.jsonl"

    @property
    def pending_dir(self) -> Path:
        return self.home / "pending"

    @property
    def secrets_path(self) -> Path:
        return self.home / "secrets.json"

    def ensure_home(self) -> None:
        self.home.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.pending_dir.mkdir(exist_ok=True, mode=0o700)

    def signing_key(self) -> bytes:
        self.ensure_home()
        p = self.home / "signing.key"
        if not p.exists():
            p.write_bytes(secrets.token_bytes(32))
            p.chmod(0o600)
        return p.read_bytes()

    def db_secrets(self) -> dict[str, str]:
        if not self.secrets_path.exists():
            return {}
        return json.loads(self.secrets_path.read_text(encoding="utf-8"))

    def save_db_secrets(self, data: dict[str, str]) -> None:
        self.ensure_home()
        self.secrets_path.write_text(json.dumps(data, indent=2), encoding="utf-8")
        self.secrets_path.chmod(0o600)

    def agent(self, name: str) -> AgentPolicy:
        try:
            return self.agents[name]
        except KeyError:
            raise ConfigError(f"unknown agent '{name}'") from None


def lab_admin_dsn(cfg: Config) -> str | None:
    """The lab's admin connection, offered as a default only when the policy points at the lab."""
    lab = cfg.db_host in ("127.0.0.1", "localhost") and cfg.db_port == 55432 and cfg.db_name == "shop"
    return LAB_ADMIN_DSN if lab else None


def dump_policy(doc: dict) -> str:
    class Dumper(yaml.SafeDumper):
        pass

    def seq(dumper, data):
        flow = all(isinstance(x, (str, int, float, bool)) for x in data)
        return dumper.represent_sequence("tag:yaml.org,2002:seq", data, flow_style=flow)

    Dumper.add_representer(list, seq)
    return yaml.dump(doc, Dumper=Dumper, sort_keys=False, default_flow_style=False, allow_unicode=True)


def _whole(agent: str, key: str, raw, default: int, least: int) -> int:
    value = default if raw is None else raw
    if isinstance(value, bool) or not isinstance(value, int) or value < least:
        raise ConfigError(f"{agent}: {key} should be a whole number, {least} or more")
    return value


def _grants(agent: str, read, write) -> tuple[dict, dict]:
    if not isinstance(read or {}, dict) or not isinstance(write or {}, dict):
        raise ConfigError(f"{agent}: read and write should map tables to columns or operations, e.g. read: {{orders: '*'}}")
    out_read = {}
    for table, cols in (read or {}).items():
        if not (cols == "*" or (isinstance(cols, list) and cols and all(isinstance(c, str) for c in cols))):
            raise ConfigError(f"{agent}: read {table} should be \"*\" or a list of columns, e.g. [id, name]")
        out_read[normalize_table(table)] = cols
    out_write = {}
    for table, ops in (write or {}).items():
        if not (isinstance(ops, list) and ops and set(ops) <= set(STATEMENTS)):
            raise ConfigError(f"{agent}: write {table} should list operations from insert, update and delete, e.g. [update]")
        out_write[normalize_table(table)] = ops
    return out_read, out_write


def _seconds(raw: dict, key: str, default: int) -> int:
    value = raw.get(key, default)
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ConfigError(f"{key} should be a whole number of seconds, more than 0")
    return value


def _approval(agent: str, raw) -> Approval:
    if raw is None:
        return Approval()
    shape = ("approval: {auto_max_rows: 5, auto_statements: [insert, update], two_people: [delete], "
             "run_when_approved: true}")
    if not isinstance(raw, dict):
        raise ConfigError(f"{agent}: approval should look like {shape}")
    unknown = sorted(set(raw) - {"auto_max_rows", "auto_statements", "two_people", "run_when_approved"})
    if unknown:
        raise ConfigError(f"{agent}: unknown approval setting {', '.join(unknown)}; it should look like {shape}")
    rows = raw.get("auto_max_rows")
    if rows is not None and (isinstance(rows, bool) or not isinstance(rows, int) or rows < 0):
        raise ConfigError(f"{agent}: approval auto_max_rows should be a whole number of rows, 0 or more")

    def statements(key: str, default: list[str]) -> tuple[str, ...]:
        value = raw.get(key, default)
        names = [str(s).lower() for s in (value if isinstance(value, list) else [value])]
        if set(names) - set(STATEMENTS):
            raise ConfigError(f"{agent}: approval {key} can only list insert, update and delete")
        return tuple(names)

    run = raw.get("run_when_approved", False)
    if not isinstance(run, bool):
        raise ConfigError(f"{agent}: approval run_when_approved should be true or false")
    return Approval(rows, statements("auto_statements", ["insert", "update"]), statements("two_people", []), run)


def _row_lock(agent: str, raw) -> RowLock | None:
    if not raw:
        return None
    if not isinstance(raw, dict) or not raw.get("column"):
        raise ConfigError(f"{agent}: rows needs a column, and either values or per_request: true, "
                          f"e.g. rows: {{column: org_id, values: [42]}}")
    unknown = sorted(set(raw) - {"column", "values", "tables", "per_request", "claim"})
    if unknown:
        raise ConfigError(f"{agent}: unknown rows setting {', '.join(unknown)}; rows can have column, values, "
                          f"per_request, claim and tables")
    per_request = raw.get("per_request", "claim" in raw)
    if not isinstance(per_request, bool):
        raise ConfigError(f"{agent}: rows.per_request should be true or false")
    claim = raw.get("claim", "rows")
    if not isinstance(claim, str) or not claim.strip():
        raise ConfigError(f"{agent}: rows.claim names the token claim that holds the {raw['column']} values, "
                          f"e.g. claim: org_id")
    has_values = raw.get("values") not in (None, [], "")
    if per_request and has_values:
        raise ConfigError(f"{agent}: rows has both values and per_request; use values for a fixed lock, "
                          f"or per_request: true to take the {raw['column']} from each request")
    if not per_request and not has_values:
        raise ConfigError(f"{agent}: rows needs at least one value, e.g. rows: {{column: {raw['column']}, "
                          f"values: [42]}}, or per_request: true to take it from each request")
    values = [] if per_request else (raw["values"] if isinstance(raw["values"], list) else [raw["values"]])
    if not all(isinstance(v, (int, str)) and not isinstance(v, bool) for v in values):
        raise ConfigError(f"{agent}: row values must be numbers or strings")
    tables = raw.get("tables") or {}
    if not isinstance(tables, dict):
        raise ConfigError(f"{agent}: rows.tables maps a table to the column that holds its scope")
    return RowLock(str(raw["column"]), values, {normalize_table(t): str(c) for t, c in tables.items()},
                   per_request, claim.strip())


def _issuers(raw, agents: dict[str, AgentPolicy]) -> dict[str, list[str]]:
    shape = "issuers: {webapp: {agents: [support-bot]}}"
    if not raw:
        return {}
    if not isinstance(raw, dict):
        raise ConfigError(f"issuers should look like {shape}")
    out = {}
    for name, spec in raw.items():
        name = str(name)
        if not re.fullmatch(r"[A-Za-z0-9_-]+", name):
            raise ConfigError(f"issuer name {name!r} may only use letters, numbers, - and _")
        listed = spec.get("agents") if isinstance(spec, dict) else None
        if not isinstance(listed, list) or not listed or set(spec) - {"agents"}:
            raise ConfigError(f"issuer {name} should list the agents it may mint tokens for, like {shape}")
        unknown = sorted(str(a) for a in listed if str(a) not in agents)
        if unknown:
            raise ConfigError(f"issuer {name} lists {', '.join(unknown)}, which the policy does not define")
        out[name] = [str(a) for a in listed]
    return out


def _logins(raw) -> list[Login]:
    shape = "identity: {issuer: https://example.auth0.com/, audience: https://api.example.com}"
    if not raw:
        return []
    out = []
    for spec in raw if isinstance(raw, list) else [raw]:
        if not isinstance(spec, dict) or set(spec) - {"issuer", "audience", "jwks_url"}:
            raise ConfigError(f"identity should look like {shape}, or a list of those")
        issuer = spec.get("issuer")
        if not isinstance(issuer, str) or not issuer.startswith("https://"):
            raise ConfigError(f"identity issuer should be the provider's https:// address, as in {shape}")
        for key in ("audience", "jwks_url"):
            if spec.get(key) is not None and not isinstance(spec[key], str):
                raise ConfigError(f"identity {key} for {issuer} should be text")
        if spec.get("jwks_url") and not spec["jwks_url"].startswith("https://"):
            raise ConfigError(f"identity jwks_url for {issuer} should be an https:// address")
        out.append(Login(issuer, spec.get("audience"), spec.get("jwks_url")))
    return out


def load_config(path: str | os.PathLike | None = None, home: str | os.PathLike | None = None) -> Config:
    path = Path(path or os.environ.get("LOKRA_CONFIG", "policies.yaml")).resolve()
    if not path.exists():
        raise ConfigError(f"config not found: {path}")
    raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    db = raw.get("database", {})
    agents = {}
    for name, a in (raw.get("agents") or {}).items():
        a = a or {}
        if not isinstance(a, dict):
            raise ConfigError(f"{name}: an agent should be a set of settings, e.g. read: {{orders: '*'}}")
        if "clinic_ids" in a:
            raise ConfigError(f"{name}: clinic_ids was replaced by rows, e.g. "
                              f"rows: {{column: account_id, values: {a['clinic_ids']}, tables: {{accounts: id}}}}")
        unknown = sorted(set(a) - set(AGENT_KEYS))
        if unknown:
            raise ConfigError(f"{name}: unknown setting {', '.join(unknown)}; an agent can have {', '.join(AGENT_KEYS)}")
        read, write = _grants(name, a.get("read"), a.get("write"))
        agents[name] = AgentPolicy(
            name=name,
            description=a.get("description", ""),
            rows=_row_lock(name, a.get("rows")),
            read=read,
            write=write,
            max_rows=_whole(name, "max_rows", a.get("max_rows"), 200, 1),
            purposes=[str(p) for p in (a.get("purposes") or [])],
            rate_limit=_whole(name, "rate_limit", a.get("rate_limit"), 0, 0),
            approval=_approval(name, a.get("approval")),
        )
    roles: dict[str, str] = {}
    for agent in agents.values():
        if agent.role in roles:
            raise ConfigError(f"agents {roles[agent.role]} and {agent.name} would share the database role "
                              f"{agent.role}; rename one")
        roles[agent.role] = agent.name
    masking = raw.get("masking", {}) or {}
    for column, strategy in (masking.get("columns") or {}).items():
        if not valid_strategy(strategy):
            raise ConfigError(f"masking rule for {column}: unknown strategy {strategy!r}; "
                              f"use redact, last4 (any last1 or more), year_only, hash or none")
    slack = raw.get("slack") or {}
    if not isinstance(slack, dict):
        raise ConfigError("slack should look like: slack: {channel: C0123ABCD, approvers: [U0123ABCD]}")
    home = Path(home or os.environ.get("LOKRA_HOME") or path.parent / ".lokra").resolve()
    return Config(
        path=path,
        home=home,
        db_host=db.get("host", "127.0.0.1"),
        db_port=int(db.get("port", 55432)),
        db_name=db.get("dbname", "shop"),
        agents=agents,
        masking_columns={k.lower(): v for k, v in (masking.get("columns") or {}).items()},
        masking_detectors=list(masking.get("detectors") or []),
        approval_ttl_seconds=int(raw.get("approval_ttl_seconds", 3600)),
        pending_ttl_seconds=_seconds(raw, "pending_ttl_seconds", 86400),
        require_purpose=bool(raw.get("require_purpose", False)),
        slack_channel=slack.get("channel") or None,
        slack_approvers=[str(u) for u in (slack.get("approvers") or [])],
        issuers=_issuers(raw.get("issuers"), agents),
        logins=_logins(raw.get("identity")),
    )
