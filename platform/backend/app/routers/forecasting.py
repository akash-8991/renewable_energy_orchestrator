"""Forecast criteria: operators either *accept* the criteria the platform
proposes or *set their own*.

Forecasts are physics-based baselines and, additionally, trained ML models
(reo_common/forecast_ml.py). Until an operator decides, the physics baseline
keeps driving forecasts and the proposal — together with how each trained
model compares to the baseline on held-out data — is shown here for them to
review. Every decision is audit-logged."""

from __future__ import annotations

import io
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends, File, HTTPException, Query, UploadFile, status
from fastapi.responses import Response
from pydantic import BaseModel
from reo_common.forecast_ml import (
    PROPOSED_CRITERIA, effective_criteria, model_summary, physics_mean_kw, train_tenant_models, validate_criteria,
)
from reo_common.platform_settings import get_or_create_platform_settings
from reo_common.security import AuthContext
from reo_common.statement1_model import (
    STATEMENT1_MODEL_VERSION, get_forecast_kpi_snapshot, get_statement1_summary, predict_demand_with_band,
)
from sqlalchemy import desc, select
from sqlalchemy.orm import Session

from models.canonical import Asset, Forecast, ForecastModel
from output.audit import append_audit_event

from ..deps import db_session, require_permission
from ..services.live_forecasting import (
    EXCEL_MAX_DATA_ROWS, clear_tenant_live_forecast, export_forecast_file, get_export_meta,
    load_tenant_live_forecast, refresh_live_forecast_from_telemetry, run_live_forecast_on_upload,
)

router = APIRouter(prefix="/forecasting", tags=["forecasting"])


class ForecastModelView(BaseModel):
    asset_id: str
    asset_name: str | None
    variable: str
    algorithm: str
    status: str  # trained | insufficient_data
    n_samples: int
    trained_at: str | None
    mae_ml: float | None
    mae_physics: float | None
    improvement_pct: float | None
    holdout_hours: int | None
    applied: bool  # whether the criteria currently in force use this model for the asset


class CriteriaValues(BaseModel):
    model_mode: str  # physics | ml | auto
    band_scale: float
    min_training_hours: int
    min_improvement_pct: float
    retrain_hours: int


class ForecastCriteriaView(BaseModel):
    status: str  # proposed | accepted | custom
    in_force: CriteriaValues  # what the forecaster applies right now
    proposal: CriteriaValues  # what the platform proposes (accepting adopts exactly this)
    decided_by: str | None
    decided_at: str | None
    note: str
    models: list[ForecastModelView]


def _view(db: Session, tenant_id: str) -> ForecastCriteriaView:
    settings_row = get_or_create_platform_settings(db, tenant_id)
    criteria = effective_criteria(settings_row.forecast_criteria)
    assets = {a.id: a for a in db.execute(select(Asset).where(Asset.tenant_id == tenant_id)).scalars()}
    models = []
    for row in db.execute(select(ForecastModel).where(ForecastModel.tenant_id == tenant_id)).scalars():
        summary = model_summary(row)
        improvement = summary["improvement_pct"]
        applied = (
            row.status == "trained" and criteria.model_mode != "physics"
            and (criteria.model_mode == "ml" or (improvement is not None and improvement >= criteria.min_improvement_pct))
        )
        asset = assets.get(row.asset_id)
        models.append(ForecastModelView(asset_name=asset.name if asset else None, applied=applied, **summary))
    models.sort(key=lambda m: (m.variable, m.asset_name or ""))
    return ForecastCriteriaView(
        status=criteria.status,
        in_force=CriteriaValues(
            model_mode=criteria.model_mode, band_scale=criteria.band_scale, min_training_hours=criteria.min_training_hours,
            min_improvement_pct=criteria.min_improvement_pct, retrain_hours=criteria.retrain_hours,
        ),
        proposal=CriteriaValues(**PROPOSED_CRITERIA),
        decided_by=criteria.decided_by, decided_at=criteria.decided_at, note=criteria.note, models=models,
    )


@router.get("/criteria", response_model=ForecastCriteriaView)
def get_criteria(
    ctx: AuthContext = Depends(require_permission("read:dashboard")), db: Session = Depends(db_session),
) -> ForecastCriteriaView:
    return _view(db, ctx.tenant_id)


def _decide(db: Session, ctx: AuthContext, status_value: str, values: dict, event_type: str) -> ForecastCriteriaView:
    row = get_or_create_platform_settings(db, ctx.tenant_id)
    previous = effective_criteria(row.forecast_criteria)
    row.forecast_criteria = {
        "status": status_value, **values, "decided_by": ctx.email, "decided_at": datetime.now(timezone.utc).isoformat(),
    }
    row.updated_by = ctx.email
    db.flush()
    append_audit_event(
        db, tenant_id=ctx.tenant_id, actor_id=ctx.user_id, actor_label=ctx.email, event_type=event_type,
        payload={"from": {"status": previous.status, "model_mode": previous.model_mode, "band_scale": previous.band_scale}, "to": {"status": status_value, **values}},
    )
    db.commit()
    return _view(db, ctx.tenant_id)


