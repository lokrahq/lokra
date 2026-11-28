"""Row locks that follow each request: the gate signs which rows a request may touch, and Postgres checks the
signature before row-level security uses it, so SQL that reaches the database as the agent cannot change it."""
from __future__ import annotations

import hashlib
import hmac
import json
import time

import psycopg
from psycopg import sql

SETTING = "lokra.scope"
TTL_SECONDS = 900

FUNCTION = r"""
CREATE OR REPLACE FUNCTION lokra.rows() RETURNS text[]
LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $fn$
DECLARE
  raw text := current_setting('lokra.scope', true);
  body text;
  claims jsonb;
  inner_pad bytea;
  outer_pad bytea;
BEGIN
  IF raw IS NULL OR length(raw) < 67 OR substr(raw, length(raw) - 64, 1) <> '.' THEN
    RAISE EXCEPTION 'Lokra: this request does not say whose rows it may touch' USING ERRCODE = '42501';
  END IF;
  body := left(raw, length(raw) - 65);
  BEGIN
    claims := body::jsonb;
  EXCEPTION WHEN others THEN
    RAISE EXCEPTION 'Lokra: the row scope of this request is not valid' USING ERRCODE = '42501';
  END;
  SELECT k.ipad, k.opad INTO inner_pad, outer_pad FROM lokra.scope_keys k WHERE k.kid = claims->>'kid';
  IF inner_pad IS NULL
     OR encode(sha256(outer_pad || sha256(inner_pad || convert_to(body, 'UTF8'))), 'hex') <> right(raw, 64) THEN
    RAISE EXCEPTION 'Lokra: the row scope of this request is not valid' USING ERRCODE = '42501';
  END IF;
  IF claims->>'role' IS DISTINCT FROM session_user::text THEN
    RAISE EXCEPTION 'Lokra: the row scope of this request was issued to another agent' USING ERRCODE = '42501';
  END IF;
  IF (claims->>'exp')::bigint < extract(epoch FROM clock_timestamp()) THEN
    RAISE EXCEPTION 'Lokra: the row scope of this request has expired' USING ERRCODE = '42501';
  END IF;
  RETURN ARRAY(SELECT jsonb_array_elements_text(claims->'rows'));
END
$fn$
"""


def key(signing_key: bytes) -> bytes:
    """Derived from the gate's signing key, so the database never holds a key that can mint agent tokens."""
    return hmac.new(signing_key, b"lokra row scope v1", hashlib.sha256).digest()


def key_id(scope_key: bytes) -> str:
    return hashlib.sha256(scope_key).hexdigest()[:16]


def sign(scope_key: bytes, role: str, values: list, ttl: int = TTL_SECONDS) -> str:
    body = json.dumps({"exp": int(time.time()) + ttl, "kid": key_id(scope_key), "role": role,
                       "rows": [str(v) for v in values]}, separators=(",", ":"), sort_keys=True)
    return body + "." + hmac.new(scope_key, body.encode(), hashlib.sha256).hexdigest()


def apply(conn: psycopg.Connection, scope_key: bytes, role: str, values: list) -> None:
    conn.execute("SELECT set_config(%s, %s, false)", (SETTING, sign(scope_key, role, values)))


def _pads(scope_key: bytes) -> tuple[bytes, bytes]:
    """HMAC-SHA256's inner and outer keys, so Postgres can check the signature with its built-in sha256()."""
    block = scope_key.ljust(64, b"\0")
    return bytes(b ^ 0x36 for b in block), bytes(b ^ 0x5C for b in block)


def install(conn: psycopg.Connection, scope_key: bytes) -> None:
    """Create the lokra schema, store this gate's key and (re)create lokra.rows(). Several gates can share a
    database: each keeps its own key, looked up by id."""
    inner, outer = _pads(scope_key)
    conn.execute("CREATE SCHEMA IF NOT EXISTS lokra")
    conn.execute("REVOKE ALL ON SCHEMA lokra FROM PUBLIC")
    conn.execute("CREATE TABLE IF NOT EXISTS lokra.scope_keys "
                 "(kid text PRIMARY KEY, ipad bytea NOT NULL, opad bytea NOT NULL)")
    conn.execute("REVOKE ALL ON lokra.scope_keys FROM PUBLIC")
    conn.execute("INSERT INTO lokra.scope_keys (kid, ipad, opad) VALUES (%s, %s, %s) "
                 "ON CONFLICT (kid) DO UPDATE SET ipad = EXCLUDED.ipad, opad = EXCLUDED.opad",
                 (key_id(scope_key), inner, outer))
    conn.execute(FUNCTION)
    conn.execute("REVOKE ALL ON FUNCTION lokra.rows() FROM PUBLIC")


def granted(conn: psycopg.Connection, role: str) -> bool:
    """Whether `role` may call lokra.rows(), read from the catalog so an admin without rights on the lokra
    schema can still ask."""
    return conn.execute("SELECT EXISTS (SELECT 1 FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace, "
                        "aclexplode(p.proacl) a WHERE n.nspname = 'lokra' AND p.proname = 'rows' "
                        "AND a.grantee = (SELECT oid FROM pg_roles WHERE rolname = %s))", (role,)).fetchone()[0]


def condition(column: str, column_type: str) -> sql.Composed:
    """The row policy for a per-request lock. The sub-select makes Postgres check the scope once per query, and
    the cast to the column's own type keeps its indexes usable."""
    return sql.SQL("{} = ANY ((SELECT lokra.rows())::" + column_type + "[])").format(sql.Identifier(column))
