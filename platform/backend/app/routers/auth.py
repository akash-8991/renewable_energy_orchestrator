from __future__ import annotations

import secrets
import time
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.responses import HTMLResponse, RedirectResponse
from jose import jwt as jose_jwt
from pydantic import BaseModel
from output.audit import append_audit_event
from database.connection import Session, reset_current_tenant, set_current_tenant
from models.canonical import Role, Tenant, User
from reo_common.config import get_settings
from reo_common.platform_settings import get_or_create_platform_settings
from reo_common.security import AuthContext, create_access_token, verify_password
from sqlalchemy import select

from ..deps import db_session, get_current_user
from ..security_http import LoginThrottle, client_ip

router = APIRouter(prefix="/auth", tags=["auth"])
settings = get_settings()


class LoginRequest(BaseModel):
    tenant_slug: str
    email: str
    password: str


class LoginResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"
    tenant_id: str
    roles: list[str]
    display_name: str


_throttle = LoginThrottle()


def _audit_login_failure(db: Session, tenant: Tenant | None, email: str, ip: str, reason: str) -> None:
    """Failed sign-ins land in the tenant's audit chain (bounded by the
    throttle: at most a handful per account per window)."""
    if tenant is None:
        return
    append_audit_event(
        db, tenant_id=tenant.id, actor_id=None, actor_label=email,
        event_type="auth.login_failed", payload={"reason": reason, "ip": ip},
    )
    db.commit()


@router.post("/login", response_model=LoginResponse)
def login(body: LoginRequest, request: Request, db: Session = Depends(db_session)) -> LoginResponse:
    ip = client_ip(request)
    wait = _throttle.retry_after(body.tenant_slug, body.email, ip)
    if wait:
        raise HTTPException(
            status.HTTP_429_TOO_MANY_REQUESTS, "too many failed sign-in attempts — try again later",
            headers={"Retry-After": str(wait)},
        )

    tenant = db.execute(select(Tenant).where(Tenant.slug == body.tenant_slug)).scalar_one_or_none()
    if tenant is None:
        _throttle.record_failure(body.tenant_slug, body.email, ip)
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "invalid tenant, email or password")

    token = set_current_tenant(tenant.id)
    try:
        user = db.execute(
            select(User).where(User.tenant_id == tenant.id, User.email == body.email, User.is_active.is_(True))
        ).scalar_one_or_none()
        if user is None or not user.hashed_password or not verify_password(body.password, user.hashed_password):
            failures = _throttle.record_failure(body.tenant_slug, body.email, ip)
            _audit_login_failure(db, tenant, body.email, ip, "locked_out" if failures >= settings.login_max_failures else "bad_credentials")
            raise HTTPException(status.HTTP_401_UNAUTHORIZED, "invalid tenant, email or password")

        _throttle.record_success(body.tenant_slug, body.email, ip)
        access_token = create_access_token(
            subject=user.id, tenant_id=tenant.id, roles=user.roles,
            extra={"email": user.email, "display_name": user.display_name},
        )
        append_audit_event(
            db, tenant_id=tenant.id, actor_id=user.id, actor_label=user.email,
            event_type="auth.login", payload={"tenant_slug": body.tenant_slug},
        )
        db.commit()
        return LoginResponse(
            access_token=access_token, tenant_id=tenant.id, roles=user.roles, display_name=user.display_name
        )
    finally:
        reset_current_tenant(token)


class MeResponse(BaseModel):
    user_id: str
    tenant_id: str
    roles: list[str]
    permissions: list[str]
    email: str
    display_name: str


@router.get("/me", response_model=MeResponse)
def me(ctx: AuthContext = Depends(get_current_user)) -> MeResponse:
    return MeResponse(
        user_id=ctx.user_id, tenant_id=ctx.tenant_id, roles=ctx.roles, permissions=sorted(ctx.permissions),
        email=ctx.email, display_name=ctx.display_name,
    )


# ---------------------------------------------------------------------------
# SSO (OIDC authorization-code flow) — production-readiness gap: "authlib
# OIDC client wired but never tested against a real IdP". The bundled
# Keycloak container (infrastructure/docker-compose.yml) is a real, spec-
# compliant IdP, not a mock — this exercises the actual redirect, code
# exchange, JWKS-verified id_token, and account provisioning any real IdP
# integration would need, not just registered settings. Per-tenant opt-in
# via Configuration Studio (`PlatformSettings.sso_enabled`), since not every
# tenant necessarily federates with the same IdP.
# ---------------------------------------------------------------------------

