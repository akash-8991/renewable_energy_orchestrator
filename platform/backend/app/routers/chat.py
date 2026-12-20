from __future__ import annotations

from datetime import datetime, timezone
import json
import logging
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, status
from models.canonical import Action, Approval, Asset, AutonomyPolicy, Connector, Decision, DocumentIntake, ScenarioRun, Signal, Tenant
from output.audit import append_audit_event
from pydantic import BaseModel, Field
from reo_common.config import get_settings
from reo_common.model_gateway import GatewayError, get_model_gateway, wrap_untrusted
from reo_common.security import AuthContext
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ..deps import db_session, require_permission

logger = logging.getLogger("reo.chat")
settings = get_settings()

router = APIRouter(prefix="/chat", tags=["chat"])

DATA_INGESTION_CONNECTOR_KINDS = ("database", "data_table")


class SignalContextItem(BaseModel):
    id: str
    target_asset_id: str
    asset_name: str | None = None
    asset_type: str | None = None
    command_type: str
    setpoint_value: float
    unit: str
    state: str
    decision_id: str | None = None
    decision_cycle_id: str | None = None
    created_at: str
    updated_at: str


class ChatMessage(BaseModel):
    role: str  # "user" | "assistant"
    content: str


class GuidedStep(BaseModel):
    title: str
    issue: str
    action_required: str
    target_route: str
    target_label: str
    category: str  # "DATA_INGESTION" | "ASSET_REGISTRATION" | "OPTIMIZER_CONTROL" | "APPROVAL_GATE" | "POLICY_CONFIG" | "ESTOP_INTERLOCK"
    suggested_prompts: list[str] = Field(default_factory=list)


class SystemReadiness(BaseModel):
    operating_state: str  # "running" | "idle"
    active_connectors: int
    has_data_source: bool
    asset_count: int
    autonomy_mode: str
    pending_approvals: int
    e_stop_active: bool
    next_step: GuidedStep | None = None


class ActionProposal(BaseModel):
    action_type: str  # "START_OPERATIONS" | "STOP_OPERATIONS" | "EMERGENCY_STOP" | "APPROVE_ACTION"
    title: str
    description: str
    payload: dict[str, Any] = Field(default_factory=dict)
    status: str = "pending"  # "pending" | "ready" | "blocked"
    block_reason: str | None = None


class ChatQueryRequest(BaseModel):
    message: str
    signal_id: str | None = None
    decision_id: str | None = None
    history: list[ChatMessage] = Field(default_factory=list)


class SignalExplanationResult(BaseModel):
    reply: str = Field(description="Direct, clear, operator-facing markdown answer addressing the user query based strictly on evidence.")
    signal_summary: str = Field(description="One concise summary sentence of the generated signal (asset, command, setpoint, state).")
    key_reasons: list[str] = Field(default_factory=list, description="Key factors and constraints driving this signal.")
    governed_action: str = Field(description="Summary of the governed action taken (action type, quantity, risk tier, governance status).")
    expected_outcome: str = Field(description="Expected outcome on costs, battery SoC, carbon, and grid stability.")
    binding_constraints: list[str] = Field(default_factory=list, description="Binding constraints active during this decision.")
    suggested_followups: list[str] = Field(default_factory=list, description="2 to 3 insightful follow-up questions for the operator.")


class ChatQueryResponse(BaseModel):
    reply: str
    signal_summary: str
    key_reasons: list[str]
    governed_action: str
    expected_outcome: str
    binding_constraints: list[str]
    suggested_followups: list[str]
    signal_context: dict[str, Any] | None = None
    action_context: dict[str, Any] | None = None
    decision_context: dict[str, Any] | None = None
    action_proposal: ActionProposal | None = None
    guided_step: GuidedStep | None = None
    system_readiness: SystemReadiness | None = None


class ExecuteActionRequest(BaseModel):
    action_type: str
    payload: dict[str, Any] = Field(default_factory=dict)


class ExecuteActionResponse(BaseModel):
    success: bool
    action_type: str
    message: str
    operating_state: str
    audit_recorded: bool
    data: dict[str, Any] = Field(default_factory=dict)


CHAT_SYSTEM_PROMPT = """You are the Renewable Energy Orchestrator AI Assistant.
Your mission is to guide control-room operators, explain dispatch signals, governor actions, decision rationale, and projected outcomes, and provide proactive guidance when prerequisites or next steps are needed.

You operate under these strict rules:
1. Ground all answers STRICTLY in the provided evidence bundle (Signal, Action, Decision Reasoning, Plan, Constraints, and Scenarios).
2. Never invent causal stories or unverified facts. If data is absent, state clearly that it is not present in the ledger.
3. Be concise, structured, and informative. Highlight:
   - The signal generated (asset, command, setpoint value, unit, state)
   - The reason behind the signal (agent findings, tariff price, solar/wind forecast, binding constraints)
   - The governed action (action type, quantity, risk level, approvals)
   - The expected outcome (cost savings, battery SoC impact, carbon reduction, scenario resilience)
4. When an action cannot proceed (e.g. optimizer cannot start because no data connector is configured), explicitly guide the user to the correct architectural next step (e.g. open Connector Studio at /connectors).
5. You are an explanatory assistant only. You cannot change setpoints or issue commands directly."""


