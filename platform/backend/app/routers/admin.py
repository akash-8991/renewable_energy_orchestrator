"""Tenant control plane (BR-PLT-01: "a new tenant can be provisioned and
configured without source-code changes") and per-tenant user management
(FR-PLT-002: platform admins are blocked from tenant operational data by
default; every cross-tenant read here is an explicit, audited break-glass).
"""

from __future__ import annotations

import re

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, field_validator
from output.audit import append_audit_event
from database.connection import break_glass_cross_tenant
from models.canonical import Role, Tenant, User
from reo_common.security import AuthContext, hash_password
from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from ..deps import db_session, require_permission
from ..security_http import password_problem

router = APIRouter(prefix="/admin", tags=["admin"])


class TenantCreateRequest(BaseModel):
    slug: str
    name: str
    deployment_mode: str = "pooled"
    data_residency: str = "EU"
    timezone: str = "Europe/London"
    market_area: str = "GB"


class TenantSummary(BaseModel):
    id: str
    slug: str
    name: str
    deployment_mode: str
    created_at: str


@router.post("/tenants", response_model=TenantSummary)
def create_tenant(
    body: TenantCreateRequest,
    ctx: AuthContext = Depends(require_permission("manage:tenants")),
    db: Session = Depends(db_session),
) -> TenantSummary:
    with break_glass_cross_tenant():
        existing = db.execute(select(Tenant).where(Tenant.slug == body.slug)).scalar_one_or_none()
        if existing:
            raise HTTPException(status.HTTP_409_CONFLICT, f"tenant slug '{body.slug}' already exists")
        tenant = Tenant(
            slug=body.slug, name=body.name, deployment_mode=body.deployment_mode,
            data_residency=body.data_residency, timezone=body.timezone, market_area=body.market_area,
        )
        db.add(tenant)
        db.flush()
        append_audit_event(db, tenant_id=None, actor_id=ctx.user_id, actor_label=ctx.email,
                            event_type="platform.tenant_provisioned", payload={"tenant_id": tenant.id, "slug": tenant.slug})
        db.commit()
        return TenantSummary(id=tenant.id, slug=tenant.slug, name=tenant.name, deployment_mode=tenant.deployment_mode, created_at=tenant.created_at.isoformat())


@router.get("/tenants", response_model=list[TenantSummary])
def list_tenants(ctx: AuthContext = Depends(require_permission("read:platform")), db: Session = Depends(db_session)) -> list[TenantSummary]:
    with break_glass_cross_tenant():
        rows = db.execute(select(Tenant).order_by(Tenant.created_at.desc())).scalars().all()
        append_audit_event(db, tenant_id=None, actor_id=ctx.user_id, actor_label=ctx.email,
                            event_type="platform.break_glass.list_tenants", payload={"count": len(rows)})
        db.commit()
        return [TenantSummary(id=t.id, slug=t.slug, name=t.name, deployment_mode=t.deployment_mode, created_at=t.created_at.isoformat()) for t in rows]


_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


class UserCreateRequest(BaseModel):
    email: str
    display_name: str
    password: str
    roles: list[str]

    @field_validator("email")
    @classmethod
    def _validate_email_shape(cls, v: str) -> str:
        # Deliberately a plain shape check, not pydantic's EmailStr: this is
        # an internal admin-provisioning endpoint, and EmailStr's
        # email-validator dependency rejects RFC 2606 reserved TLDs
        # (.test, .example, .invalid, .localhost) outright — exactly the
        # convention this platform's own seed data uses for demo accounts
        # (db/seed.py's *@demo-utility.test users). Deliverability isn't
        # the property that matters for an admin creating an internal
        # account; a well-formed address is.
        if not _EMAIL_RE.match(v):
            raise ValueError("not a well-formed email address")
        return v


class UserSummary(BaseModel):
    id: str
    email: str
    display_name: str
    roles: list[str]
    is_active: bool


VALID_ROLES = {r.value for r in Role} - {Role.PLATFORM_ADMIN.value}  # tenant admins cannot grant platform-level access


