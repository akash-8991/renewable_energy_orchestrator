"""Live LightGBM inference & ROC-AUC evaluation for newly uploaded consumption
load datasets (.parquet or .csv).

Runs the trained `statement1_lgbm.txt` model directly on any uploaded file:
  - Auto-detects timestamp, meter/customer ID, and optional actual-load columns
  - Computes all engineered features matching the trained model's VIF-pruned list
  - Produces live q10 / q50 / q90 forecasts, aggregated chart series, and summary
  - When actual load values are present in the uploaded dataset, also computes
    live WAPE, MPE, Weighted MPE, MAE, RMSE, and a fresh Test ROC-AUC curve
    compared against the training split's ROC curve
"""

from __future__ import annotations

import io
import json
import logging
import math
import os
import threading
import time
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

log = logging.getLogger("api.services.live_forecasting")
_STREAM_REFRESH_LOCK = threading.Lock()
_LAST_STREAM_REFRESH: dict[str, float] = {}

EXCEL_MAX_DATA_ROWS = 1_000_000  # Safely below Excel's hard 1,048,576-row worksheet limit (incl. header)

import numpy as np
import pandas as pd
from reo_common.statement1_model import get_statement1_summary

ODISHA_HOLIDAYS = {
    "2025-10-01", "2025-10-02", "2025-10-20", "2025-10-21",
    "2025-11-05", "2025-12-25",
    "2026-01-01", "2026-01-14", "2026-01-23", "2026-01-26",
    "2026-02-15", "2026-03-04", "2026-03-20", "2026-03-26",
    "2026-04-01", "2026-04-03", "2026-04-14",
    "2026-05-01", "2026-05-27", "2026-06-14", "2026-06-15",
    "2026-07-16", "2026-07-24",
    "2026-08-15", "2026-08-28",
    "2026-09-04", "2026-09-14", "2026-09-15",
    "2026-10-02", "2026-10-18", "2026-10-19", "2026-10-20",
    "2026-10-25",
}

_ARTIFACT_DIR = Path(os.environ.get("REO_MODELS_ARTIFACTS_DIR") or Path(__file__).resolve().parents[3] / "models_artifacts")
_UPLOAD_STORE_DIR = Path(os.environ.get("REO_UPLOAD_FORECAST_DIR") or "/tmp/reo_tenant_forecasts")

_MODEL_CACHE: dict[str, Any] = {"booster": None, "profiles": None}

_TIME_CANDIDATES = ("interval_end_time", "timestamp", "datetime", "event_time", "time", "date")
_ID_CANDIDATES = ("meter_code", "customer_id", "feeder_id", "asset_id", "meter_id")
_LOAD_CANDIDATES = ("int-kwh-i", "consumption_kwh", "current_demand_mw", "demand_mw", "load_kw", "power_kw", "kwh", "load")


def _find_col(columns: list[str], candidates: tuple[str, ...]) -> str | None:
    lower_map = {c.strip().lower(): c for c in columns}
    for cand in candidates:
        if cand in lower_map:
            return lower_map[cand]
    return None


def _get_booster_and_profiles():
    import lightgbm as lgb

    if _MODEL_CACHE["booster"] is None:
        model_file = _ARTIFACT_DIR / "statement1_lgbm.txt"
        if not model_file.exists():
            raise RuntimeError("Trained LightGBM model artifact (statement1_lgbm.txt) not found.")
        _MODEL_CACHE["booster"] = lgb.Booster(model_file=str(model_file))

    if _MODEL_CACHE["profiles"] is None:
        prof_file = _ARTIFACT_DIR / "feeder_profiles.parquet"
        if prof_file.exists():
            _MODEL_CACHE["profiles"] = pd.read_parquet(prof_file)
        else:
            _MODEL_CACHE["profiles"] = pd.DataFrame(columns=[
                "METER_CODE", "circle_id", "division_id", "multiplying_factor",
                "feeder_mean", "feeder_std", "feeder_p75", "feeder_recent_mean",
            ])
    return _MODEL_CACHE["booster"], _MODEL_CACHE["profiles"]


