"""Unit tests for Signal Explanation & AI Chat Assistant router."""

from datetime import datetime, timezone
from pathlib import Path
import sys
from unittest.mock import MagicMock
import pytest
from pydantic import BaseModel

sys.path.insert(0, str(Path(__file__).parent.parent / "backend"))

from app.routers.chat import (
    CHAT_SYSTEM_PROMPT,
    ChatMessage,
    ChatQueryRequest,
    ChatQueryResponse,
    SignalContextItem,
    SignalExplanationResult,
    _build_deterministic_explanation,
    query_signal_chat,
)
from models.canonical import Action, Asset, Decision, ScenarioRun, Signal
from reo_common.model_gateway import MockModelGateway
from reo_common.security import AuthContext


def test_signal_explanation_result_schema():
    """Verify that SignalExplanationResult validates and holds all 4 pillars."""
    res = SignalExplanationResult(
        reply="Battery BESS-01 was discharged at 200kW.",
        signal_summary="Signal SET_POWER 200kW for BESS-01 in ACKNOWLEDGED state.",
        key_reasons=["Peak tariff spike at 14:00", "Battery SoC at 85%"],
        governed_action="Governed battery_discharge (Risk: LOW, Approved)",
        expected_outcome="Projected savings of $54.20; SoC reduced by 15%",
        binding_constraints=["inverter_max_kw", "soc_min_reserve"],
        suggested_followups=["Why wasn't solar curtailed instead?"],
    )
    assert res.signal_summary.startswith("Signal SET_POWER")
    assert len(res.key_reasons) == 2
    assert "inverter_max_kw" in res.binding_constraints


def test_build_deterministic_explanation_empty():
    """When no signal or decision is selected, should return clear guiding message."""
    from app.routers.chat import SystemReadiness
    readiness = SystemReadiness(
        operating_state="idle",
        active_connectors=0,
        has_data_source=False,
        asset_count=0,
        autonomy_mode="APPROVAL_REQUIRED",
        pending_approvals=0,
        e_stop_active=False,
    )
    result, _ = _build_deterministic_explanation(
        message="Hello",
        signal=None,
        action=None,
        asset=None,
        decision=None,
        scenarios=[],
        readiness=readiness,
    )
    assert "Renewable Energy Orchestrator Assistant" in result.reply
    assert result.signal_summary == "No signal or decision cycle selected."
    assert len(result.suggested_followups) > 0


def test_build_deterministic_explanation_with_entities():
    """When entities are provided, should synthesize a rich explanation covering all 4 pillars."""
    from app.routers.chat import SystemReadiness
    now = datetime.now(timezone.utc)
    asset = MagicMock(spec=Asset)
    asset.id = "asset-1"
    asset.name = "BESS-Unit-01"
    asset.asset_type = "battery"

    signal = MagicMock(spec=Signal)
    signal.id = "sig-123"
    signal.command_type = "SET_POWER"
    signal.setpoint_value = 250.0
    signal.unit = "kW"
    signal.state = "acknowledged"
    signal.target_asset_id = "asset-1"
    signal.correlation_id = "cyc-456"

    action = MagicMock(spec=Action)
    action.id = "act-789"
    action.action_type = "battery_discharge"
    action.quantity = 250.0
    action.unit = "kW"
    action.risk_level = "low"
    action.requires_approval = False
    action.reason = "Peak tariff period optimization"
    action.expected_outcome = {"cost_delta": -45.5, "soc_delta_pct": -12}

    decision = MagicMock(spec=Decision)
    decision.id = "dec-001"
    decision.decision_cycle_id = "cyc-456"
    decision.autonomy_mode = "AUTONOMOUS_BOUNDED"
    decision.status = "DISPATCHED"
    decision.binding_constraints = ["inverter_thermal_limit", "min_soc_20pct"]
    decision.reasoning = {
        "reason": "Discharge battery to meet on-site demand during $0.28/kWh tariff window.",
        "situation": "Solar output declining from 180kW to 40kW; grid price surging.",
    }
    decision.plan = {"financial_delta": -45.5, "carbon_saved_kg": 18.2}

    scenario = MagicMock(spec=ScenarioRun)
    scenario.scenario_name = "PRICE_SPIKE"
    scenario.solver_status = "OPTIMAL"
    scenario.delta_vs_baseline = -12.0

    readiness = SystemReadiness(
        operating_state="running",
        active_connectors=2,
        has_data_source=True,
        asset_count=4,
        autonomy_mode="AUTONOMOUS_BOUNDED",
        pending_approvals=0,
        e_stop_active=False,
    )

    result, _ = _build_deterministic_explanation(
        message="Why did BESS-Unit-01 discharge 250kW?",
        signal=signal,
        action=action,
        asset=asset,
        decision=decision,
        scenarios=[scenario],
        readiness=readiness,
    )

    # 1. Signal generated
    assert "BESS-Unit-01" in result.signal_summary
    assert "250.0 kW" in result.signal_summary

    # 2. Reason behind signal
    assert any("Discharge battery" in r for r in result.key_reasons)
    assert "inverter_thermal_limit" in result.binding_constraints

    # 3. Governed action
    assert "battery_discharge" in result.governed_action
    assert "LOW" in result.governed_action

    # 4. Expected outcome
    assert "Financial impact" in result.expected_outcome or "cost_delta" in result.expected_outcome
    assert "PRICE_SPIKE" in result.expected_outcome


