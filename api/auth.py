"""Optional API-key and role-based access guard for sensitive operational endpoints.

Disabled by default so local demo sessions and existing tests require no headers.
Enable by setting ``API_AUTH_ENABLED=true`` and ``API_AUTH_TOKENS="key1:admin,key2:duty"``
(or JSON object ``{"key1": "admin", "key2": "duty"}``), or pass ``auth_config`` to ``create_app``.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import json
import os
from typing import Callable

from fastapi import HTTPException, Request


def _parse_tokens(raw: str) -> dict[str, str]:
    raw = (raw or "").strip()
    if not raw:
        return {}
    if raw.startswith("{"):
        data = json.loads(raw)
        if not isinstance(data, dict):
            raise ValueError("API_AUTH_TOKENS JSON must be an object mapping token -> role")
        return {str(k).strip(): str(v).strip().lower() for k, v in data.items() if str(k).strip()}
    tokens: dict[str, str] = {}
    for item in raw.split(","):
        item = item.strip()
        if not item:
            continue
        if ":" in item:
            tok, role = item.split(":", 1)
            if tok.strip():
                tokens[tok.strip()] = role.strip().lower() or "viewer"
        else:
            tokens[item] = "admin"
    return tokens


@dataclass(frozen=True)
class AuthConfig:
    enabled: bool = False
    tokens: dict[str, str] = field(default_factory=dict)

    @classmethod
    def from_env(cls) -> "AuthConfig":
        raw_enabled = os.getenv("API_AUTH_ENABLED", "").strip().lower()
        tokens = _parse_tokens(os.getenv("API_AUTH_TOKENS", ""))
        enabled = raw_enabled in ("1", "true", "yes", "on") or (raw_enabled == "" and bool(tokens))
        return cls(enabled=enabled, tokens=tokens)

    def public(self) -> dict:
        return {"enabled": self.enabled, "configured_roles": sorted(set(self.tokens.values()))}


def _extract_token(request: Request) -> str | None:
    auth = request.headers.get("authorization", "").strip()
    if auth.lower().startswith("bearer "):
        return auth[7:].strip() or None
    key = request.headers.get("x-api-key", "").strip()
    return key or None


def require_roles(*allowed_roles: str) -> Callable:
    """FastAPI dependency enforcing token auth and role check when auth is enabled."""
    allowed = {r.lower() for r in allowed_roles} | {"admin"}

    def dependency(request: Request) -> dict:
        cfg: AuthConfig = getattr(request.app.state, "auth_config", AuthConfig())
        if not cfg.enabled:
            return {"authenticated": False, "role": "anonymous"}
        token = _extract_token(request)
        if not token or token not in cfg.tokens:
            raise HTTPException(status_code=401, detail="未提供有效访问凭证（需 Authorization: Bearer 或 X-API-Key）")
        role = cfg.tokens[token]
        if allowed_roles and role not in allowed:
            raise HTTPException(status_code=403, detail=f"当前角色「{role}」无权执行该操作，需要：{'/'.join(sorted(allowed))}")
        return {"authenticated": True, "role": role}

    return dependency