@router.post("/users", response_model=UserSummary)
def create_user(
    body: UserCreateRequest, ctx: AuthContext = Depends(require_permission("manage:users")), db: Session = Depends(db_session)
) -> UserSummary:
    allowed_roles = {r.value for r in Role} if ctx.is_platform_admin else VALID_ROLES
    invalid = set(body.roles) - allowed_roles
    if invalid:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, f"invalid roles: {invalid}")
    problem = password_problem(body.password)
    if problem:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, problem)

    existing = db.execute(select(User).where(User.tenant_id == ctx.tenant_id, User.email == body.email)).scalar_one_or_none()
    if existing:
        raise HTTPException(status.HTTP_409_CONFLICT, "a user with this email already exists in this tenant")

    user = User(tenant_id=ctx.tenant_id, email=body.email, display_name=body.display_name, hashed_password=hash_password(body.password), roles=body.roles)
    db.add(user)
    db.flush()
    append_audit_event(db, tenant_id=ctx.tenant_id, actor_id=ctx.user_id, actor_label=ctx.email,
                        event_type="user.created", payload={"user_id": user.id, "email": user.email, "roles": user.roles})
    db.commit()
    return UserSummary(id=user.id, email=user.email, display_name=user.display_name, roles=user.roles, is_active=user.is_active)


@router.get("/users", response_model=list[UserSummary])
def list_users(ctx: AuthContext = Depends(require_permission("manage:users")), db: Session = Depends(db_session)) -> list[UserSummary]:
    rows = db.execute(select(User).order_by(User.created_at.desc())).scalars().all()
    return [UserSummary(id=u.id, email=u.email, display_name=u.display_name, roles=u.roles, is_active=u.is_active) for u in rows]


class UserUpdateRequest(BaseModel):
    is_active: bool | None = None
    roles: list[str] | None = None
    display_name: str | None = None
    password: str | None = None  # admin-initiated reset


def _active_tenant_admins(db: Session, tenant_id: str) -> int:
    rows = db.execute(select(User).where(User.tenant_id == tenant_id, User.is_active.is_(True))).scalars().all()
    return sum(1 for u in rows if Role.TENANT_ADMIN.value in (u.roles or []))


@router.patch("/users/{user_id}", response_model=UserSummary)
def update_user(
    user_id: str, body: UserUpdateRequest,
    ctx: AuthContext = Depends(require_permission("manage:users")), db: Session = Depends(db_session),
) -> UserSummary:
    """Deactivate/reactivate a user, change their roles, or reset their
    password. Takes effect on the user's very next request — the api checks
    the account on every call rather than trusting the token it issued."""
    user = db.execute(select(User).where(User.id == user_id, User.tenant_id == ctx.tenant_id)).scalar_one_or_none()
    if user is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "user not found")

    changes: dict = {}
    if body.roles is not None:
        allowed_roles = {r.value for r in Role} if ctx.is_platform_admin else VALID_ROLES
        invalid = set(body.roles) - allowed_roles
        if invalid:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, f"invalid roles: {invalid}")
        changes["roles"] = {"from": list(user.roles or []), "to": body.roles}
    if body.is_active is not None and body.is_active != user.is_active:
        changes["is_active"] = {"from": user.is_active, "to": body.is_active}
    if body.display_name is not None:
        changes["display_name"] = body.display_name
    if body.password is not None:
        problem = password_problem(body.password)
        if problem:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, problem)
        changes["password_reset"] = True

    # never let a tenant lose its last administrator, and don't let an admin
    # lock themselves out by accident
    loses_admin = (
        ("roles" in changes and Role.TENANT_ADMIN.value not in body.roles)
        or changes.get("is_active", {}).get("to") is False
    ) and Role.TENANT_ADMIN.value in (user.roles or []) and user.is_active
    if loses_admin and _active_tenant_admins(db, ctx.tenant_id) <= 1 and not ctx.is_platform_admin:
        raise HTTPException(status.HTTP_409_CONFLICT, "this is the tenant's last active administrator — create or promote another one first")
    if user.id == ctx.user_id and changes.get("is_active", {}).get("to") is False:
        raise HTTPException(status.HTTP_409_CONFLICT, "you cannot deactivate your own account")

    if "roles" in changes:
        user.roles = body.roles
    if "is_active" in changes:
        user.is_active = body.is_active
    if "display_name" in changes:
        user.display_name = body.display_name
    if body.password is not None:
        user.hashed_password = hash_password(body.password)
    db.flush()
    event = "user.deactivated" if changes.get("is_active", {}).get("to") is False else "user.updated"
    append_audit_event(
        db, tenant_id=ctx.tenant_id, actor_id=ctx.user_id, actor_label=ctx.email,
        event_type=event, payload={"user_id": user.id, "email": user.email, "changes": {k: v for k, v in changes.items() if k != "password_reset"}, "password_reset": bool(body.password)},
    )
    db.commit()
    return UserSummary(id=user.id, email=user.email, display_name=user.display_name, roles=user.roles, is_active=user.is_active)