def test_mock_model_gateway_completes_signal_explanation():
    """Verify that MockModelGateway can fulfill SignalExplanationResult schema."""
    gateway = MockModelGateway()
    result, record = gateway.complete_structured(
        agent="signal_chat_assistant",
        tenant_id="tenant-test",
        correlation_id="cyc-test",
        system_prompt=CHAT_SYSTEM_PROMPT,
        user_content="Operator asks: Why was signal SIG-1 dispatched?",
        response_model=SignalExplanationResult,
    )
    assert isinstance(result, SignalExplanationResult)
    assert record.schema_valid is True
    assert record.provider == "mock"


def test_check_operational_intent_detection():
    """Verify intent scanner detects start, stop, and emergency commands."""
    from app.routers.chat import _check_operational_intent, SystemReadiness

    readiness_ready = SystemReadiness(
        operating_state="idle",
        active_connectors=2,
        has_data_source=True,
        asset_count=4,
        autonomy_mode="APPROVAL_REQUIRED",
        pending_approvals=0,
        e_stop_active=False,
    )

    readiness_blocked = SystemReadiness(
        operating_state="idle",
        active_connectors=0,
        has_data_source=False,
        asset_count=4,
        autonomy_mode="APPROVAL_REQUIRED",
        pending_approvals=0,
        e_stop_active=False,
    )

    # Start intent when connectors exist
    proposal = _check_operational_intent("Please start optimizer now", readiness_ready, "t-1")
    assert proposal is not None
    assert proposal.action_type == "START_OPERATIONS"
    assert proposal.status == "ready"

    # Start intent when connectors missing -> blocked
    proposal_blocked = _check_operational_intent("start", readiness_blocked, "t-1")
    assert proposal_blocked is not None
    assert proposal_blocked.action_type == "START_OPERATIONS"
    assert proposal_blocked.status == "blocked"
    assert "Connector Studio" in (proposal_blocked.block_reason or "")

    # Stop intent
    proposal_stop = _check_operational_intent("halt operations", readiness_ready, "t-1")
    assert proposal_stop is not None
    assert proposal_stop.action_type == "STOP_OPERATIONS"

    # E-Stop intent
    proposal_estop = _check_operational_intent("emergency stop the platform!", readiness_ready, "t-1")
    assert proposal_estop is not None
    assert proposal_estop.action_type == "EMERGENCY_STOP"


