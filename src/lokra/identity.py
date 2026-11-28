"""Who a request comes from and whose rows it may touch: Lokra tokens, tokens an app mints with an issuer key,
and login tokens from the app's own identity provider."""
from __future__ import annotations

import json
import secrets
import time
import urllib.request

import jwt

from . import tokens
from .config import AgentPolicy, Config, Login
from .net import tls_context

ASYMMETRIC = ["RS256", "RS384", "RS512", "PS256", "PS384", "PS512", "ES256", "ES384", "ES512", "EdDSA"]
LEEWAY_SECONDS = 30

_key_clients: dict[str, jwt.PyJWKClient] = {}


class IdentityError(Exception):
    pass


def _issuers_path(cfg: Config):
    return cfg.home / "issuers.json"


def issuer_keys(cfg: Config) -> dict[str, str]:
    path = _issuers_path(cfg)
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}


def issuer_key(cfg: Config, name: str, rotate: bool = False) -> str:
    """The secret an app signs its tokens with. Rotating it makes every token signed with the old one invalid."""
    keys = issuer_keys(cfg)
    if rotate or name not in keys:
        keys[name] = secrets.token_urlsafe(32)
        cfg.ensure_home()
        path = _issuers_path(cfg)
        path.write_text(json.dumps(keys, indent=2), encoding="utf-8")
        path.chmod(0o600)
    return keys[name]


def agent_claims(cfg: Config, signing_key: bytes, token: str | None) -> dict:
    """Verify the agent's own token: one Lokra minted, or a JWT an app signed with its issuer key."""
    if not token or token.strip().startswith("lokra1."):
        return tokens.verify(signing_key, token)
    token = token.strip()
    try:
        name = jwt.get_unverified_header(token).get("kid")
    except jwt.PyJWTError:
        raise IdentityError("malformed token") from None
    allowed = cfg.issuers.get(str(name))
    secret = issuer_keys(cfg).get(str(name))
    if allowed is None or secret is None:
        raise IdentityError(f"the token names issuer {name!r}, which this gate does not know; "
                            f"list it under issuers in the policy and run lokra issuer-key {name}")
    try:
        claims = jwt.decode(token, secret, algorithms=["HS256"], leeway=LEEWAY_SECONDS,
                            options={"require": ["exp", "agent"]})
    except jwt.ExpiredSignatureError:
        raise IdentityError(f"the token from {name} has expired; mint a new one") from None
    except jwt.PyJWTError as e:
        raise IdentityError(f"the token from {name} is not valid: {e}") from None
    if claims["agent"] not in allowed:
        raise IdentityError(f"issuer {name} may not mint tokens for {claims['agent']}")
    if claims["exp"] - time.time() > tokens.MAX_TTL_SECONDS + LEEWAY_SECONDS:
        raise IdentityError(f"the token from {name} lasts longer than {tokens.MAX_TTL_SECONDS // 3600} hours; "
                            f"mint shorter-lived tokens")
    claims.setdefault("sub", name)
    claims["issuer"] = str(name)
    return claims


def _key_client(login: Login) -> jwt.PyJWKClient:
    client = _key_clients.get(login.issuer)
    if client is None:
        url = login.jwks_url
        if not url:
            discovery = login.issuer.rstrip("/") + "/.well-known/openid-configuration"
            try:
                with urllib.request.urlopen(discovery, timeout=10, context=tls_context()) as res:
                    url = json.loads(res.read())["jwks_uri"]
            except (OSError, ValueError, KeyError) as e:
                raise IdentityError(f"could not read {discovery}: {e}") from None
        client = jwt.PyJWKClient(url, cache_keys=True, lifespan=3600, timeout=10, ssl_context=tls_context())
        _key_clients[login.issuer] = client
    return client


def login_claims(cfg: Config, token: str) -> dict:
    """Verify a user's login token against the identity provider's published keys."""
    if not cfg.logins:
        raise IdentityError("this gate takes no login tokens; add an identity section to the policy")
    try:
        issuer = jwt.decode(token, options={"verify_signature": False}).get("iss")
    except jwt.PyJWTError:
        raise IdentityError("the login token is not a JWT") from None
    login = next((entry for entry in cfg.logins if entry.issuer == issuer), None)
    if login is None:
        raise IdentityError(f"the login token comes from {issuer!r}, which the policy does not trust")
    try:
        signing_key = _key_client(login).get_signing_key_from_jwt(token)
        claims = jwt.decode(token, signing_key.key, algorithms=ASYMMETRIC, issuer=login.issuer,
                            audience=login.audience, leeway=LEEWAY_SECONDS,
                            options={"require": ["exp", "iss", "sub"], "verify_aud": login.audience is not None})
    except jwt.ExpiredSignatureError:
        raise IdentityError("the login token has expired") from None
    except jwt.PyJWTError as e:
        raise IdentityError(f"the login token is not valid: {e}") from None
    return claims


def _claim(claims: dict, name: str):
    """An exact claim name first, as providers' namespaced claims contain dots, then a dotted path."""
    if name in claims:
        return claims[name]
    value = claims
    for part in name.split("."):
        if not isinstance(value, dict) or part not in value:
            return None
        value = value[part]
    return value


def _values(raw, where: str) -> list[str] | None:
    if raw is None:
        return None
    items = raw if isinstance(raw, list) else [raw]
    if not items or not all(isinstance(v, (str, int)) and not isinstance(v, bool) for v in items):
        raise IdentityError(f"{where} should be a number, text or a list of those")
    return [str(v) for v in items]


def rows_for(agent: AgentPolicy, claims: dict, login: dict | None) -> list[str] | None:
    """The values this request's rows are locked to, or None when the agent's lock is fixed or absent."""
    lock = agent.rows
    if not lock or not lock.per_request:
        return None
    if "issuer" in claims:
        from_token = _values(_claim(claims, lock.claim), f"claim {lock.claim} of the token from {claims['issuer']}")
    else:
        from_token = _values(claims.get("rows"), "the token's rows")
    from_login = _values(_claim(login, lock.claim), f"claim {lock.claim} of the login token") if login else None
    if login is not None and from_login is None:
        raise IdentityError(f"the login token has no {lock.claim} claim, which {agent.name} locks rows by")
    if from_token and from_login and set(from_token) != set(from_login):
        raise IdentityError("the agent's token and the login token name different rows")
    values = from_login or from_token
    if not values:
        raise IdentityError(f"{agent.name} only sees the rows each request names, and this request names none; "
                            f"send the user's login token, or mint the token with --rows")
    return values
