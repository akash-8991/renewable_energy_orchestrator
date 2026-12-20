"""Periodic pruning of high-volume, non-ledger tables.

Scenario runs (7 rows per cycle) and agent call logs (one per agent call per
cycle) are observability data that grow forever at a 2-minute cadence. They
are pruned after `OBSERVABILITY_RETENTION_DAYS` (default 90). The decision
ledger (decisions/actions/approvals/signals/commands) and the hash-chained
audit log are never pruned here — their retention is a legal/contractual
question (Tenant.retention_years), not a housekeeping one. Telemetry and
forecasts are handled by TimescaleDB retention policies (migrations 0003 and
0014)."""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone

from sqlalchemy import delete, text

from database.connection import SessionLocal, break_glass_cross_tenant
from models.canonical import AgentCallLog, Forecast, ScenarioRun, Telemetry

log = logging.getLogger("optimizer-worker.housekeeping")


def prune_observability(retention_days: int, now: datetime | None = None) -> dict[str, int]:
    cutoff = (now or datetime.now(timezone.utc)) - timedelta(days=retention_days)
    db = SessionLocal()
    try:
        with break_glass_cross_tenant():
            removed = {
                "scenario_runs": db.execute(delete(ScenarioRun).where(ScenarioRun.created_at < cutoff)).rowcount or 0,
                "agent_call_logs": db.execute(delete(AgentCallLog).where(AgentCallLog.created_at < cutoff)).rowcount or 0,
            }

            # On Cloud SQL PostgreSQL where TimescaleDB extension is absent,
            # retention policies are not run by Timescale — prune telemetry and forecasts here
            has_timescale = bool(db.execute(text("SELECT 1 FROM pg_extension WHERE extname = 'timescaledb'")).scalar())
            if not has_timescale:
                forecast_cutoff = (now or datetime.now(timezone.utc)) - timedelta(days=min(retention_days, 30))
                removed["telemetry"] = db.execute(delete(Telemetry).where(Telemetry.event_time < cutoff)).rowcount or 0
                removed["forecasts"] = db.execute(delete(Forecast).where(Forecast.target_time < forecast_cutoff)).rowcount or 0

            db.commit()
        if any(removed.values()):
            log.info("pruned housekeeping data older than %s days: %s", retention_days, removed)
        return removed
    except Exception:
        db.rollback()
        log.exception("housekeeping failed")
        return {}
    finally:
        db.close()
