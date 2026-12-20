"""Runtime loader for the Statement 1 (TPCODL 11 kV Feeder) trained forecasting
artifacts (`platform/models_artifacts/statement1_summary.json`).

Zero heavy runtime dependencies (stdlib only) so backend, policy/optimizer, and
agent workers can all read KPIs (WAPE, MPE, MAE, RMSE) and serve empirical
diurnal demand forecasts calibrated on the 45M-row Statement 1 dataset.
"""

from __future__ import annotations

import json
import os
from datetime import datetime
from pathlib import Path
from typing import Any

STATEMENT1_MODEL_VERSION = "lgbm-statement1-v1"

# Default artifact path relative to repository root (/.../platform/models_artifacts/)
_DEFAULT_ARTIFACT_DIR = Path(__file__).resolve().parents[3] / "models_artifacts"

_cache: dict[str, Any] = {"path": None, "mtime": None, "data": None}


def _summary_path() -> Path:
    env_dir = os.environ.get("REO_MODELS_ARTIFACTS_DIR")
    base = Path(env_dir) if env_dir else _DEFAULT_ARTIFACT_DIR
    return base / "statement1_summary.json"


def get_statement1_summary() -> dict[str, Any] | None:
    """Return parsed `statement1_summary.json` (cached by mtime), or None if not trained yet."""
    path = _summary_path()
    if not path.exists():
        return None
    mtime = path.stat().st_mtime
    if _cache["path"] == str(path) and _cache["mtime"] == mtime and _cache["data"] is not None:
        return _cache["data"]
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None
    _cache["path"] = str(path)
    _cache["mtime"] = mtime
    _cache["data"] = data
    return data


def predict_demand_with_band(
    rated_kw: float,
    valid_time: datetime,
    *,
    band_scale: float = 1.0,
    lead_hours: float = 1.0,
) -> tuple[float, float, float] | None:
    """Return `(q10_kw, q50_kw, q90_kw)` for a consumer asset using the
    Statement 1 LightGBM-trained weekday/weekend diurnal profile and empirical
    validation residual quantiles. Returns None if no trained artifact exists."""
    summary = get_statement1_summary()
    if not summary:
        return None
    profiles = summary.get("hourly_profiles") or {}
    weekday = profiles.get("weekday")
    weekend = profiles.get("weekend")
    q10_rel = profiles.get("q10_rel")
    q90_rel = profiles.get("q90_rel")
    if not (weekday and weekend and len(weekday) == 24 and len(weekend) == 24):
        return None

    h = valid_time.hour % 24
    h_next = (h + 1) % 24
    frac = valid_time.minute / 60.0
    curve = weekend if valid_time.weekday() >= 5 else weekday
    shape = curve[h] * (1.0 - frac) + curve[h_next] * frac
    # Scale to consumer rated capacity (empirical peak is ~0.82 of rated capacity)
    q50 = max(0.0, rated_kw * min(1.0, max(0.05, shape * 0.85)))

    widen = band_scale * (1.0 + 0.015 * max(0.0, lead_hours - 1.0))
    low_r = float(q10_rel[h]) if q10_rel and len(q10_rel) == 24 else -0.12
    high_r = float(q90_rel[h]) if q90_rel and len(q90_rel) == 24 else 0.12
    q10 = max(0.0, q50 * (1.0 + min(low_r, -0.02) * widen))
    q90 = max(q50, q50 * (1.0 + max(high_r, 0.02) * widen))
    return q10, q50, q90


def get_forecast_kpi_snapshot(
    *,
    wape_alert_threshold: float = 25.0,
    mpe_abs_alert_threshold: float = 10.0,
) -> dict[str, Any]:
    """Compact KPI & risk-gate summary injected into Decision records and
    agent EvidenceBundles."""
    summary = get_statement1_summary()
    if not summary:
        return {
            "available": False,
            "model_version": "baseline-v1",
            "wape_pct": None,
            "mpe_pct": None,
            "weighted_mpe_pct": None,
            "peak_wape_pct": None,
            "mae_kwh": None,
            "improvement_vs_baseline_pct": None,
            "high_error_risk": False,
            "gate_reasons": [],
        }

    lgbm = (summary.get("models") or {}).get("lightgbm") or {}
    wape = lgbm.get("wape_pct")
    mpe = lgbm.get("mpe_pct")
    weighted_mpe = lgbm.get("weighted_mpe_pct")
    peak_wape = lgbm.get("peak_wape_pct")

    reasons: list[str] = []
    if wape is not None and wape > wape_alert_threshold:
        reasons.append(f"Forecast WAPE ({wape:.2f}%) exceeds {wape_alert_threshold:.1f}% threshold")
    if mpe is not None and abs(mpe) > mpe_abs_alert_threshold:
        reasons.append(f"Forecast MPE bias ({mpe:+.2f}%) exceeds ±{mpe_abs_alert_threshold:.1f}% threshold")
    if peak_wape is not None and peak_wape > (wape_alert_threshold + 4.0):
        reasons.append(f"Peak-hour WAPE ({peak_wape:.2f}%) exceeds {wape_alert_threshold + 4.0:.1f}% threshold")

    return {
        "available": True,
        "dataset": summary.get("dataset"),
        "primary_model": summary.get("primary_model"),
        "model_version": STATEMENT1_MODEL_VERSION,
        "trained_at": summary.get("trained_at"),
        "wape_pct": wape,
        "mpe_pct": mpe,
        "weighted_mpe_pct": weighted_mpe,
        "peak_wape_pct": peak_wape,
        "mae_kwh": lgbm.get("mae_kwh"),
        "rmse_kwh": lgbm.get("rmse_kwh"),
        "improvement_vs_baseline_pct": lgbm.get("improvement_vs_baseline_pct"),
        "high_error_risk": len(reasons) > 0,
        "gate_reasons": reasons,
    }