@router.post("/reset-operational-data")
def reset_operational_data(
    ctx: AuthContext = Depends(require_permission("manage:platform_config")),
    db: Session = Depends(db_session),
) -> dict:
    """Wipes operational test data (decisions, actions, approvals, telemetry,
    connectors, proposals, export jobs, and scenario runs) for the tenant,
    returning the platform to a clean slate while preserving all portfolio assets,
    sites, batteries, users, and customer profiles."""
    from models.canonical import (
        Action, AgentCallLog, AgentEvalRun, Approval, Command, Connector,
        CredentialRef, DataMappingProposal, Decision, DocumentIntake,
        ExportJob, ScenarioRun, Signal, TableMappingRule, Telemetry
    )

    # Deletions strictly ordered by foreign key dependencies
    db.execute(delete(Command).where(Command.tenant_id == ctx.tenant_id))
    db.execute(delete(Signal).where(Signal.tenant_id == ctx.tenant_id))
    db.execute(delete(Approval).where(Approval.tenant_id == ctx.tenant_id))
    db.execute(delete(Action).where(Action.tenant_id == ctx.tenant_id))
    db.execute(delete(ScenarioRun).where(ScenarioRun.tenant_id == ctx.tenant_id))
    db.execute(delete(Decision).where(Decision.tenant_id == ctx.tenant_id))
    db.execute(delete(Telemetry).where(Telemetry.tenant_id == ctx.tenant_id))
    db.execute(delete(Connector).where(Connector.tenant_id == ctx.tenant_id))
    db.execute(delete(CredentialRef).where(CredentialRef.tenant_id == ctx.tenant_id))
    db.execute(delete(DataMappingProposal).where(DataMappingProposal.tenant_id == ctx.tenant_id))
    db.execute(delete(DocumentIntake).where(DocumentIntake.tenant_id == ctx.tenant_id))
    db.execute(delete(TableMappingRule).where(TableMappingRule.tenant_id == ctx.tenant_id))
    db.execute(delete(ExportJob).where(ExportJob.tenant_id == ctx.tenant_id))
    db.execute(delete(AgentCallLog).where(AgentCallLog.tenant_id == ctx.tenant_id))
    db.execute(delete(AgentEvalRun).where(AgentEvalRun.tenant_id == ctx.tenant_id))

    try:
        from .simulation import SCENARIO_KEY, _client
        _client().delete(SCENARIO_KEY)
    except Exception:
        pass

    append_audit_event(
        db, tenant_id=ctx.tenant_id, actor_id=ctx.user_id, actor_label=ctx.email,
        event_type="platform.operational_data_reset", payload={"reset_by": ctx.email}
    )
    db.commit()
    return {
        "status": "success",
        "message": "All operational data, decisions, action tickets, telemetry, and connectors have been reset. Portfolio assets, customer accounts, and users are preserved.",
        "tenant_id": ctx.tenant_id,
        "reset_by": ctx.email,
    }