def _compute_metrics(y_true: np.ndarray, y_pred: np.ndarray, eps: float = 0.05) -> dict:
    y_true = np.asarray(y_true, dtype=np.float64)
    y_pred = np.clip(np.asarray(y_pred, dtype=np.float64), 0.0, None)
    err = y_true - y_pred
    abs_err = np.abs(err)
    sum_true = float(np.sum(np.abs(y_true)))
    wape = (float(np.sum(abs_err)) / sum_true * 100.0) if sum_true > 1e-9 else 0.0
    mask = y_true >= eps
    if np.any(mask):
        pct_err = np.clip((y_true[mask] - y_pred[mask]) / y_true[mask], -5.0, 5.0)
        mpe = float(np.mean(pct_err) * 100.0)
    else:
        mpe = 0.0
    weighted_mpe = (float(np.sum(err)) / sum_true * 100.0) if sum_true > 1e-9 else 0.0
    mae = float(np.mean(abs_err))
    rmse = float(np.sqrt(np.mean(err ** 2)))
    return {
        "wape_pct": round(wape, 2),
        "mpe_pct": round(mpe, 2),
        "weighted_mpe_pct": round(weighted_mpe, 2),
        "mae_kwh": round(mae, 4),
        "rmse_kwh": round(rmse, 4),
        "n_rows": int(len(y_true)),
    }


def _compute_roc_curve(y_true_bin: np.ndarray, y_score: np.ndarray, n_points: int = 51) -> tuple[float, list[dict]]:
    from sklearn.metrics import roc_auc_score, roc_curve

    if len(np.unique(y_true_bin)) < 2:
        return 0.5, [{"fpr": round(float(x), 4), "tpr": round(float(x), 4)} for x in np.linspace(0, 1, n_points)]
    auc = float(roc_auc_score(y_true_bin, y_score))
    fpr, tpr, _ = roc_curve(y_true_bin, y_score)
    grid = np.linspace(0.0, 1.0, n_points)
    tpr_interp = np.interp(grid, fpr, tpr)
    tpr_interp[0] = 0.0
    tpr_interp[-1] = 1.0
    return round(auc, 4), [{"fpr": round(float(x), 4), "tpr": round(float(y), 4)} for x, y in zip(grid, tpr_interp)]


def tenant_upload_path(tenant_id: str) -> Path:
    _UPLOAD_STORE_DIR.mkdir(parents=True, exist_ok=True)
    safe = "".join(c if c.isalnum() or c in ("-", "_") else "_" for c in tenant_id)
    return _UPLOAD_STORE_DIR / f"{safe}_latest.json"


def load_tenant_live_forecast(tenant_id: str) -> dict | None:
    p = tenant_upload_path(tenant_id)
    if not p.exists():
        return None
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return None


def tenant_rows_path(tenant_id: str) -> Path:
    _UPLOAD_STORE_DIR.mkdir(parents=True, exist_ok=True)
    safe = "".join(c if c.isalnum() or c in ("-", "_") else "_" for c in tenant_id)
    return _UPLOAD_STORE_DIR / f"{safe}_latest_rows.parquet"


def clear_tenant_live_forecast(tenant_id: str) -> None:
    for p in (tenant_upload_path(tenant_id), tenant_rows_path(tenant_id)):
        if p.exists():
            p.unlink()