def _diagnose_system_readiness(db: Session, tenant_id: str) -> SystemReadiness:
    """Evaluate full platform pipeline readiness from ingestion through execution."""
    tenant = db.get(Tenant, tenant_id)
    op_state = tenant.operating_state if tenant else "idle"

    # 1. Connectors
    active_connectors = (
        db.execute(
            select(func.count()).select_from(Connector).where(
                Connector.tenant_id == tenant_id,
                Connector.status == "active",
                Connector.kind.in_(DATA_INGESTION_CONNECTOR_KINDS),
            )
        ).scalar_one()
        if tenant
        else 0
    )

    # 2. Assets
    asset_count = (
        db.execute(
            select(func.count()).select_from(Asset).where(Asset.tenant_id == tenant_id)
        ).scalar_one()
        if tenant
        else 0
    )

    # 3. Autonomy policy
    policy = (
        db.execute(
            select(AutonomyPolicy)
            .where(AutonomyPolicy.tenant_id == tenant_id, AutonomyPolicy.scope == "portfolio")
            .order_by(AutonomyPolicy.created_at.desc())
        )
        .scalars()
        .first()
    )
    autonomy_mode = policy.mode if policy else "APPROVAL_REQUIRED"

    # 4. Pending approvals
    pending_approvals = (
        db.execute(
            select(func.count()).select_from(Approval).where(
                Approval.tenant_id == tenant_id, Approval.outcome == "pending"
            )
        ).scalar_one()
        if tenant
        else 0
    )

    # 5. E-stop
    e_stop_active = False
    try:
        import redis as redis_lib

        r = redis_lib.from_url(settings.redis_url, decode_responses=True)
        e_stop_active = bool(r.get(f"reo:estop:{tenant_id}"))
    except Exception:
        pass

    # Determine highest-priority Guided Next Step in the architectural pipeline:
    next_step: GuidedStep | None = None

    if e_stop_active:
        next_step = GuidedStep(
            title="Disarm Emergency Stop",
            issue="Emergency Stop is currently active. All physical command dispatches are locked.",
            action_required="Inspect site safety conditions and issue an E-Stop Reset command to resume dispatch.",
            target_route="/chat",
            target_label="Reset Emergency Stop",
            category="ESTOP_INTERLOCK",
            suggested_prompts=["Reset emergency stop", "Why was E-Stop triggered?"],
        )
    elif active_connectors == 0:
        next_step = GuidedStep(
            title="Setup Telemetry Data Connection",
            issue="No active data ingestion connector (database or data_table). The optimizer cannot model digital twin state without data.",
            action_required="Open Connector Studio, create a new connector (Cloud SQL / PostgreSQL or BigQuery Data Table), and click Activate.",
            target_route="/connectors",
            target_label="Open Connector Studio →",
            category="DATA_INGESTION",
            suggested_prompts=[
                "How do I setup a data connector?",
                "What data sources are supported?",
                "Can I ingest CSV data?",
            ],
        )
    elif asset_count == 0:
        next_step = GuidedStep(
            title="Register Grid Assets",
            issue="No generation, storage, or load assets are registered in your portfolio.",
            action_required="Open Portfolio Operations to add solar arrays, wind generators, and battery storage.",
            target_route="/portfolio",
            target_label="Open Portfolio Operations →",
            category="ASSET_REGISTRATION",
            suggested_prompts=[
                "How do I register assets?",
                "What asset types does the platform support?",
            ],
        )
    elif op_state == "idle":
        next_step = GuidedStep(
            title="Start Optimizer Engine",
            issue=f"Data source connected ({active_connectors} active), but the optimizer is currently IDLE.",
            action_required="Start the optimizer to begin automated 2-minute decision cycles.",
            target_route="/chat",
            target_label="Start Optimizer Now",
            category="OPTIMIZER_CONTROL",
            suggested_prompts=["Start optimizer", "What is the decision cycle frequency?"],
        )
    elif pending_approvals > 0:
        next_step = GuidedStep(
            title=f"Review {pending_approvals} Pending Approvals",
            issue=f"There are {pending_approvals} action tickets awaiting human approval under {autonomy_mode} mode.",
            action_required="Open Approval Inbox to review risk scores and authorize signal dispatch.",
            target_route="/approvals",
            target_label="Open Approval Inbox →",
            category="APPROVAL_GATE",
            suggested_prompts=[
                "What approvals are pending?",
                "Why do actions need approval?",
            ],
        )

    return SystemReadiness(
        operating_state=op_state,
        active_connectors=active_connectors,
        has_data_source=(active_connectors > 0),
        asset_count=asset_count,
        autonomy_mode=autonomy_mode,
        pending_approvals=pending_approvals,
        e_stop_active=e_stop_active,
        next_step=next_step,
    )