@router.post("/criteria/accept", response_model=ForecastCriteriaView)
def accept_criteria(
    ctx: AuthContext = Depends(require_permission("manage:forecast_criteria")), db: Session = Depends(db_session),
) -> ForecastCriteriaView:
    """Adopt the platform's proposed criteria exactly as shown."""
    return _decide(db, ctx, "accepted", dict(PROPOSED_CRITERIA), "forecast.criteria_accepted")


class CriteriaUpdate(BaseModel):
    model_mode: str = PROPOSED_CRITERIA["model_mode"]
    band_scale: float = PROPOSED_CRITERIA["band_scale"]
    min_training_hours: int = PROPOSED_CRITERIA["min_training_hours"]
    min_improvement_pct: float = PROPOSED_CRITERIA["min_improvement_pct"]
    retrain_hours: int = PROPOSED_CRITERIA["retrain_hours"]


@router.put("/criteria", response_model=ForecastCriteriaView)
def set_criteria(
    body: CriteriaUpdate,
    ctx: AuthContext = Depends(require_permission("manage:forecast_criteria")), db: Session = Depends(db_session),
) -> ForecastCriteriaView:
    """Set the criteria yourself (overrides the proposal)."""
    try:
        values = validate_criteria(body.model_dump())
    except ValueError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from exc
    return _decide(db, ctx, "custom", values, "forecast.criteria_set")


@router.post("/retrain", response_model=ForecastCriteriaView)
def retrain_now(
    ctx: AuthContext = Depends(require_permission("manage:forecast_criteria")), db: Session = Depends(db_session),
) -> ForecastCriteriaView:
    """Retrain every asset's model from the history ingested so far (the
    optimizer also does this on its own cadence)."""
    criteria = effective_criteria(get_or_create_platform_settings(db, ctx.tenant_id).forecast_criteria)
    assets = db.execute(select(Asset).where(Asset.tenant_id == ctx.tenant_id, Asset.effective_to.is_(None))).scalars().all()
    train_tenant_models(db, ctx.tenant_id, list(assets), criteria)
    append_audit_event(
        db, tenant_id=ctx.tenant_id, actor_id=ctx.user_id, actor_label=ctx.email, event_type="forecast.retrained",
        payload={"assets": len(assets)},
    )
    db.commit()
    return _view(db, ctx.tenant_id)


def _get_test_upload_state(db: Session, tenant_id: str) -> dict | None:
    row = get_or_create_platform_settings(db, tenant_id)
    fc = row.forecast_criteria if isinstance(row.forecast_criteria, dict) else {}
    info = fc.get("test_data_upload")
    return info if isinstance(info, dict) and info.get("uploaded") else None


@router.get("/statement1")
def get_statement1_report(
    ctx: AuthContext = Depends(require_permission("read:dashboard")),
    db: Session = Depends(db_session),
) -> dict:
    """Return the trained Statement 1 forecasting KPIs (WAPE, MPE, MAE, RMSE),
    model comparisons (LightGBM vs Ridge vs STLW baseline), ROC-AUC curve
    (Train vs Test/Validation), hyperparameter tuning trials, and validation
    actual-vs-forecast series.

    Test-period forecasts (`test_chart_series`, `test_summary`) are gated and
    computed live by running `statement1_lgbm.txt` when test/consumption data
    is uploaded for this tenant."""
    summary = get_statement1_summary()
    if summary is None:
        return {"available": False, "test_data_uploaded": False, "test_data_info": None, "kpi_snapshot": get_forecast_kpi_snapshot()}

    test_info = _get_test_upload_state(db, ctx.tenant_id)
    live_payload = load_tenant_live_forecast(ctx.tenant_id) if test_info is not None else None
    test_uploaded = test_info is not None and live_payload is not None

    payload = {
        "available": True,
        **summary,
        "test_data_uploaded": test_uploaded,
        "test_data_info": (live_payload.get("test_data_info") if live_payload else None) if test_uploaded else None,
        "uploaded_metrics": (live_payload.get("uploaded_metrics") if live_payload else None) if test_uploaded else None,
        "kpi_snapshot": get_forecast_kpi_snapshot(),
    }
    if test_uploaded and live_payload is not None:
        payload["test_chart_series"] = live_payload.get("test_chart_series") or []
        payload["test_summary"] = live_payload.get("test_summary")
        if live_payload.get("roc_auc"):
            payload["roc_auc"] = live_payload["roc_auc"]
    else:
        payload["test_chart_series"] = []
        payload["test_summary"] = None
    return payload


