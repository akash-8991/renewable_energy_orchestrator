"""JWT issuing/verification, password hashing, and RBAC permission checks."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

import bcrypt
from jose import JWTError, jwt

from .config import get_settings
from models.canonical import Role

settings = get_settings()

# Passlib's bcrypt wrapper is unmaintained and breaks against bcrypt>=4.1
# (https://github.com/pyca/bcrypt/issues/684), so we call the bcrypt
# package directly — it's a maintained, minimal dependency for this.
_BCRYPT_MAX_BYTES = 72  # bcrypt silently truncates beyond this; reject instead of truncating


def hash_password(password: str) -> str:
    raw = password.encode("utf-8")
    if len(raw) > _BCRYPT_MAX_BYTES:
        raise ValueError(f"password exceeds bcrypt's {_BCRYPT_MAX_BYTES}-byte limit")
    return bcrypt.hashpw(raw, bcrypt.gensalt()).decode("utf-8")


def verify_password(password: str, hashed: str) -> bool:
    try:
        return bcrypt.checkpw(password.encode("utf-8"), hashed.encode("utf-8"))
    except ValueError:
        return False


def create_access_token(*, subject: str, tenant_id: str, roles: list[str], extra: dict | None = None) -> str:
    now = datetime.now(timezone.utc)
    payload = {
        "sub": subject,
        "tenant_id": tenant_id,
        "roles": roles,
        "iat": now,
        "exp": now + timedelta(minutes=settings.jwt_expiry_minutes),
        **(extra or {}),
    }
    return jwt.encode(payload, settings.jwt_secret, algorithm=settings.jwt_algorithm)


def decode_access_token(token: str) -> dict[str, Any]:
    try:
        return jwt.decode(token, settings.jwt_secret, algorithms=[settings.jwt_algorithm])
    except JWTError as exc:
        raise ValueError("invalid or expired token") from exc


# ---------------------------------------------------------------------------
# RBAC — FRD §4 permission surface
# ---------------------------------------------------------------------------

# Coarse-grained permission catalogue. Each role maps to the set of
# permissions it holds; endpoints declare the permission(s) they require.
PERMISSIONS: dict[str, set[str]] = {
    Role.VIEWER: {"read:dashboard", "read:decisions", "read:audit"},
    Role.OPERATOR: {
        "read:dashboard", "read:decisions", "read:audit",
        "approve:assigned", "acknowledge:signal", "override:bounded",
        "manage:forecast_criteria",
    },
    Role.SENIOR_OPERATOR: {
        "read:dashboard", "read:decisions", "read:audit",
        "approve:assigned", "approve:four_eyes", "acknowledge:signal",
        "override:bounded", "pause:operations", "e_stop:trigger",
        "manage:forecast_criteria",
    },
    Role.PORTFOLIO_MANAGER: {
        "read:dashboard", "read:decisions", "read:audit",
        "manage:objective_policy", "manage:scenarios", "read:economics", "ingest:files",
        "manage:constraints", "manage:forecast_criteria", "manage:assets",
    },
    Role.OT_ADMIN: {
        "read:dashboard", "read:decisions", "read:audit",
        "manage:adapters", "manage:command_envelopes", "read:control_readiness",
    },
    Role.MODEL_ADMIN: {
        "read:dashboard", "read:decisions", "read:audit",
        "manage:model_registry", "manage:model_eval", "deploy:model",
        "manage:forecast_criteria",
    },
    Role.TENANT_ADMIN: {
        "read:dashboard", "read:decisions", "read:audit",
        "manage:users", "manage:settings", "manage:connectors",
        "manage:policies", "activate:connector", "ingest:files",
        "manage:forecast_criteria", "manage:assets",
    },
    Role.AUDITOR_DPO: {
        "read:dashboard", "read:decisions", "read:audit",
        "export:evidence", "read:privacy", "manage:dsr",
    },
    Role.PLATFORM_ADMIN: {
        "read:platform", "manage:tenants", "manage:platform_config",
        "read:platform_health", "break_glass:cross_tenant",
    },
}

# Every permission string declared anywhere above, computed once at import
# time — this is what makes PLATFORM_ADMIN a true superuser below: the union
# of every *other* role's permissions too, not just its own five. Because
# it's derived from PERMISSIONS itself rather than a separately maintained
# list, a permission added to any role later is automatically covered here
# too, with nothing to keep in sync.
_ALL_PERMISSIONS: frozenset[str] = frozenset(p for perms in PERMISSIONS.values() for p in perms)


def _is_platform_admin_role(role: Any) -> bool:
    if not role:
        return False
    val = getattr(role, "value", role)
    if not isinstance(val, str):
        val = str(val)
    normalized = val.strip().lower().replace(" ", "_").replace("-", "_")
    return normalized in ("platform_admin", "platformadmin", "superuser", "super_user")


class AuthContext:
    def __init__(self, user_id: str, tenant_id: str, roles: list[str], email: str, display_name: str = ""):
        self.user_id = user_id
        self.tenant_id = tenant_id
        self.roles = roles
        self.email = email
        self.display_name = display_name or email

    @property
    def is_platform_admin(self) -> bool:
        return any(_is_platform_admin_role(r) for r in (self.roles or []))

    @property
    def permissions(self) -> set[str]:
        # Superuser: PLATFORM_ADMIN gets every permission that exists, not
        # just the ones its own role entry lists. This is deliberately not
        # "PLATFORM_ADMIN plus whatever other roles this user also has" —
        # it's every feature, full stop, per an explicit request that this
        # role should have no access-control restriction anywhere. Applies
        # here (not just in has_permission below) so the frontend, which
        # reads this same set via GET /auth/me, shows every control too
        # instead of hiding ones gated by a permission the role wasn't
        # otherwise individually assigned.
        if self.is_platform_admin:
            return set(_ALL_PERMISSIONS)
        perms: set[str] = set()
        for role in (self.roles or []):
            perms |= PERMISSIONS.get(role, set())
        return perms

    def has_permission(self, permission: str) -> bool:
        if self.is_platform_admin:
            return True
        return permission in self.permissions

    def require(self, permission: str) -> None:
        if self.is_platform_admin:
            return
        if not self.has_permission(permission):
            raise PermissionError(f"missing permission: {permission}")

    def has_role(self, role: str) -> bool:
        if self.is_platform_admin:
            return True
        return role in (self.roles or [])