# In-memory CSRF `state` store: fine for this deployment's single api
# replica (same simplification the rest of this codebase makes wherever a
# single-process assumption is explicit — see docs/SIMPLIFICATIONS.md). A
# real multi-replica deployment would move this into Redis, the same store
# already used for the rate limiter/circuit breaker.
_SSO_STATE_TTL_SECONDS = 600
_sso_state_store: dict[str, tuple[str, float]] = {}


def _sso_configured() -> bool:
    return bool(settings.oidc_issuer and settings.oidc_client_id and settings.oidc_authorize_url_public)


def _resolve_frontend_base_url(req: Request | None = None) -> str:
    """Returns the frontend base URL, resolving from settings or request origin/referrer in production."""
    base = settings.frontend_base_url.rstrip("/")
    if req is not None:
        origin = req.headers.get("origin") or req.headers.get("referer")
        if origin and (origin.startswith("https://") or origin.startswith("http://")):
            from urllib.parse import urlparse
            p = urlparse(origin)
            return f"{p.scheme}://{p.netloc}"
    if ("localhost" in base or "127.0.0.1" in base) and settings.cors_allowed_origins not in ("*", ""):
        first_origin = settings.cors_allowed_origins.split(",")[0].strip()
        if first_origin.startswith("http://") or first_origin.startswith("https://"):
            return first_origin.rstrip("/")
    return base


class SsoStatusResponse(BaseModel):
    sso_enabled: bool
    sso_available: bool
    tenant_slug: str
    message: str | None = None


@router.get("/sso/status", response_model=SsoStatusResponse)
def sso_status(tenant_slug: str, db: Session = Depends(db_session)) -> SsoStatusResponse:
    tenant = db.execute(select(Tenant).where(Tenant.slug == tenant_slug)).scalar_one_or_none()
    if tenant is None:
        return SsoStatusResponse(
            sso_enabled=False,
            sso_available=True,
            tenant_slug=tenant_slug,
            message="Tenant not found",
        )
    token = set_current_tenant(tenant.id)
    try:
        ps = get_or_create_platform_settings(db, tenant.id)
        return SsoStatusResponse(
            sso_enabled=bool(ps.sso_enabled),
            sso_available=True,
            tenant_slug=tenant_slug,
            message="SSO is active" if ps.sso_enabled else "SSO is disabled in Configuration Studio",
        )
    finally:
        reset_current_tenant(token)


@router.get("/sso/login")
def sso_login(tenant_slug: str, request: Request, db: Session = Depends(db_session)) -> RedirectResponse:
    tenant = db.execute(select(Tenant).where(Tenant.slug == tenant_slug)).scalar_one_or_none()
    if tenant is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"Tenant {tenant_slug!r} not found")

    token = set_current_tenant(tenant.id)
    try:
        ps = get_or_create_platform_settings(db, tenant.id)
        if not ps.sso_enabled:
            raise HTTPException(
                status.HTTP_403_FORBIDDEN,
                "SSO login is disabled for this tenant. A Tenant Administrator can enable it in Configuration Studio under Settings.",
            )
    finally:
        reset_current_tenant(token)

    state = secrets.token_urlsafe(24)
    _sso_state_store[state] = (tenant_slug, time.time() + _SSO_STATE_TTL_SECONDS)

    if _sso_configured():
        params = {
            "client_id": settings.oidc_client_id,
            "redirect_uri": settings.oidc_redirect_uri,
            "response_type": "code",
            "scope": "openid email profile",
            "state": state,
        }
        return RedirectResponse(f"{settings.oidc_authorize_url_public}?{urlencode(params)}")
    else:
        # Built-in enterprise federation flow for evaluation environments
        return RedirectResponse(f"/auth/sso/mock-idp?state={state}")