@router.post("/test-data/upload")
async def upload_test_data(
    file: UploadFile = File(...),
    ctx: AuthContext = Depends(require_permission("read:dashboard")),
    db: Session = Depends(db_session),
) -> dict:
    """Upload a new consumption load / test dataset (.parquet or .csv), run
    live LightGBM inference, compute fresh forecasts (+ live WAPE, MPE, and
    Test ROC-AUC when actuals are included), and update the Dashboard."""
    filename = file.filename or "test_data.csv"
    raw = await file.read()
    if not raw:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Uploaded file is empty.")

    try:
        live_payload = run_live_forecast_on_upload(
            tenant_id=ctx.tenant_id,
            filename=filename,
            raw_bytes=raw,
            uploaded_by=ctx.email,
        )
    except ValueError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status.HTTP_500_INTERNAL_SERVER_ERROR, f"Live forecasting failed: {exc}") from exc

    upload_info = live_payload["test_data_info"]
    row = get_or_create_platform_settings(db, ctx.tenant_id)
    fc = dict(row.forecast_criteria) if isinstance(row.forecast_criteria, dict) else {}
    fc["test_data_upload"] = upload_info
    row.forecast_criteria = fc
    row.updated_by = ctx.email
    db.flush()
    append_audit_event(
        db, tenant_id=ctx.tenant_id, actor_id=ctx.user_id, actor_label=ctx.email,
        event_type="forecast.test_data_uploaded",
        payload={
            "filename": filename,
            "row_count": upload_info["row_count"],
            "n_feeders": upload_info["n_feeders"],
            "has_actuals": upload_info["has_actuals"],
        },
    )
    db.commit()
    return get_statement1_report(ctx=ctx, db=db)


@router.post("/sync-connectors")
def sync_forecast_from_connectors(
    ctx: AuthContext = Depends(require_permission("read:dashboard")),
    db: Session = Depends(db_session),
) -> dict:
    """Run live LightGBM forecasting directly on the latest consumption/load
    telemetry ingested via Connector Studio (database tables, folder watcher,
    or live streaming feeds)."""
    res = refresh_live_forecast_from_telemetry(
        db,
        ctx.tenant_id,
        source_label="Connector Studio (synced telemetry)",
        triggered_by=ctx.email,
        respect_manual_upload=False,
    )
    if res is None:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            "No consumption/load telemetry found yet from Connector Studio. Activate & ingest a load connector first (at least 10 rows).",
        )
    append_audit_event(
        db, tenant_id=ctx.tenant_id, actor_id=ctx.user_id, actor_label=ctx.email,
        event_type="forecast.synced_from_connectors",
        payload={
            "row_count": res["test_data_info"]["row_count"],
            "n_feeders": res["test_data_info"]["n_feeders"],
        },
    )
    db.commit()
    return get_statement1_report(ctx=ctx, db=db)


@router.delete("/test-data")
def clear_test_data(
    ctx: AuthContext = Depends(require_permission("read:dashboard")),
    db: Session = Depends(db_session),
) -> dict:
    """Clear uploaded test data & live forecast results so test-period forecasting returns to gated idle state."""
    clear_tenant_live_forecast(ctx.tenant_id)
    row = get_or_create_platform_settings(db, ctx.tenant_id)
    fc = dict(row.forecast_criteria) if isinstance(row.forecast_criteria, dict) else {}
    fc.pop("test_data_upload", None)
    row.forecast_criteria = fc
    row.updated_by = ctx.email
    db.flush()
    append_audit_event(
        db, tenant_id=ctx.tenant_id, actor_id=ctx.user_id, actor_label=ctx.email,
        event_type="forecast.test_data_cleared",
        payload={},
    )
    db.commit()
    return get_statement1_report(ctx=ctx, db=db)


@router.get("/export/meta")
def forecast_export_meta(
    scope: str = Query("auto", pattern="^(auto|test|validation)$"),
    max_rows: int = Query(EXCEL_MAX_DATA_ROWS, ge=100, le=1_048_575),
    ctx: AuthContext = Depends(require_permission("read:dashboard")),
) -> dict:
    """Return row count and exact `<YYYY-MM-DD>_<File_No.>` filenames for CSV / Excel export."""
    return get_export_meta(ctx.tenant_id, scope=scope, max_rows_per_excel=max_rows)