def run_live_forecast_on_upload(
    *,
    tenant_id: str,
    filename: str,
    raw_bytes: bytes,
    uploaded_by: str,
) -> dict:
    """Parse uploaded .parquet/.csv, run live LightGBM inference, compute fresh
    forecasts + (if actuals present) live WAPE/MPE and Test ROC-AUC curve, and
    persist the tenant's live forecast payload."""
    lower = filename.lower()
    if lower.endswith(".parquet"):
        df = pd.read_parquet(io.BytesIO(raw_bytes))
    elif lower.endswith(".csv"):
        df = pd.read_csv(io.BytesIO(raw_bytes))
    else:
        raise ValueError("Only .parquet or .csv files are supported.")

    return run_live_forecast_on_dataframe(
        tenant_id=tenant_id,
        df=df,
        filename=filename,
        uploaded_by=uploaded_by,
        source_kind="upload",
    )


def run_live_forecast_on_dataframe(
    *,
    tenant_id: str,
    df: pd.DataFrame,
    filename: str,
    uploaded_by: str,
    source_kind: str = "upload",
) -> dict:
    """Run live LightGBM inference on an in-memory DataFrame (from either a
    direct file upload or Connector Studio table/folder/stream ingestion)."""
    if df.empty:
        raise ValueError("Dataset has 0 rows.")

    cols = list(df.columns)
    time_col = _find_col(cols, _TIME_CANDIDATES)
    if time_col is None:
        raise ValueError(f"Could not find a timestamp column (expected one of {', '.join(_TIME_CANDIDATES)}).")

    id_col = _find_col(cols, _ID_CANDIDATES)
    load_col = _find_col(cols, _LOAD_CANDIDATES)

    summary = get_statement1_summary()
    if not summary:
        raise RuntimeError("Base Statement 1 summary artifact is missing.")

    booster, profiles_df = _get_booster_and_profiles()
    lgbm_features: list[str] = summary["preprocessing_audit"]["final_lgbm_features"]
    global_slot_ratios = {int(k): float(v) for k, v in (summary.get("global_slot_ratios") or {}).items()}
    hourly_profiles = summary.get("hourly_profiles") or {}
    q10_rel = np.array(hourly_profiles.get("q10_rel") or [-0.15] * 24, dtype=np.float32)
    q90_rel = np.array(hourly_profiles.get("q90_rel") or [0.15] * 24, dtype=np.float32)
    global_mean = float(summary["preprocessing_audit"].get("global_feeder_mean_kwh", 1.0))

    work = pd.DataFrame()
    work["INTERVAL_END_TIME"] = pd.to_datetime(df[time_col], errors="coerce")
    work["METER_CODE"] = df[id_col].astype(str) if id_col else "PORTFOLIO_LOAD"
    if load_col is not None:
        work["actual"] = pd.to_numeric(df[load_col], errors="coerce")
    work = work.dropna(subset=["INTERVAL_END_TIME"]).reset_index(drop=True)
    if work.empty:
        raise ValueError(f"No valid timestamps found in column '{time_col}'.")

    # Strip timezone if tz-aware so local hour/slot extraction works uniformly
    if getattr(work["INTERVAL_END_TIME"].dt, "tz", None) is not None:
        work["INTERVAL_END_TIME"] = work["INTERVAL_END_TIME"].dt.tz_localize(None)

    # Merge historical feeder profiles
    work = work.merge(profiles_df, on="METER_CODE", how="left")

    # For any new/unseen meters in an uploaded labeled dataset or Connector Studio
    # telemetry, derive empirical scale from the meter's own statistics. Because
    # gradient-boosted trees cannot extrapolate beyond their training target range
    # (~0-50 kWh/15-min), unseen meters operating in kW/MW scale are normalized to
    # global_mean for tree inference and rescaled back to native units afterward.
    has_actuals = bool(load_col is not None and int(work["actual"].notna().sum()) > 10)
    work["_output_scale"] = 1.0
    if has_actuals:
        unseen_mask = work["feeder_mean"].isna()
        emp = work.groupby("METER_CODE")["actual"].agg(
            emp_mean="mean", emp_std="std", emp_p75=lambda s: float(np.nanpercentile(s, 75))
        ).reset_index()
        work = work.merge(emp, on="METER_CODE", how="left")
        # Rescale unseen meters whose magnitude sits outside the trained kWh range
        needs_rescale = unseen_mask & (work["emp_mean"].fillna(0.0) > 25.0)
        scale_arr = np.where(
            needs_rescale,
            np.maximum(work["emp_mean"].fillna(global_mean).to_numpy(dtype=np.float64), 1e-6) / max(global_mean, 1e-6),
            1.0,
        )
        work["_output_scale"] = scale_arr
        work["feeder_mean"] = np.where(needs_rescale, global_mean, work["feeder_mean"].fillna(work["emp_mean"]))
        work["feeder_std"] = np.where(
            needs_rescale,
            work["emp_std"].fillna(0.0) / np.maximum(scale_arr, 1e-6),
            work["feeder_std"].fillna(work["emp_std"].fillna(0.0)),
        )
        work["feeder_p75"] = work["feeder_p75"].fillna(work["emp_p75"])
        work["feeder_recent_mean"] = np.where(needs_rescale, global_mean, work["feeder_recent_mean"].fillna(work["emp_mean"]))

    ts = work["INTERVAL_END_TIME"]
    hour = ts.dt.hour.astype(np.int16)
    minute = ts.dt.minute.astype(np.int16)
    slot = (hour * 4 + minute // 15).astype(np.int16)
    dow = ts.dt.day_of_week.astype(np.int8)
    doy = ts.dt.day_of_year.astype(np.int16)
    month = ts.dt.month.astype(np.int8)
    is_wknd = (dow >= 5).astype(np.int8)
    is_hol = ts.dt.strftime("%Y-%m-%d").isin(ODISHA_HOLIDAYS).astype(np.int8)
    season = np.where(month.isin([12, 1, 2]), 0, np.where(month.isin([3, 4, 5, 6]), 1, np.where(month.isin([7, 8, 9]), 2, 3))).astype(np.int8)

    work["slot_of_day"] = slot
    work["day_of_week"] = dow
    work["is_weekend"] = is_wknd
    work["is_holiday"] = is_hol
    work["is_evening_peak"] = hour.isin([18, 19, 20, 21]).astype(np.int8)
    work["is_morning_peak"] = hour.isin([8, 9, 10]).astype(np.int8)
    work["day_of_year"] = doy
    work["season_id"] = season

    h_angle = 2.0 * np.pi * slot / 96.0
    for k in (1, 2, 3):
        work[f"sin_h{k}"] = np.sin(k * h_angle).astype(np.float32)
        work[f"cos_h{k}"] = np.cos(k * h_angle).astype(np.float32)
    doy_angle = 2.0 * np.pi * doy / 365.25
    work["sin_doy1"] = np.sin(doy_angle).astype(np.float32)
    work["cos_doy1"] = np.cos(doy_angle).astype(np.float32)

    fmean = work["feeder_mean"].fillna(global_mean).to_numpy(dtype=np.float32)
    fstd = work["feeder_std"].fillna(0.0).to_numpy(dtype=np.float32)
    frecent = work["feeder_recent_mean"].fillna(global_mean).to_numpy(dtype=np.float32)
    slot_ratio = slot.map(global_slot_ratios).fillna(1.0).to_numpy(dtype=np.float32)

    work["multiplying_factor"] = work["multiplying_factor"].fillna(1.0).astype(np.float32)
    work["circle_id"] = work["circle_id"].fillna(-1).astype(np.int16)
    work["division_id"] = work["division_id"].fillna(-1).astype(np.int16)
    work["feeder_cv"] = np.clip(fstd / np.maximum(fmean, 0.05), 0.0, 5.0).astype(np.float32)
    work["recent_ratio"] = np.clip(frecent / np.maximum(fmean, 0.05), 0.2, 3.0).astype(np.float32)
    work["slot_shape_ratio"] = slot_ratio
    work["expected_baseline_kwh"] = (fmean * slot_ratio * work["recent_ratio"].to_numpy()).astype(np.float32)

    # LIVE LightGBM prediction (rescaled back to native units for unseen kW/MW meters)
    X = work[lgbm_features].to_numpy(dtype=np.float32)
    raw_preds = np.clip(booster.predict(X), 0.0, None).astype(np.float64)
    preds = (raw_preds * work["_output_scale"].to_numpy(dtype=np.float64)).astype(np.float32)
    h_idx = hour.to_numpy()
    pred_q10 = np.clip(preds * (1.0 + q10_rel[h_idx]), 0.0, None)
    pred_q90 = np.clip(preds * (1.0 + q90_rel[h_idx]), 0.0, None)

    work["pred_lgbm"] = preds
    work["pred_q10"] = pred_q10
    work["pred_q90"] = pred_q90

    # Aggregate into daily (if span > 5 days) or hourly chart series
    span_days = (ts.max() - ts.min()).total_seconds() / 86400.0
    freq = "D" if span_days > 5 else "h"
    work["bucket"] = ts.dt.floor(freq)
    scale_div = 1000.0 if (load_col is None or "mw" not in load_col.lower()) else 1.0
    unit_label = "MWh" if scale_div == 1000.0 else "MW"

    agg_dict: dict[str, Any] = {
        "lgbm_val": ("pred_lgbm", lambda s: float(s.sum()) / scale_div),
        "q10_val": ("pred_q10", lambda s: float(s.sum()) / scale_div),
        "q90_val": ("pred_q90", lambda s: float(s.sum()) / scale_div),
    }
    if has_actuals:
        agg_dict["actual_val"] = ("actual", lambda s: float(s.sum()) / scale_div)

    grouped = work.groupby("bucket", as_index=False).agg(**agg_dict).sort_values("bucket")
    test_chart_series = []
    for row in grouped.itertuples():
        pt = {
            "date": row.bucket.strftime("%Y-%m-%d" if freq == "D" else "%m-%d %H:%M"),
            "forecast_lgbm_mwh": round(float(row.lgbm_val), 2),
            "q10_mwh": round(float(row.q10_val), 2),
            "q90_mwh": round(float(row.q90_val), 2),
        }
        if has_actuals:
            pt["actual_mwh"] = round(float(row.actual_val), 2)
        test_chart_series.append(pt)

    test_summary = {
        "total_predicted_mwh": round(float(preds.sum()) / scale_div, 2),
        "mean_interval_kwh": round(float(preds.mean()), 4),
        "max_interval_kwh": round(float(preds.max()), 4),
        "unit": unit_label,
        "has_actuals": has_actuals,
        "load_column": load_col,
    }

    # If actual load values exist, compute live WAPE / MPE / Peak WAPE and fresh Test ROC-AUC curve!
    uploaded_metrics = None
    updated_roc = None
    if has_actuals:
        valid_mask = work["actual"].notna() & (work["actual"] >= 0)
        y_true = work.loc[valid_mask, "actual"].to_numpy(dtype=np.float64)
        y_pred = work.loc[valid_mask, "pred_lgbm"].to_numpy(dtype=np.float64)
    else:
        valid_mask = None
        y_true = np.array([], dtype=np.float64)
        y_pred = np.array([], dtype=np.float64)

    if has_actuals and len(y_true) >= 5:
        uploaded_metrics = _compute_metrics(y_true, y_pred)
        pk_mask = work.loc[valid_mask, "is_evening_peak"].to_numpy() == 1
        if np.any(pk_mask):
            pk_m = _compute_metrics(y_true[pk_mask], y_pred[pk_mask])
            uploaded_metrics["peak_wape_pct"] = pk_m["wape_pct"]
            uploaded_metrics["peak_mpe_pct"] = pk_m["mpe_pct"]

        thresh = work.loc[valid_mask, "feeder_p75"].fillna(float(np.percentile(y_true, 75))).to_numpy(dtype=np.float64)
        y_bin = (y_true >= np.maximum(thresh, 0.05)).astype(np.int8)
        score = y_pred / np.maximum(thresh, 0.05)
        test_auc, test_curve = _compute_roc_curve(y_bin, score)

        base_roc = summary.get("roc_auc") or {}
        train_auc = float(base_roc.get("train_auc", 0.82))
        base_curve = base_roc.get("curve") or []
        roc_chart = [
            {
                "fpr": tc["fpr"],
                "train_tpr": base_curve[i]["train_tpr"] if i < len(base_curve) else tc["fpr"],
                "test_tpr": tc["tpr"],
                "baseline_tpr": tc["fpr"],
            }
            for i, tc in enumerate(test_curve)
        ]
        updated_roc = {
            "event_definition": f"High-Demand Peak Event (actual {load_col} >= per-meter 75th percentile)",
            "train_auc": train_auc,
            "test_auc": test_auc,
            "test_source": f"Uploaded Dataset ({filename})",
            "generalization_gap": round(abs(train_auc - test_auc), 4),
            "curve": roc_chart,
        }

    upload_info = {
        "uploaded": True,
        "filename": filename,
        "source_kind": source_kind,
        "row_count": int(len(work)),
        "n_feeders": int(work["METER_CODE"].nunique()),
        "has_actuals": has_actuals,
        "load_column": load_col,
        "start_time": ts.min().isoformat(),
        "end_time": ts.max().isoformat(),
        "uploaded_by": uploaded_by,
        "uploaded_at": datetime.now(timezone.utc).isoformat(),
    }

    # Persist row-level predictions as compact Parquet for fast CSV / multi-file Excel export
    export_cols = {
        "METER_CODE": work["METER_CODE"],
        "INTERVAL_END_TIME": work["INTERVAL_END_TIME"],
        "forecast_lgbm": work["pred_lgbm"].astype(np.float32),
        "forecast_q10": work["pred_q10"].astype(np.float32),
        "forecast_q90": work["pred_q90"].astype(np.float32),
    }
    if has_actuals:
        export_cols["actual"] = work["actual"].astype(np.float32)
    pd.DataFrame(export_cols).to_parquet(tenant_rows_path(tenant_id), index=False)

    payload = {
        "test_data_info": upload_info,
        "test_summary": test_summary,
        "test_chart_series": test_chart_series,
        "uploaded_metrics": uploaded_metrics,
        "roc_auc": updated_roc,
    }
    tenant_upload_path(tenant_id).write_text(json.dumps(payload), encoding="utf-8")
    return payload


_DEMAND_METRICS = ("demand_kw", "load_kw", "consumption_kwh", "demand_mw", "load_mw")


def refresh_live_forecast_from_telemetry(
    db,
    tenant_id: str,
    *,
    source_label: str = "Connector Studio (live table / stream)",
    triggered_by: str = "connector-poller",
    respect_manual_upload: bool = False,
    max_rows: int = 250_000,
) -> dict | None:
    """Query recent consumer/load Telemetry rows ingested via Connector Studio
    (database table refresh, folder watcher, or streaming telemetry), run live
    LightGBM inference, and update the tenant's Forecasting Dashboard section.

    Returns the live forecast payload if >= 10 demand rows exist, else None."""
    from sqlalchemy import and_, desc, or_, select
    from models.canonical import Asset, Telemetry
    from reo_common.platform_settings import get_or_create_platform_settings

    row = get_or_create_platform_settings(db, tenant_id)
    fc = dict(row.forecast_criteria) if isinstance(row.forecast_criteria, dict) else {}
    existing = fc.get("test_data_upload")
    if respect_manual_upload and isinstance(existing, dict) and existing.get("source_kind") == "upload":
        return None

    stmt = (
        select(
            Telemetry.event_time,
            Asset.name,
            Telemetry.asset_id,
            Telemetry.value,
            Telemetry.metric,
        )
        .join(Asset, Asset.id == Telemetry.asset_id)
        .where(
            Telemetry.tenant_id == tenant_id,
            or_(
                and_(Asset.asset_type == "consumer", Telemetry.metric.in_((*_DEMAND_METRICS, "power_kw"))),
                Telemetry.metric.in_(_DEMAND_METRICS),
            ),
        )
        .order_by(desc(Telemetry.event_time))
        .limit(max_rows)
    )
    records = db.execute(stmt).all()
    if len(records) < 10:
        return None

    # Sort chronologically and build canonical DataFrame for LightGBM scoring
    records.reverse()
    df = pd.DataFrame(
        [
            {
                "interval_end_time": r.event_time,
                "meter_code": r.name or r.asset_id,
                "load_kw": abs(float(r.value)),
            }
            for r in records
        ]
    )

    payload = run_live_forecast_on_dataframe(
        tenant_id=tenant_id,
        df=df,
        filename=source_label,
        uploaded_by=triggered_by,
        source_kind="connector_stream",
    )

    fc["test_data_upload"] = payload["test_data_info"]
    row.forecast_criteria = fc
    row.updated_by = triggered_by
    db.flush()
    return payload


def schedule_stream_forecast_refresh(
    tenant_id: str,
    *,
    source_label: str = "Streaming Telemetry (live)",
    triggered_by: str = "telemetry-consumer",
    min_interval_seconds: float = 30.0,
    respect_manual_upload: bool = True,
    delay_seconds: float = 0.0,
) -> None:
    """Throttled non-blocking refresh of the Forecasting section when new
    streaming demand telemetry lands on Redis Streams."""
    now = time.monotonic()
    with _STREAM_REFRESH_LOCK:
        last = _LAST_STREAM_REFRESH.get(tenant_id, 0.0)
        if now - last < min_interval_seconds:
            return
        _LAST_STREAM_REFRESH[tenant_id] = now

    def _run():
        if delay_seconds > 0:
            time.sleep(delay_seconds)
        from database.connection import SessionLocal, reset_current_tenant, set_current_tenant

        db = SessionLocal()
        token = set_current_tenant(tenant_id)
        try:
            res = refresh_live_forecast_from_telemetry(
                db,
                tenant_id,
                source_label=source_label,
                triggered_by=triggered_by,
                respect_manual_upload=respect_manual_upload,
            )
            if res is not None:
                db.commit()
                log.info(
                    "live forecast refreshed from %s for tenant %s (%d rows)",
                    source_label, tenant_id, res["test_data_info"]["row_count"],
                )
        except Exception:
            db.rollback()
            log.exception("background live forecast refresh failed for tenant %s", tenant_id)
        finally:
            reset_current_tenant(token)
            db.close()

    threading.Thread(target=_run, name=f"live-fc-{tenant_id[:8]}", daemon=True).start()


def _today_str() -> str:
    return datetime.now().strftime("%Y-%m-%d")


def load_export_dataframe(tenant_id: str, scope: str = "auto") -> tuple[pd.DataFrame, str]:
    """Return `(df, resolved_scope)` for CSV / Excel export.
    - If `scope` is 'test' or ('auto' and uploaded row-level predictions exist), returns
      the full row-level live predictions for the uploaded dataset.
    - Otherwise returns the Statement 1 validation actual-vs-forecast series."""
    rows_p = tenant_rows_path(tenant_id)
    if scope in ("auto", "test") and rows_p.exists():
        return pd.read_parquet(rows_p), "uploaded_test"

    summary = get_statement1_summary() or {}
    val_series = summary.get("val_chart_series") or []
    if not val_series:
        return pd.DataFrame(columns=["timestamp", "actual_kw", "forecast_lgbm_kw", "forecast_ridge_kw", "baseline_stlw_kw"]), "validation"
    return pd.DataFrame(val_series), "validation"


def get_export_meta(tenant_id: str, scope: str = "auto", max_rows_per_excel: int = EXCEL_MAX_DATA_ROWS) -> dict:
    df, resolved = load_export_dataframe(tenant_id, scope=scope)
    n_rows = int(len(df))
    n_parts = max(1, math.ceil(n_rows / max_rows_per_excel)) if n_rows > 0 else 1
    today = _today_str()
    return {
        "scope": resolved,
        "row_count": n_rows,
        "excel_max_rows_per_file": max_rows_per_excel,
        "excel_parts": n_parts,
        "csv_filename": f"{today}_1.csv",
        "excel_filenames": [f"{today}_{i}.xlsx" for i in range(1, n_parts + 1)],
        "excel_zip_filename": f"{today}_forecast_excel.zip",
    }


def _write_df_chunk_to_xlsx(chunk: pd.DataFrame) -> bytes:
    from openpyxl import Workbook

    wb = Workbook(write_only=True)
    ws = wb.create_sheet(title="Forecast")
    ws.append(list(chunk.columns))
    # Convert timestamps to ISO strings so openpyxl write_only handles them cleanly & fast
    out = chunk.copy()
    for col in out.columns:
        if pd.api.types.is_datetime64_any_dtype(out[col]):
            out[col] = out[col].dt.strftime("%Y-%m-%d %H:%M:%S")
    for row in out.itertuples(index=False, name=None):
        ws.append(list(row))
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def export_forecast_file(
    tenant_id: str,
    *,
    fmt: str,
    scope: str = "auto",
    part: int | None = None,
    max_rows_per_excel: int = EXCEL_MAX_DATA_ROWS,
) -> tuple[bytes, str, str]:
    """Return `(content_bytes, media_type, download_filename)` following the
    `<Today's_Date>_<File_No.>` naming convention. Splits Excel automatically
    into multiple `<Today's_Date>_<File_No.>.xlsx` files (or serves a specific
    `part`) whenever row count exceeds `max_rows_per_excel`."""
    df, _ = load_export_dataframe(tenant_id, scope=scope)
    today = _today_str()
    fmt_l = fmt.lower().strip()

    if fmt_l == "csv":
        buf = io.BytesIO()
        df.to_csv(buf, index=False)
        return buf.getvalue(), "text/csv; charset=utf-8", f"{today}_1.csv"

    if fmt_l not in ("xlsx", "excel"):
        raise ValueError("Unsupported format. Use 'csv' or 'xlsx'.")

    n_rows = len(df)
    n_parts = max(1, math.ceil(n_rows / max_rows_per_excel)) if n_rows > 0 else 1

    if part is not None:
        if part < 1 or part > n_parts:
            raise ValueError(f"Requested part {part} out of range (1..{n_parts}).")
        start = (part - 1) * max_rows_per_excel
        end = min(n_rows, part * max_rows_per_excel)
        xlsx_bytes = _write_df_chunk_to_xlsx(df.iloc[start:end])
        return (
            xlsx_bytes,
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            f"{today}_{part}.xlsx",
        )

    if n_parts == 1:
        xlsx_bytes = _write_df_chunk_to_xlsx(df)
        return (
            xlsx_bytes,
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            f"{today}_1.xlsx",
        )

    # Multiple Excel files needed -> package <Today's_Date>_1.xlsx .. <Today's_Date>_N.xlsx in a ZIP
    zip_buf = io.BytesIO()
    with zipfile.ZipFile(zip_buf, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
        for i in range(1, n_parts + 1):
            start = (i - 1) * max_rows_per_excel
            end = min(n_rows, i * max_rows_per_excel)
            part_bytes = _write_df_chunk_to_xlsx(df.iloc[start:end])
            zf.writestr(f"{today}_{i}.xlsx", part_bytes)
    return zip_buf.getvalue(), "application/zip", f"{today}_forecast_excel.zip"