@router.get("/readiness", response_model=SystemReadiness)
def get_system_readiness(
    ctx: AuthContext = Depends(require_permission("read:decisions")),
    db: Session = Depends(db_session),
) -> SystemReadiness:
    return _diagnose_system_readiness(db, ctx.tenant_id)


@router.get("/signals-context", response_model=list[SignalContextItem])
def list_signals_for_chat(
    limit: int = Query(30, le=100),
    ctx: AuthContext = Depends(require_permission("read:decisions")),
    db: Session = Depends(db_session),
) -> list[SignalContextItem]:
    stmt = (
        select(Signal, Asset, Action, Decision)
        .outerjoin(Asset, Signal.target_asset_id == Asset.id)
        .outerjoin(Action, Signal.action_id == Action.id)
        .outerjoin(Decision, Action.decision_id == Decision.id)
        .order_by(Signal.created_at.desc())
        .limit(limit)
    )
    rows = db.execute(stmt).all()
    results: list[SignalContextItem] = []
    for signal, asset, action, decision in rows:
        results.append(
            SignalContextItem(
                id=signal.id,
                target_asset_id=signal.target_asset_id,
                asset_name=asset.name if asset else None,
                asset_type=asset.asset_type if asset else None,
                command_type=signal.command_type,
                setpoint_value=signal.setpoint_value,
                unit=signal.unit,
                state=signal.state,
                decision_id=decision.id if decision else (action.decision_id if action else None),
                decision_cycle_id=decision.decision_cycle_id if decision else None,
                created_at=signal.created_at.isoformat() if signal.created_at else "",
                updated_at=signal.updated_at.isoformat() if signal.updated_at else "",
            )
        )
    return results


def _check_operational_intent(message: str, readiness: SystemReadiness, tenant_id: str, ctx: AuthContext | None = None) -> ActionProposal | None:
    """Scan query for explicit operator control commands (Start, Stop, E-Stop)."""
    msg = message.lower().strip()

    # 1. Start Operations (matches "start", "start optimizer", "run", "begin")
    if any(k in msg for k in ("start optimizer", "start platform", "run operations", "start operations", "enable optimizer", "run optimizer")) or msg in ("start", "run"):
        if ctx and not ctx.has_permission("manage:policies"):
            roles_str = ", ".join(ctx.roles) if ctx.roles else "viewer"
            return ActionProposal(
                action_type="START_OPERATIONS",
                title="Start Optimizer Engine",
                description=f"Action unauthorized: Your account has role(s) '{roles_str}'.",
                status="blocked",
                block_reason=f"Starting the optimizer requires 'manage:policies' permission (tenant_admin or policy_manager role).",
            )
        if not readiness.has_data_source:
            return ActionProposal(
                action_type="START_OPERATIONS",
                title="Start Optimizer Engine",
                description="Cannot start optimizer: No active data source connection detected.",
                status="blocked",
                block_reason="The platform requires at least 1 active database or data_table connector in Connector Studio.",
            )
        if readiness.e_stop_active:
            return ActionProposal(
                action_type="START_OPERATIONS",
                title="Start Optimizer Engine",
                description="Cannot start optimizer: Emergency Stop is currently active.",
                status="blocked",
                block_reason="Safety interlocks engaged. Clear Emergency Stop before resuming operations.",
            )
        return ActionProposal(
            action_type="START_OPERATIONS",
            title="Start Optimizer Engine",
            description=f"Begin automated decision cycles (~every 2m) using {readiness.active_connectors} active data connector(s).",
            status="ready",
            payload={"tenant_id": tenant_id},
        )

    # 2. Stop Operations
    if any(k in msg for k in ("stop optimizer", "stop platform", "halt operations", "pause platform", "disable optimizer")) or msg in ("stop", "halt"):
        return ActionProposal(
            action_type="STOP_OPERATIONS",
            title="Stop Optimizer Engine",
            description="Pause decision cycles and transition platform operating state to IDLE.",
            status="ready",
            payload={"tenant_id": tenant_id},
        )

    # 3. Emergency Stop (E-Stop)
    if any(k in msg for k in ("e-stop", "estop", "emergency stop", "kill switch", "freeze dispatch", "freeze platform")):
        return ActionProposal(
            action_type="EMERGENCY_STOP",
            title="EMERGENCY STOP (E-STOP)",
            description="Immediately halt all physical signal dispatches and lock execution safety interlocks across all assets.",
            status="ready",
            payload={"active": True, "reason": "Operator chat emergency command"},
        )

    return None