@router.get("/export")
def download_forecast_export(
    format: str = Query("csv", pattern="^(csv|xlsx|excel)$"),
    scope: str = Query("auto", pattern="^(auto|test|validation)$"),
    part: int | None = Query(None, ge=1),
    max_rows: int = Query(EXCEL_MAX_DATA_ROWS, ge=100, le=1_048_575),
    ctx: AuthContext = Depends(require_permission("read:dashboard")),
) -> Response:
    """Download forecast data as CSV (`<YYYY-MM-DD>_1.csv`) or Excel
    (`<YYYY-MM-DD>_1.xlsx`, or multi-file `<YYYY-MM-DD>_1.xlsx`..`_N.xlsx`
    bundled as a ZIP when exceeding Excel's row limit)."""
    try:
        content, media_type, filename = export_forecast_file(
            ctx.tenant_id, fmt=format, scope=scope, part=part, max_rows_per_excel=max_rows,
        )
    except ValueError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from exc
    return Response(
        content=content,
        media_type=media_type,
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "X-Export-Filename": filename,
        },
    )


class PortfolioForecastPoint(BaseModel):
    valid_time: str
    forecast_generation_kw: float
    forecast_demand_kw: float
    forecast_demand_q10_kw: float
    forecast_demand_q90_kw: float
    model_version: str


@router.get("/series", response_model=list[PortfolioForecastPoint])
def get_portfolio_forecast_series(
    hours: int = Query(24, ge=1, le=72),
    ctx: AuthContext = Depends(require_permission("read:dashboard")),
    db: Session = Depends(db_session),
) -> list[PortfolioForecastPoint]:
    """Return portfolio-level forecasted generation & demand (q10/q50/q90) over
    the next `hours` hours for overlaying directly on the Dashboard trend chart.
    Uses the latest persisted Forecast bundle when available, falling back to
    the Statement 1 LightGBM-calibrated demand profile + physics solar/wind."""
    latest_issue = db.execute(
        select(Forecast.issue_time)
        .where(Forecast.tenant_id == ctx.tenant_id)
        .order_by(desc(Forecast.issue_time))
        .limit(1)
    ).scalar_one_or_none()

    if latest_issue is not None:
        rows = db.execute(
            select(Forecast)
            .where(Forecast.tenant_id == ctx.tenant_id, Forecast.issue_time == latest_issue)
            .order_by(Forecast.valid_time.asc())
        ).scalars().all()
        by_time: dict[str, dict] = {}
        for r in rows:
            key = r.valid_time.isoformat()
            slot = by_time.setdefault(key, {
                "gen": 0.0, "dem": 0.0, "dem_q10": 0.0, "dem_q90": 0.0, "mv": r.model_version,
            })
            if r.variable in ("solar", "wind") and r.quantile == 0.5:
                slot["gen"] += r.value
            elif r.variable == "demand":
                if r.quantile == 0.5:
                    slot["dem"] += r.value
                    slot["mv"] = r.model_version
                elif r.quantile == 0.1:
                    slot["dem_q10"] += r.value
                elif r.quantile == 0.9:
                    slot["dem_q90"] += r.value
        if by_time:
            out = [
                PortfolioForecastPoint(
                    valid_time=vt,
                    forecast_generation_kw=round(s["gen"], 1),
                    forecast_demand_kw=round(s["dem"], 1),
                    forecast_demand_q10_kw=round(s["dem_q10"], 1),
                    forecast_demand_q90_kw=round(s["dem_q90"], 1),
                    model_version=s["mv"],
                )
                for vt, s in sorted(by_time.items())
            ]
            return out[:hours]

    # Live fallback projection using active portfolio assets + Statement 1 trained model
    assets = db.execute(
        select(Asset).where(Asset.tenant_id == ctx.tenant_id, Asset.effective_to.is_(None))
    ).scalars().all()
    now = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)
    out: list[PortfolioForecastPoint] = []
    for step in range(1, hours + 1):
        vt = now + timedelta(hours=step)
        gen_kw = 0.0
        dem_q50 = 0.0
        dem_q10 = 0.0
        dem_q90 = 0.0
        mv = "baseline-v1"
        for a in assets:
            if a.asset_type in ("solar", "wind"):
                gen_kw += physics_mean_kw(a.asset_type, a.rated_capacity_kw, vt)
            elif a.asset_type == "consumer":
                s1 = predict_demand_with_band(a.rated_capacity_kw, vt, lead_hours=float(step))
                if s1 is not None:
                    q10, q50, q90 = s1
                    dem_q10 += q10
                    dem_q50 += q50
                    dem_q90 += q90
                    mv = STATEMENT1_MODEL_VERSION
                else:
                    base = physics_mean_kw("demand", a.rated_capacity_kw, vt)
                    dem_q50 += base
                    dem_q10 += base * 0.88
                    dem_q90 += base * 1.12
        out.append(PortfolioForecastPoint(
            valid_time=vt.isoformat(),
            forecast_generation_kw=round(gen_kw, 1),
            forecast_demand_kw=round(dem_q50, 1),
            forecast_demand_q10_kw=round(dem_q10, 1),
            forecast_demand_q90_kw=round(dem_q90, 1),
            model_version=mv,
        ))
    return out