def test_diagnose_system_readiness_and_guidance():
    """Verify guidance engine detects blockers and prescribes the exact next step."""
    from app.routers.chat import _build_deterministic_explanation, SystemReadiness, GuidedStep

    # Case 1: Missing data connection
    readiness_no_data = SystemReadiness(
        operating_state="idle",
        active_connectors=0,
        has_data_source=False,
        asset_count=3,
        autonomy_mode="APPROVAL_REQUIRED",
        pending_approvals=0,
        e_stop_active=False,
        next_step=GuidedStep(
            title="Setup Telemetry Data Connection",
            issue="No active data ingestion connector.",
            action_required="Open Connector Studio and add connector.",
            target_route="/connectors",
            target_label="Open Connector Studio →",
            category="DATA_INGESTION",
        ),
    )

    res, step = _build_deterministic_explanation(
        message="What should I do next?",
        signal=None,
        action=None,
        asset=None,
        decision=None,
        scenarios=[],
        readiness=readiness_no_data,
        proposal=None,
    )
    assert step is not None
    assert step.category == "DATA_INGESTION"
    assert step.target_route == "/connectors"
    assert "Setup Telemetry Data Connection" in res.reply

    # Case 2: Why are signals not dispatching under APPROVAL_REQUIRED
    readiness_approvals = SystemReadiness(
        operating_state="running",
        active_connectors=2,
        has_data_source=True,
        asset_count=5,
        autonomy_mode="APPROVAL_REQUIRED",
        pending_approvals=3,
        e_stop_active=False,
        next_step=GuidedStep(
            title="Review 3 Pending Approvals",
            issue="Action tickets awaiting approval.",
            action_required="Open Approval Inbox to authorize signal dispatch.",
            target_route="/approvals",
            target_label="Open Approval Inbox →",
            category="APPROVAL_GATE",
        ),
    )

    res_why, step_why = _build_deterministic_explanation(
        message="why are signals not dispatching?",
        signal=None,
        action=None,
        asset=None,
        decision=None,
        scenarios=[],
        readiness=readiness_approvals,
        proposal=None,
    )
    assert "3 action tickets" in res_why.reply
    assert "/approvals" in res_why.reply



def test_execute_chat_action_stop_and_permissions():
    """Verify executing chat action requires proper authorization and updates tenant."""
    from app.routers.chat import ExecuteActionRequest, execute_chat_action
    from models.canonical import Tenant
    from fastapi import HTTPException

    db = MagicMock()
    tenant = MagicMock(spec=Tenant)
    tenant.id = "t-1"
    tenant.operating_state = "running"
    db.get.return_value = tenant

    ctx = MagicMock(spec=AuthContext)
    ctx.tenant_id = "t-1"
    ctx.user_id = "u-1"
    ctx.email = "operator@reo.internal"
    ctx.has_permission.return_value = True

    # Execute Stop
    req = ExecuteActionRequest(action_type="STOP_OPERATIONS")
    resp = execute_chat_action(req, ctx, db)
    assert resp.success is True
    assert resp.operating_state == "idle"
    assert tenant.operating_state == "idle"
    db.commit.assert_called_once()


def test_operational_intent_and_execute_role_checks():
    """Verify role-aware guidance when an unauthorized user attempts operational control."""
    from app.routers.chat import _check_operational_intent, ExecuteActionRequest, execute_chat_action, SystemReadiness
    from models.canonical import Tenant
    from fastapi import HTTPException

    readiness = SystemReadiness(
        operating_state="idle",
        active_connectors=2,
        has_data_source=True,
        asset_count=4,
        autonomy_mode="APPROVAL_REQUIRED",
        pending_approvals=0,
        e_stop_active=False,
    )

    ctx_unauth = MagicMock(spec=AuthContext)
    ctx_unauth.tenant_id = "t-1"
    ctx_unauth.roles = ["viewer"]
    ctx_unauth.has_permission.return_value = False

    # 1. Proactive intent check detects role deficiency
    proposal = _check_operational_intent("start optimizer", readiness, "t-1", ctx=ctx_unauth)
    assert proposal is not None
    assert proposal.status == "blocked"
    assert "viewer" in proposal.description
    assert "manage:policies" in (proposal.block_reason or "")

    # 2. Execution endpoint blocks unauthorized role with clear guidance
    db = MagicMock()
    tenant = MagicMock(spec=Tenant)
    tenant.id = "t-1"
    db.get.return_value = tenant

    req = ExecuteActionRequest(action_type="START_OPERATIONS")
    with pytest.raises(HTTPException) as exc_info:
        execute_chat_action(req, ctx_unauth, db)
    assert exc_info.value.status_code == 403
    assert "viewer" in exc_info.value.detail
    assert "manage:policies" in exc_info.value.detail