def _build_deterministic_explanation(
    message: str,
    signal: Signal | None,
    action: Action | None,
    asset: Asset | None,
    decision: Decision | None,
    scenarios: list[ScenarioRun],
    readiness: SystemReadiness,
    proposal: ActionProposal | None = None,
) -> tuple[SignalExplanationResult, GuidedStep | None]:
    """Deterministic, high-fidelity explanation with architectural next-step guidance."""
    msg = message.lower().strip()
    active_guided_step = readiness.next_step

    # 1. Handling Operational Proposal
    if proposal:
        if proposal.status == "blocked":
            reply_md = (
                f"### 🛑 Action Blocked: {proposal.title}\n\n"
                f"{proposal.description}\n\n"
                f"**Why this is blocked**: {proposal.block_reason}\n\n"
                f"#### Guided Next Step:\n"
                f"To start the optimizer, you must first establish data ingestion. "
                f"Navigate to **[Connector Studio](/connectors)** to configure and activate a `Database` (Cloud SQL / Postgres) "
                f"or `Data Table` connector. Once active, return here to start the decision engine."
            )
            return (
                SignalExplanationResult(
                    reply=reply_md,
                    signal_summary=f"Operational command blocked: {proposal.title}",
                    key_reasons=[proposal.block_reason or "Prerequisites not met"],
                    governed_action=f"System operation ticket: {proposal.action_type} (Blocked)",
                    expected_outcome="Platform remains in current state until data source is connected.",
                    binding_constraints=["Platform Ingestion & Safety Gatekeeper Policy"],
                    suggested_followups=[
                        "How do I setup a data connector?",
                        "What connector types are supported?",
                        "Can I ingest CSV data?",
                    ],
                ),
                active_guided_step,
            )
        else:
            reply_md = (
                f"### ⚡ Operational Command Ready: {proposal.title}\n\n"
                f"{proposal.description}\n\n"
                "To execute this command, click **Confirm & Execute** below or issue explicit authorization."
            )
            return (
                SignalExplanationResult(
                    reply=reply_md,
                    signal_summary=f"Operational command prepared: {proposal.title}",
                    key_reasons=[proposal.description],
                    governed_action=f"System operation ticket: {proposal.action_type}",
                    expected_outcome=f"Platform transition to {'RUNNING' if proposal.action_type == 'START_OPERATIONS' else 'IDLE/SAFE'}",
                    binding_constraints=["Platform Security & Gatekeeper Policy"],
                    suggested_followups=["What connectors are currently active?", "What is the current operating state?"],
                ),
                None,
            )

    # 2. Handling Guidance / Help / Next Steps
    if any(k in msg for k in ("what should i do", "what next", "next step", "how to start", "guide", "help", "workflow", "status")):
        if active_guided_step:
            reply_md = (
                f"### 🧭 Architectural Guidance: Next Recommended Action\n\n"
                f"Based on current platform readiness, here is your required next step:\n\n"
                f"**1. Action Required**: **{active_guided_step.title}**\n"
                f"- **Condition**: {active_guided_step.issue}\n"
                f"- **Step**: {active_guided_step.action_required}\n"
                f"- **Destination**: [{active_guided_step.target_label}]({active_guided_step.target_route})\n\n"
                f"#### Platform Readiness Summary:\n"
                f"- **Operating State**: `{readiness.operating_state.upper()}`\n"
                f"- **Active Data Connectors**: `{readiness.active_connectors}` ({'OK' if readiness.has_data_source else 'MISSING'})\n"
                f"- **Registered Assets**: `{readiness.asset_count}`\n"
                f"- **Autonomy Policy**: `{readiness.autonomy_mode}`\n"
                f"- **Pending Approvals**: `{readiness.pending_approvals}`"
            )
            return (
                SignalExplanationResult(
                    reply=reply_md,
                    signal_summary=f"Next recommended step: {active_guided_step.title}",
                    key_reasons=[active_guided_step.issue],
                    governed_action=f"Guidance Step: {active_guided_step.category}",
                    expected_outcome=f"Progress platform pipeline towards autonomous optimization.",
                    binding_constraints=["Pipeline Progression Policy"],
                    suggested_followups=active_guided_step.suggested_prompts or ["What connectors are active?", "How to start optimizer?"],
                ),
                active_guided_step,
            )

    # 3. Handling Why Signals Not Dispatching
    if ("why" in msg or "how come" in msg or "not" in msg) and any(w in msg for w in ("dispatch", "pending", "no signal", "no action", "stuck", "held")):
        reasons_list = []
        if readiness.operating_state == "idle":
            reasons_list.append("The optimizer is currently **IDLE** (stopped). It must be started to run decision cycles.")
        if not readiness.has_data_source:
            reasons_list.append("No active data connector is connected. Start is gated on data ingestion.")
        if readiness.autonomy_mode == "OBSERVE":
            reasons_list.append("Autonomy policy is in **OBSERVE** mode. The platform monitors only and deliberately does not dispatch commands.")
        elif readiness.autonomy_mode == "APPROVAL_REQUIRED" and readiness.pending_approvals > 0:
            reasons_list.append(f"There are **{readiness.pending_approvals} action tickets** waiting for human approval in the **[Approval Inbox](/approvals)**.")

        if reasons_list:
            reply_md = (
                "### ℹ️ Why Signals Are Not Dispatching\n\n"
                + "\n".join(f"- {r}" for r in reasons_list)
                + "\n\n**Next Step**: "
                + (active_guided_step.action_required if active_guided_step else "Check Approval Inbox or Policy Studio.")
            )
            return (
                SignalExplanationResult(
                    reply=reply_md,
                    signal_summary="Signals not dispatching due to governance or operational state.",
                    key_reasons=reasons_list,
                    governed_action="Governance Gatekeeping in effect.",
                    expected_outcome="Physical signals held until policy prerequisites are satisfied.",
                    binding_constraints=["Autonomy Policy & Operating State Gate"],
                    suggested_followups=["How to approve actions?", "How to change autonomy mode?", "Start optimizer"],
                ),
                active_guided_step,
            )

    # 4. Standard Signal & Decision Inspection
    if not signal and not decision:
        return (
            SignalExplanationResult(
                reply=(
                    "### Renewable Energy Orchestrator Assistant\n\n"
                    "I am ready to help you analyze signals, review reasons, and operate the platform. "
                    + (f"\n\n> 💡 **Recommended Next Step**: {active_guided_step.title} — {active_guided_step.issue}" if active_guided_step else "")
                ),
                signal_summary="No signal or decision cycle selected.",
                key_reasons=["Operating under default portfolio governance policy."],
                governed_action="None (idle / waiting for dispatch cycle).",
                expected_outcome="No immediate setpoint modifications projected.",
                binding_constraints=[],
                suggested_followups=[
                    "What should I do next?",
                    "Start optimizer",
                    "What connectors are supported?",
                ],
            ),
            active_guided_step,
        )

    asset_desc = f"{asset.name} ({asset.asset_type})" if asset and asset.name else (signal.target_asset_id[:8] if signal else "target asset")
    sig_summary = (
        f"Signal `{signal.command_type}` of **{signal.setpoint_value} {signal.unit}** for {asset_desc} "
        f"currently in state **{signal.state.upper()}**."
        if signal
        else f"Decision cycle `{decision.decision_cycle_id}` in status **{decision.status}**."
    )

    reasoning = decision.reasoning if decision and isinstance(decision.reasoning, dict) else {}
    plan = decision.plan if decision and isinstance(decision.plan, dict) else {}
    binding_constraints = list(decision.binding_constraints or []) if decision else []

    reasons: list[str] = []
    if reasoning.get("reason"):
        reasons.append(str(reasoning["reason"]))
    if reasoning.get("situation"):
        reasons.append(f"Observed situation: {reasoning['situation']}")
    if binding_constraints:
        reasons.append(f"Active constraints: {', '.join(binding_constraints[:3])}")
    if action and action.reason:
        reasons.append(f"Action trigger: {action.reason}")
    if not reasons:
        reasons.append("Dispatched based on multi-objective economic and carbon minimization schedule.")

    gov_action = (
        f"Governed `{action.action_type}` of {action.quantity} {action.unit} (Risk tier: {action.risk_level.upper()}, "
        f"Requires approval: {'Yes' if action.requires_approval else 'No'})"
        if action
        else (f"Decision cycle {decision.decision_cycle_id} in {decision.autonomy_mode} mode" if decision else "No action ticket")
    )

    outcome_parts = []
    if action and isinstance(action.expected_outcome, dict) and action.expected_outcome:
        for k, v in action.expected_outcome.items():
            outcome_parts.append(f"{k}: {v}")
    if plan.get("financial_delta"):
        outcome_parts.append(f"Financial impact: {plan.get('financial_delta')}")
    if plan.get("carbon_saved_kg"):
        outcome_parts.append(f"Carbon offset: {plan.get('carbon_saved_kg')} kg CO2e")
    if scenarios:
        shock_names = [s.scenario_name for s in scenarios[:3]]
        outcome_parts.append(f"Verified against scenarios: {', '.join(shock_names)}")
    if not outcome_parts:
        outcome_parts.append("Maintains scheduled asset power within inverter & thermal envelope while optimizing cost.")
    exp_outcome = "; ".join(outcome_parts)

    reply_md = f"""### Analysis for Signal & Governed Action

**1. Signal Generated**:
- Target Asset: **{asset_desc}**
- Command: `{signal.command_type if signal else 'N/A'}` with setpoint **{signal.setpoint_value if signal else 'N/A'} {signal.unit if signal else ''}**
- Current State: **{signal.state.upper() if signal else 'N/A'}**
- Correlation Cycle: `{signal.correlation_id if signal else (decision.decision_cycle_id if decision else 'N/A')}`

**2. Reason Behind the Signal**:
- {reasons[0] if reasons else 'Calculated by optimizer to meet economic objective.'}
{f'- Additional context: {reasons[1]}' if len(reasons) > 1 else ''}
{f'- Binding Constraints: `{", ".join(binding_constraints)}`' if binding_constraints else '- No active physical constraints violated.'}

**3. Governed Action**:
- Action Family: **{action.action_type if action else 'Scheduled Plan'}**
- Quantity: **{action.quantity if action else (signal.setpoint_value if signal else 0)} {action.unit if action else ''}**
- Governance Risk Tier: **{action.risk_level.upper() if action else 'LOW'}**
- Mode: **{decision.autonomy_mode if decision else 'STANDARD'}**

**4. Expected Outcome**:
- {exp_outcome}
"""

    return (
        SignalExplanationResult(
            reply=reply_md.strip(),
            signal_summary=sig_summary,
            key_reasons=reasons[:4],
            governed_action=gov_action,
            expected_outcome=exp_outcome,
            binding_constraints=binding_constraints,
            suggested_followups=[
                "Why was this specific setpoint value selected?",
                "What binding constraints influenced this decision?",
                "How does this action impact the battery State-of-Charge (SoC)?",
                "What alternative plans were rejected?",
            ],
        ),
        active_guided_step if signal and signal.state == "pending" else None,
    )


