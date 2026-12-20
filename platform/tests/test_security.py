"""RBAC: PLATFORM_ADMIN is a true superuser (every permission that exists
anywhere, not just its own five), by explicit request — every other role
only gets what its own PERMISSIONS entry lists."""

import pytest
from reo_common.security import _ALL_PERMISSIONS, AuthContext, PERMISSIONS, Role


def _ctx(*roles: str) -> AuthContext:
    return AuthContext(user_id="u1", tenant_id="t1", roles=list(roles), email="test@example.com")


def test_platform_admin_has_every_declared_permission():
    ctx = _ctx(Role.PLATFORM_ADMIN.value)
    assert ctx.permissions == set(_ALL_PERMISSIONS)
    assert len(_ALL_PERMISSIONS) > len(PERMISSIONS[Role.PLATFORM_ADMIN])


def test_platform_admin_passes_a_permission_check_its_own_role_never_declared():
    # approve:assigned belongs to OPERATOR/SENIOR_OPERATOR only — not listed
    # under PLATFORM_ADMIN in PERMISSIONS, but the superuser override must
    # still grant it.
    assert "approve:assigned" not in PERMISSIONS[Role.PLATFORM_ADMIN]
    ctx = _ctx(Role.PLATFORM_ADMIN.value)
    assert ctx.has_permission("approve:assigned")


def test_platform_admin_stays_superuser_even_combined_with_other_roles():
    ctx = _ctx(Role.PLATFORM_ADMIN.value, Role.VIEWER.value)
    assert ctx.permissions == set(_ALL_PERMISSIONS)


def test_non_platform_admin_roles_are_unaffected():
    ctx = _ctx(Role.VIEWER.value)
    assert ctx.permissions == PERMISSIONS[Role.VIEWER]
    assert not ctx.has_permission("manage:tenants")


def test_a_new_permission_added_to_any_role_is_automatically_covered():
    # _ALL_PERMISSIONS is derived from PERMISSIONS at import time, not a
    # separately maintained list — this is the property that makes it
    # actually stay in sync as the permission surface grows.
    assert _ALL_PERMISSIONS == frozenset(p for perms in PERMISSIONS.values() for p in perms)


def test_platform_admin_string_variants_with_spaces_and_casing():
    # Ensures "platform admin" (with space, casing, hyphen) is recognized as full superuser
    variants = ["platform admin", "Platform Admin", "PLATFORM_ADMIN", "platform_admin", "platform-admin", "superuser"]
    for variant in variants:
        ctx = _ctx(variant)
        assert ctx.is_platform_admin, f"Variant '{variant}' must be recognized as platform admin"
        assert ctx.permissions == set(_ALL_PERMISSIONS)
        assert ctx.has_permission("custom:super_power")
        assert ctx.has_permission("manage:policies")
        assert ctx.has_role("any_role_name")
        ctx.require("custom:super_power")


def test_platform_admin_has_universal_wildcard_permission():
    ctx = _ctx("platform admin")
    assert ctx.has_permission("anything_at_all:super_power")
    assert ctx.has_permission("custom:unlisted_feature")
    assert ctx.has_role("arbitrary_role")
    ctx.require("unlisted:permission")


def test_non_platform_admin_roles_strictly_bounded():
    import pytest

    for role_enum in (
        Role.VIEWER,
        Role.OPERATOR,
        Role.SENIOR_OPERATOR,
        Role.PORTFOLIO_MANAGER,
        Role.OT_ADMIN,
        Role.MODEL_ADMIN,
        Role.TENANT_ADMIN,
        Role.AUDITOR_DPO,
    ):
        ctx = _ctx(role_enum.value)
        assert not ctx.is_platform_admin
        assert ctx.permissions == PERMISSIONS[role_enum]
        assert not ctx.has_permission("unlisted:wildcard_power")
        with pytest.raises(PermissionError):
            ctx.require("unlisted:wildcard_power")
        assert ctx.has_role(role_enum.value)
        assert not ctx.has_role("non_existent_role")


@pytest.mark.anyio
async def test_deps_guards_allow_platform_admin_and_constrain_others():
    from app.deps import require_permission, require_role
    from fastapi import HTTPException

    pa_ctx = _ctx("platform admin")
    viewer_ctx = _ctx(Role.VIEWER.value)

    # 1. require_permission guard
    dep_perm = require_permission("manage:policies")
    # platform admin passes
    passed_ctx = await dep_perm(ctx=pa_ctx)
    assert passed_ctx.is_platform_admin

    # viewer fails
    with pytest.raises(HTTPException) as exc:
        await dep_perm(ctx=viewer_ctx)
    assert exc.value.status_code == 403

    # 2. require_role guard
    dep_role = require_role("tenant_admin", "senior_operator")
    # platform admin passes
    passed_role_ctx = await dep_role(ctx=pa_ctx)
    assert passed_role_ctx.is_platform_admin

    # viewer fails
    with pytest.raises(HTTPException) as exc:
        await dep_role(ctx=viewer_ctx)
    assert exc.value.status_code == 403


def test_admin_user_role_assignment_permissions():
    from unittest.mock import MagicMock
    from app.routers.admin import UserCreateRequest, create_user
    from fastapi import HTTPException

    mock_db = MagicMock()
    mock_db.execute.return_value.scalar_one_or_none.return_value = None  # no existing user

    def fake_add(u):
        u.id = "u-new-123"
        u.is_active = True

    mock_db.add.side_effect = fake_add

    pa_ctx = _ctx("platform admin")
    ta_ctx = _ctx(Role.TENANT_ADMIN.value)

    # 1. Tenant admin tries to assign platform_admin role -> rejected 400
    req = UserCreateRequest(
        email="newuser@example.com",
        display_name="New User",
        password="Password123!",
        roles=[Role.PLATFORM_ADMIN.value],
    )
    with pytest.raises(HTTPException) as exc:
        create_user(body=req, ctx=ta_ctx, db=mock_db)
    assert exc.value.status_code == 400
    assert "invalid roles" in exc.value.detail

    # 2. Platform admin assigns platform_admin role -> allowed and succeeds
    created = create_user(body=req, ctx=pa_ctx, db=mock_db)
    assert Role.PLATFORM_ADMIN.value in created.roles
