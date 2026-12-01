"""Who is calling: validates the Microsoft Entra ID access token the desktop app sends.

The desktop app signs the user in with Microsoft (work/school or personal account) and asks for a token for this
gateway's own scope (api://<client-id>/access_as_user). That token is a signed JWT, so the gateway checks it locally
against Microsoft's published signing keys - it never sees the user's Microsoft Graph (mail/calendar) token.
"""
from __future__ import annotations

import hashlib
import logging
from dataclasses import dataclass

import jwt
from fastapi import Header, HTTPException

from gateway.config import settings

log = logging.getLogger("gateway.auth")

JWKS_URL = "https://login.microsoftonline.com/common/discovery/v2.0/keys"
_jwks_client: jwt.PyJWKClient | None = None


@dataclass(frozen=True)
class Caller:
    user_id: str          # stable per user: "<tenant id>:<object id>" (or "dev:<hash>")
    name: str = ""
    username: str = ""


def _jwks() -> jwt.PyJWKClient:
    global _jwks_client
    if _jwks_client is None:
        _jwks_client = jwt.PyJWKClient(JWKS_URL, cache_keys=True, lifespan=3600)
    return _jwks_client


def _unauthorized(detail: str) -> HTTPException:
    return HTTPException(401, detail, headers={"WWW-Authenticate": "Bearer"})


def verify_token(token: str) -> Caller:
    s = settings()
    if token in s.dev_keys:
        return Caller(user_id="dev:" + hashlib.sha256(token.encode()).hexdigest()[:12], name="Developer")
    if not s.client_id:
        raise _unauthorized("Gateway is not configured for Microsoft sign-in (GATEWAY_CLIENT_ID is unset).")
    try:
        key = _jwks().get_signing_key_from_jwt(token).key
        claims = jwt.decode(token, key, algorithms=["RS256"], audience=[s.client_id, f"api://{s.client_id}"],
                            options={"require": ["exp", "iss", "aud", "tid", "oid"]})
    except jwt.ExpiredSignatureError:
        raise _unauthorized("Token expired - sign in again.")
    except (jwt.InvalidTokenError, jwt.PyJWKClientError) as e:
        log.info("rejected token: %s", e)
        raise _unauthorized("Invalid token.")
    tid = claims["tid"]
    if claims["iss"] != f"https://login.microsoftonline.com/{tid}/v2.0":
        raise _unauthorized("Token issuer not accepted.")
    if s.allowed_tenants and tid not in s.allowed_tenants:
        raise HTTPException(403, "Your organisation is not enabled for Jarvis.")
    if s.required_scope not in (claims.get("scp") or "").split():
        raise HTTPException(403, f"Token is missing the '{s.required_scope}' permission.")
    return Caller(user_id=f"{tid}:{claims['oid']}", name=claims.get("name", ""),
                  username=claims.get("preferred_username", ""))


def current_caller(authorization: str = Header(default="")) -> Caller:
    """FastAPI dependency. Plain (sync) def so the first JWKS download runs in the threadpool."""
    scheme, _, token = authorization.partition(" ")
    if scheme.lower() != "bearer" or not token.strip():
        raise _unauthorized("Sign in with Microsoft to use Jarvis.")
    return verify_token(token.strip())