@router.post("/query", response_model=ChatQueryResponse)
def query_signal_chat(
    payload: ChatQueryRequest,
    ctx: AuthContext = Depends(require_permission("read:decisions")),
    db: Session = Depends(db_session),
) -> ChatQueryResponse:
    signal: Signal | None = None
    action: Action | None = None
    asset: Asset | None = None
    decision: Decision | None = None
    scenarios: list[ScenarioRun] = []

    # 1. Full pipeline diagnosis
    readiness = _diagnose_system_readiness(db, ctx.tenant_id)

    # 2. Check for operational intent (Start / Stop / E-stop)
    proposal = _check_operational_intent(payload.message, readiness, ctx.tenant_id, ctx=ctx)

    # 3. Resolve context based on signal_id or decision_id
    if payload.signal_id:
        signal = db.get(Signal, payload.signal_id)
        if signal:
            if signal.target_asset_id:
                asset = db.get(Asset, signal.target_asset_id)
            if signal.action_id:
                action = db.get(Action, signal.action_id)
                if action and action.decision_id:
                    decision = db.get(Decision, action.decision_id)
            if not decision and signal.correlation_id:
                decision = (
                    db.execute(select(Decision).where(Decision.decision_cycle_id == signal.correlation_id))
                    .scalars()
                    .first()
                )

    if not decision and payload.decision_id:
        decision = db.get(Decision, payload.decision_id)
        if not decision:
            decision = (
                db.execute(select(Decision).where(Decision.decision_cycle_id == payload.decision_id))
                .scalars()
                .first()
            )
        if decision:
            if not action:
                action = (
                    db.execute(select(Action).where(Action.decision_id == decision.id))
                    .scalars()
                    .first()
                )
            if not signal and action:
                signal = (
                    db.execute(select(Signal).where(Signal.action_id == action.id))
                    .scalars()
                    .first()
                )
            if signal and signal.target_asset_id and not asset:
                asset = db.get(Asset, signal.target_asset_id)

    # If neither specified, grab latest signal for context
    if not signal and not decision:
        signal = db.execute(select(Signal).order_by(Signal.created_at.desc())).scalars().first()
        if signal:
            if signal.target_asset_id:
                asset = db.get(Asset, signal.target_asset_id)
            if signal.action_id:
                action = db.get(Action, signal.action_id)
                if action and action.decision_id:
                    decision = db.get(Decision, action.decision_id)

    if decision:
        scenarios = (
            db.execute(
                select(ScenarioRun)
                .where(ScenarioRun.decision_cycle_id == decision.decision_cycle_id)
                .limit(6)
            )
            .scalars()
            .all()
        )

    # 4. Extract facts for evidence bundle
    signal_context = (
        {
            "id": signal.id,
            "correlation_id": signal.correlation_id,
            "command_type": signal.command_type,
            "setpoint_value": signal.setpoint_value,
            "unit": signal.unit,
            "state": signal.state,
            "validity_start": signal.validity_start.isoformat() if signal.validity_start else None,
            "validity_end": signal.validity_end.isoformat() if signal.validity_end else None,
            "target_asset_id": signal.target_asset_id,
            "asset_name": asset.name if asset else None,
            "asset_type": asset.asset_type if asset else None,
            "created_at": signal.created_at.isoformat() if signal.created_at else None,
        }
        if signal
        else None
    )

    action_context = (
        {
            "id": action.id,
            "action_type": action.action_type,
            "quantity": action.quantity,
            "unit": action.unit,
            "risk_level": action.risk_level,
            "requires_approval": action.requires_approval,
            "reason": action.reason,
            "expected_outcome": action.expected_outcome,
        }
        if action
        else None
    )

    decision_context = (
        {
            "id": decision.id,
            "decision_cycle_id": decision.decision_cycle_id,
            "autonomy_mode": decision.autonomy_mode,
            "status": decision.status,
            "confidence": decision.confidence,
            "binding_constraints": decision.binding_constraints,
            "reasoning": decision.reasoning,
            "plan_summary": {
                "financial_delta": decision.plan.get("financial_delta") if isinstance(decision.plan, dict) else None,
                "carbon_saved_kg": decision.plan.get("carbon_saved_kg") if isinstance(decision.plan, dict) else None,
            }
            if isinstance(decision.plan, dict)
            else {},
            "scenarios": [
                {"name": s.scenario_name, "status": s.solver_status, "delta": s.delta_vs_baseline}
                for s in scenarios
            ],
        }
        if decision
        else None
    )

    evidence_dict = {
        "signal": signal_context,
        "action": action_context,
        "decision": decision_context,
        "system_readiness": readiness.model_dump(),
        "user_query": payload.message,
        "operational_proposal": proposal.model_dump() if proposal else None,
        "recent_history": [{"role": h.role, "content": h.content} for h in payload.history[-4:]],
    }

    # 5. Model Gateway Call or Deterministic Fallback
    gateway = get_model_gateway()
    explanation: SignalExplanationResult | None = None
    guided_step: GuidedStep | None = readiness.next_step

    # If the user query is specifically about missing prerequisites or operational commands,
    # we use our deterministic architectural guidance directly for 100% precision.
    msg_lower = payload.message.lower().strip()
    is_ops_or_guide = (
        proposal is not None
        or any(k in msg_lower for k in ("start", "stop", "what should i do", "what next", "next step", "how to start", "guide", "help", "workflow", "status", "why pending", "why not dispatching"))
    )

    if not is_ops_or_guide and gateway.provider_name != "mock":
        try:
            user_content = wrap_untrusted(
                json.dumps(evidence_dict, default=str, indent=2), source="platform_evidence_ledger"
            )
            explanation, _ = gateway.complete_structured(
                agent="signal_chat_assistant",
                tenant_id=ctx.tenant_id,
                correlation_id=signal.correlation_id if signal else (decision.decision_cycle_id if decision else "chat-query"),
                system_prompt=CHAT_SYSTEM_PROMPT,
                user_content=f"Operator Question: {payload.message}\n\nEvidence:\n{user_content}",
                response_model=SignalExplanationResult,
            )
        except Exception as e:
            logger.warning("Model gateway call failed or timed out (%s) — falling back to deterministic explanation", e)
            explanation = None

    if not explanation or gateway.provider_name == "mock" or is_ops_or_guide:
        explanation, guided_step = _build_deterministic_explanation(
            message=payload.message,
            signal=signal,
            action=action,
            asset=asset,
            decision=decision,
            scenarios=scenarios,
            readiness=readiness,
            proposal=proposal,
        )

    return ChatQueryResponse(
        reply=explanation.reply,
        signal_summary=explanation.signal_summary,
        key_reasons=explanation.key_reasons,
        governed_action=explanation.governed_action,
        expected_outcome=explanation.expected_outcome,
        binding_constraints=explanation.binding_constraints,
        suggested_followups=explanation.suggested_followups,
        signal_context=signal_context,
        action_context=action_context,
        decision_context=decision_context,
        action_proposal=proposal,
        guided_step=guided_step,
        system_readiness=readiness,
    )