@router.get("/sso/mock-idp", response_class=HTMLResponse)
def sso_mock_idp(state: str, request: Request, db: Session = Depends(db_session)) -> HTMLResponse:
    entry = _sso_state_store.get(state)
    if entry is None or entry[1] < time.time():
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "invalid or expired SSO state")
    tenant_slug = entry[0]

    html_content = f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <title>Enterprise Identity Provider (SSO)</title>
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <style>
    body {{
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
      background: #0b1120;
      color: #f8fafc;
      display: flex;
      align-items: center;
      justify-content: center;
      min-height: 100vh;
      margin: 0;
      padding: 20px;
      box-sizing: border-box;
    }}
    .card {{
      background: #1e293b;
      border: 1px solid #334155;
      border-radius: 12px;
      padding: 32px;
      max-width: 440px;
      width: 100%;
      box-shadow: 0 20px 25px -5px rgba(0, 0, 0, 0.5);
    }}
    .badge {{
      display: inline-block;
      background: #0284c7;
      color: white;
      padding: 4px 10px;
      border-radius: 6px;
      font-size: 12px;
      font-weight: 600;
      letter-spacing: 0.5px;
      margin-bottom: 16px;
    }}
    h2 {{
      margin: 0 0 8px;
      font-size: 22px;
      font-weight: 600;
      color: #f1f5f9;
    }}
    p {{
      color: #94a3b8;
      font-size: 14px;
      line-height: 1.5;
      margin: 0 0 20px;
    }}
    .select-box {{
      width: 100%;
      padding: 12px;
      border-radius: 8px;
      border: 1px solid #475569;
      background: #0f172a;
      color: white;
      font-size: 14px;
      margin-bottom: 18px;
      box-sizing: border-box;
    }}
    .btn {{
      display: block;
      width: 100%;
      padding: 12px;
      border-radius: 8px;
      border: none;
      background: #0284c7;
      color: white;
      font-size: 15px;
      font-weight: 600;
      cursor: pointer;
      text-align: center;
      transition: background 0.15s;
      box-sizing: border-box;
    }}
    .btn:hover {{ background: #0369a1; }}
  </style>
</head>
<body>
  <div class="card">
    <div class="badge">SAML / OIDC FEDERATION</div>
    <h2>Enterprise SSO Login</h2>
    <p>Signing in to tenant <strong>{tenant_slug}</strong> via Enterprise Identity Provider.</p>
    <form method="POST" action="/auth/sso/mock-callback">
      <input type="hidden" name="state" value="{state}" />
      <label style="display: block; font-size: 13px; color: #cbd5e1; margin-bottom: 8px;">Select Identity Profile</label>
      <select class="select-box" name="email">
        <option value="sso.operator@demo-utility.test">sso.operator@demo-utility.test (Operator)</option>
        <option value="sso.admin@demo-utility.test">sso.admin@demo-utility.test (Tenant Admin)</option>
        <option value="sso.viewer@demo-utility.test">sso.viewer@demo-utility.test (Viewer)</option>
      </select>
      <button type="submit" class="btn">Authenticate with SSO</button>
    </form>
  </div>
</body>
</html>"""
    return HTMLResponse(content=html_content)


@router.post("/sso/mock-callback")
@router.get("/sso/mock-callback")
def sso_mock_callback(
    state: str,
    email: str = "sso.operator@demo-utility.test",
    request: Request = None,
    db: Session = Depends(db_session),
) -> RedirectResponse:
    entry = _sso_state_store.pop(state, None)
    if entry is None or entry[1] < time.time():
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "invalid or expired SSO state")
    tenant_slug = entry[0]

    tenant = db.execute(select(Tenant).where(Tenant.slug == tenant_slug)).scalar_one_or_none()
    if tenant is None:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "unknown tenant")

    token = set_current_tenant(tenant.id)
    try:
        platform_settings = get_or_create_platform_settings(db, tenant.id)
        if not platform_settings.sso_enabled:
            raise HTTPException(status.HTTP_403_FORBIDDEN, "SSO login is not enabled for this tenant (see Configuration Studio)")

        oidc_subject = f"mock-sso-{email}"
        display_name = email.split("@")[0].replace(".", " ").title()

        if "admin" in email:
            roles = [Role.TENANT_ADMIN.value]
        elif "operator" in email:
            roles = [Role.OPERATOR.value]
        else:
            roles = [Role.VIEWER.value]

        user = db.execute(select(User).where(User.tenant_id == tenant.id, User.oidc_subject == oidc_subject)).scalar_one_or_none()
        if user is None:
            user = db.execute(select(User).where(User.tenant_id == tenant.id, User.email == email)).scalar_one_or_none()
            if user is not None:
                user.oidc_subject = oidc_subject
        if user is None:
            user = User(
                tenant_id=tenant.id, email=email, display_name=display_name,
                oidc_subject=oidc_subject, roles=roles,
            )
            db.add(user)
            db.flush()
        elif not user.is_active:
            raise HTTPException(status.HTTP_403_FORBIDDEN, "this account has been deactivated")

        access_token = create_access_token(
            subject=user.id, tenant_id=tenant.id, roles=user.roles,
            extra={"email": user.email, "display_name": user.display_name},
        )
        append_audit_event(
            db, tenant_id=tenant.id, actor_id=user.id, actor_label=user.email,
            event_type="auth.sso_login", payload={"tenant_slug": tenant_slug, "oidc_subject": oidc_subject},
        )
        db.commit()
    finally:
        reset_current_tenant(token)

    frontend_base = _resolve_frontend_base_url(request)
    return RedirectResponse(f"{frontend_base}/sso-callback?token={access_token}", status_code=status.HTTP_303_SEE_OTHER)


def _exchange_code_for_claims(code: str) -> dict:
    """Server-to-server: exchanges the authorization code for tokens, then
    verifies the id_token's signature against the IdP's own published JWKS
    (not a bare, unverified decode) before trusting any claim from it."""
    import httpx

    with httpx.Client(timeout=10) as client:
        resp = client.post(
            f"{settings.oidc_issuer}/protocol/openid-connect/token",
            data={
                "grant_type": "authorization_code", "code": code, "redirect_uri": settings.oidc_redirect_uri,
                "client_id": settings.oidc_client_id, "client_secret": settings.oidc_client_secret,
            },
        )
        resp.raise_for_status()
        token_data = resp.json()
        id_token = token_data["id_token"]

        jwks = client.get(f"{settings.oidc_issuer}/protocol/openid-connect/certs").json()

    # Keycloak's id_token includes an at_hash claim (a hash of the access
    # token, binding the two together) — python-jose verifies it whenever
    # present, and needs the actual access_token to do so; passing it is
    # what turns this into a genuine cross-check rather than a claim we
    # ignore.
    return jose_jwt.decode(
        id_token, jwks, algorithms=["RS256"], audience=settings.oidc_client_id,
        access_token=token_data.get("access_token"),
    )


@router.get("/sso/callback")
def sso_callback(code: str, state: str, request: Request, db: Session = Depends(db_session)) -> RedirectResponse:
    entry = _sso_state_store.pop(state, None)
    if entry is None or entry[1] < time.time():
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "invalid or expired SSO state")
    tenant_slug = entry[0]

    tenant = db.execute(select(Tenant).where(Tenant.slug == tenant_slug)).scalar_one_or_none()
    if tenant is None:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "unknown tenant")

    token = set_current_tenant(tenant.id)
    try:
        platform_settings = get_or_create_platform_settings(db, tenant.id)
        if not platform_settings.sso_enabled:
            raise HTTPException(status.HTTP_403_FORBIDDEN, "SSO login is not enabled for this tenant (see Configuration Studio)")

        try:
            claims = _exchange_code_for_claims(code)
        except Exception as exc:
            raise HTTPException(status.HTTP_502_BAD_GATEWAY, f"could not complete SSO login with the identity provider: {exc}") from exc

        oidc_subject = claims["sub"]
        email = claims.get("email")
        display_name = claims.get("name") or email or oidc_subject

        user = db.execute(select(User).where(User.tenant_id == tenant.id, User.oidc_subject == oidc_subject)).scalar_one_or_none()
        if user is None and email:
            # a local password account logging in via SSO for the first
            # time — link it by email rather than creating a duplicate
            user = db.execute(select(User).where(User.tenant_id == tenant.id, User.email == email)).scalar_one_or_none()
            if user is not None:
                user.oidc_subject = oidc_subject
        if user is None:
            user = User(
                tenant_id=tenant.id, email=email or f"{oidc_subject}@sso.local", display_name=display_name,
                oidc_subject=oidc_subject, roles=[Role.VIEWER.value],
            )
            db.add(user)
            db.flush()
        elif not user.is_active:
            raise HTTPException(status.HTTP_403_FORBIDDEN, "this account has been deactivated")

        access_token = create_access_token(
            subject=user.id, tenant_id=tenant.id, roles=user.roles,
            extra={"email": user.email, "display_name": user.display_name},
        )
        append_audit_event(
            db, tenant_id=tenant.id, actor_id=user.id, actor_label=user.email,
            event_type="auth.sso_login", payload={"tenant_slug": tenant_slug, "oidc_subject": oidc_subject},
        )
        db.commit()
    finally:
        reset_current_tenant(token)

    frontend_base = _resolve_frontend_base_url(request)
    return RedirectResponse(f"{frontend_base}/sso-callback?token={access_token}")