@router.post("/execute", response_model=ExecuteActionResponse)
def execute_chat_action(
    payload: ExecuteActionRequest,
    ctx: AuthContext = Depends(require_permission("read:decisions")),
    db: Session = Depends(db_session),
) -> ExecuteActionResponse:
    """Execute a verified, audited platform operation triggered from the chat interface."""
    action_type = payload.action_type.upper()
    tenant = db.get(Tenant, ctx.tenant_id)
    if not tenant:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Tenant not found")

    # 1. Start Operations
    if action_type == "START_OPERATIONS":
        if not ctx.has_permission("manage:policies"):
            roles_str = ", ".join(ctx.roles) if ctx.roles else "viewer"
            raise HTTPException(
                status.HTTP_403_FORBIDDEN,
                f"Your account role(s) '{roles_str}' lack 'manage:policies' authorization. "
                "Only tenant_admin or policy_manager roles can start the optimizer.",
            )

        active_connectors = db.execute(
            select(func.count()).select_from(Connector).where(
                Connector.tenant_id == ctx.tenant_id,
                Connector.status == "active",
                Connector.kind.in_(DATA_INGESTION_CONNECTOR_KINDS),
            )
        ).scalar_one()

        if active_connectors == 0:
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST,
                "Cannot start: No active data source. Activate a database or data_table connector in Connector Studio first.",
            )

        tenant.operating_state = "running"
        tenant.operating_state_changed_at = datetime.now(timezone.utc)
        db.flush()
        append_audit_event(
            db,
            tenant_id=ctx.tenant_id,
            actor_id=ctx.user_id,
            actor_label=ctx.email,
            event_type="operations.started",
            payload={"source": "chat_assistant", "active_connectors": active_connectors},
        )
        db.commit()
        return ExecuteActionResponse(
            success=True,
            action_type="START_OPERATIONS",
            message="Optimizer decision cycles started. The engine is running every 2 minutes.",
            operating_state="running",
            audit_recorded=True,
            data={"active_connectors": active_connectors},
        )

    # 2. Stop Operations
    if action_type == "STOP_OPERATIONS":
        if not ctx.has_permission("manage:policies"):
            roles_str = ", ".join(ctx.roles) if ctx.roles else "viewer"
            raise HTTPException(
                status.HTTP_403_FORBIDDEN,
                f"Your account role(s) '{roles_str}' lack 'manage:policies' authorization. "
                "Only tenant_admin or policy_manager roles can stop the optimizer.",
            )

        tenant.operating_state = "idle"
        tenant.operating_state_changed_at = datetime.now(timezone.utc)
        db.flush()
        append_audit_event(
            db,
            tenant_id=ctx.tenant_id,
            actor_id=ctx.user_id,
            actor_label=ctx.email,
            event_type="operations.stopped",
            payload={"source": "chat_assistant"},
        )
        db.commit()
        return ExecuteActionResponse(
            success=True,
            action_type="STOP_OPERATIONS",
            message="Optimizer decision cycles stopped. Operating state set to IDLE.",
            operating_state="idle",
            audit_recorded=True,
        )

    # 3. Emergency Stop (E-Stop)
    if action_type == "EMERGENCY_STOP":
        if not ctx.has_permission("e_stop:trigger"):
            raise HTTPException(status.HTTP_403_FORBIDDEN, "Requires e_stop:trigger permission to trigger Emergency Stop")

        active = payload.payload.get("active", True)
        reason = payload.payload.get("reason", "Triggered via Signal Assistant Chat")

        import redis as redis_lib
        try:
            r = redis_lib.from_url(settings.redis_url, decode_responses=True)
            key = f"reo:estop:{ctx.tenant_id}"
            if active:
                r.set(key, "1")
            else:
                r.delete(key)
        except Exception as err:
            logger.warning("Redis e-stop flag update failed (%s) — continuing with DB state transition", err)

        if active:
            tenant.operating_state = "idle"
            tenant.operating_state_changed_at = datetime.now(timezone.utc)

        db.flush()
        append_audit_event(
            db,
            tenant_id=ctx.tenant_id,
            actor_id=ctx.user_id,
            actor_label=ctx.email,
            event_type="e_stop.triggered",
            payload={"active": active, "reason": reason, "source": "chat_assistant"},
        )
        db.commit()
        return ExecuteActionResponse(
            success=True,
            action_type="EMERGENCY_STOP",
            message=f"Emergency Stop {'ACTIVATED' if active else 'CLEARED'}. Physical signals locked.",
            operating_state=tenant.operating_state,
            audit_recorded=True,
            data={"e_stop_active": active},
        )

    raise HTTPException(status.HTTP_400_BAD_REQUEST, f"Unknown action type: {action_type}")
