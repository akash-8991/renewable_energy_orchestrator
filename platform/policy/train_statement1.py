"""End-to-end ML Forecasting Pipeline for Statement 1
(TPCODL 11 kV Feeder 15-Minute Load Survey, ~1,435 feeders, ~45M rows).

Includes all 5 formal ML model-building stages:
  1. Data Pre-processing:
     - Missing value & negative reading audit + cold-start imputation
     - Meter-off / zero-voltage outage filtering (VR=VY=VB=0) for clean training profiles
     - Per-feeder outlier detection & winsorization (max(P99.5, Q75 + 3*IQR)) on Train only
     - Multi-collinearity analysis (Pearson |r| > 0.90 & iterative VIF > 10 pruning)
  2. Feature Engineering:
     - Calendar, cyclical Fourier harmonics, Odisha public holidays/festivals,
       Odisha seasonal regimes, morning/evening peak flags
     - Orthogonalized per-feeder scale, volatility (CV), recent momentum, and
       15-min / weekday-weekend diurnal shape ratios
  3. Data Preparation:
     - Strict chronological split (Train: Oct '25-Jul '26 | Val: Aug-Sep '26 | Test: Oct '26)
     - Zero leakage: feeder profiles, outlier fences, and z-score scalers fit strictly on Train
  4. Hyperparameter Finetuning (Train + Validation):
     - Ridge Regression: L2 alpha grid search on VIF-pruned standardized features
     - LightGBM: 5-config grid search (Huber / L1 / L2, leaves, regularization) with early stopping
     - Benchmarked against Same-Time-Last-Week (STLW) persistence baseline
  5. Final Refit (Train + Val) & Test Set Scoring:
     - Refit winning LightGBM & Ridge models on combined Train+Val at tuned hyperparameters
     - Generate all 3,771,493 predictions for Oct 2026 with calibrated q10/q90 bands
"""

from __future__ import annotations

import json
import time
from datetime import datetime, timezone
from pathlib import Path

import duckdb
import lightgbm as lgb
import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[2]
DATA_DIR = ROOT / "statement_1"
ARTIFACT_DIR = ROOT / "platform" / "models_artifacts"
PRED_DIR = DATA_DIR / "predictions"

# Major Odisha & Indian public holidays / festivals in 2025-2026 (IST dates)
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

# Full candidate numeric feature pool before multi-collinearity (Correlation + VIF) check
CANDIDATE_NUMERIC_FEATURES = [
    "slot_of_day",
    "hour",                  # intentionally included to verify VIF/corr pruning vs slot_of_day
    "day_of_week",
    "is_weekend",
    "is_holiday",
    "is_evening_peak",
    "is_morning_peak",
    "month",                 # intentionally included to verify VIF/corr pruning vs day_of_year
    "day_of_year",
    "season_id",
    "sin_h1", "cos_h1", "sin_h2", "cos_h2", "sin_h3", "cos_h3",
    "sin_doy1", "cos_doy1",
    "multiplying_factor",
    "feeder_mean",
    "feeder_std",            # collinear with feeder_mean
    "feeder_p90",            # collinear with feeder_mean
    "feeder_cv",             # orthogonalized volatility (std / mean)
    "feeder_recent_mean",    # collinear with feeder_mean
    "recent_ratio",          # orthogonalized momentum (recent / mean)
    "feeder_slot_mean",      # collinear with expected_baseline_kwh
    "feeder_hour_wk_mean",   # collinear with feeder_slot_mean
    "slot_shape_ratio",      # orthogonalized 15-min diurnal shape
    "hour_wk_shape_ratio",   # orthogonalized weekday/weekend hourly shape
    "expected_baseline_kwh", # composite multiplicative baseline
]

CATEGORICAL_FEATURES = ["circle_id", "division_id"]


def compute_metrics(y_true: np.ndarray, y_pred: np.ndarray, eps: float = 0.05) -> dict:
    y_true = np.asarray(y_true, dtype=np.float64)
    y_pred = np.clip(np.asarray(y_pred, dtype=np.float64), 0.0, None)
    err = y_true - y_pred
    abs_err = np.abs(err)
    sum_true = float(np.sum(np.abs(y_true)))
    wape = (float(np.sum(abs_err)) / sum_true * 100.0) if sum_true > 1e-9 else 0.0
    mask = y_true >= eps
    if np.any(mask):
        raw_mpe = float(np.mean((y_true[mask] - y_pred[mask]) / y_true[mask]) * 100.0)
        pct_err = np.clip((y_true[mask] - y_pred[mask]) / y_true[mask], -5.0, 5.0)
        mpe_trimmed = float(np.mean(pct_err) * 100.0)
    else:
        raw_mpe = 0.0
        mpe_trimmed = 0.0
    weighted_mpe = (float(np.sum(err)) / sum_true * 100.0) if sum_true > 1e-9 else 0.0
    mae = float(np.mean(abs_err))
    rmse = float(np.sqrt(np.mean(err ** 2)))
    return {
        "wape_pct": round(wape, 2),
        "mpe_pct": round(mpe_trimmed, 2),
        "raw_mpe_pct": round(raw_mpe, 2),
        "weighted_mpe_pct": round(weighted_mpe, 2),
        "mae_kwh": round(mae, 4),
        "rmse_kwh": round(rmse, 4),
        "n_rows": int(len(y_true)),
    }


def add_engineered_features(
    df: pd.DataFrame,
    circle_map: dict[str, int],
    division_map: dict[str, int],
    global_mean: float,
) -> pd.DataFrame:
    ts = pd.to_datetime(df["INTERVAL_END_TIME"])
    hour = ts.dt.hour.astype(np.int16)
    minute = ts.dt.minute.astype(np.int16)
    slot = (hour * 4 + minute // 15).astype(np.int16)
    dow = ts.dt.day_of_week.astype(np.int8)
    doy = ts.dt.day_of_year.astype(np.int16)
    month = ts.dt.month.astype(np.int8)
    is_wknd = (dow >= 5).astype(np.int8)
    date_str = ts.dt.strftime("%Y-%m-%d")
    is_hol = date_str.isin(ODISHA_HOLIDAYS).astype(np.int8)

    # Odisha seasonal regimes: 0=winter(Dec-Feb), 1=summer(Mar-Jun), 2=monsoon(Jul-Sep), 3=post-monsoon(Oct-Nov)
    season = np.where(month.isin([12, 1, 2]), 0, np.where(month.isin([3, 4, 5, 6]), 1, np.where(month.isin([7, 8, 9]), 2, 3))).astype(np.int8)

    df["slot_of_day"] = slot
    df["hour"] = hour
    df["day_of_week"] = dow
    df["is_weekend"] = is_wknd
    df["is_holiday"] = is_hol
    df["is_evening_peak"] = hour.isin([18, 19, 20, 21]).astype(np.int8)
    df["is_morning_peak"] = hour.isin([8, 9, 10]).astype(np.int8)
    df["month"] = month
    df["day_of_year"] = doy
    df["season_id"] = season

    h_angle = 2.0 * np.pi * slot / 96.0
    for k in (1, 2, 3):
        df[f"sin_h{k}"] = np.sin(k * h_angle).astype(np.float32)
        df[f"cos_h{k}"] = np.cos(k * h_angle).astype(np.float32)
    doy_angle = 2.0 * np.pi * doy / 365.25
    df["sin_doy1"] = np.sin(doy_angle).astype(np.float32)
    df["cos_doy1"] = np.cos(doy_angle).astype(np.float32)

    df["circle_id"] = df["circle"].map(circle_map).fillna(-1).astype(np.int16)
    df["division_id"] = df["division"].map(division_map).fillna(-1).astype(np.int16)

    # Cold-start imputation for unseen feeders
    fmean = np.where(df["feeder_mean"] > 1e-6, df["feeder_mean"], global_mean).astype(np.float32)
    df["feeder_mean"] = fmean
    df["feeder_cv"] = np.clip(df["feeder_std"] / np.maximum(fmean, 0.05), 0.0, 5.0).astype(np.float32)
    df["recent_ratio"] = np.clip(df["feeder_recent_mean"] / np.maximum(fmean, 0.05), 0.2, 3.0).astype(np.float32)
    df["slot_shape_ratio"] = np.clip(df["feeder_slot_mean"] / np.maximum(fmean, 0.05), 0.0, 3.5).astype(np.float32)
    df["hour_wk_shape_ratio"] = np.clip(df["feeder_hour_wk_mean"] / np.maximum(fmean, 0.05), 0.0, 3.5).astype(np.float32)
    df["expected_baseline_kwh"] = (fmean * df["slot_shape_ratio"] * df["recent_ratio"]).astype(np.float32)
    return df


def compute_vif(X: np.ndarray, cols: list[str]) -> dict[str, float]:
    """Compute Variance Inflation Factor (VIF) for each column using the inverse
    correlation matrix (fast & exact for standardized numeric features)."""
    corr = np.corrcoef(X, rowvar=False)
    corr = np.nan_to_num(corr, nan=0.0)
    # Small ridge diagonal only for numerical invertibility when rank-deficient
    inv_corr = np.linalg.pinv(corr + np.eye(len(cols)) * 1e-8)
    vifs = np.diag(inv_corr)
    return {c: round(float(max(1.0, v)), 2) for c, v in zip(cols, vifs)}


def run_multicollinearity_pruning(
    df: pd.DataFrame,
    candidate_cols: list[str],
    corr_threshold: float = 0.90,
    vif_threshold: float = 10.0,
) -> tuple[list[str], dict]:
    """Check pairwise Pearson correlation and iterative VIF on a 200k-row
    training subsample, dropping redundant collinear features."""
    sub = df[candidate_cols].sample(n=min(200_000, len(df)), random_state=42).to_numpy(dtype=np.float64)
    # Drop any near-constant columns first
    stds = sub.std(axis=0)
    active = [c for c, s in zip(candidate_cols, stds) if s > 1e-8]
    active_idx = [candidate_cols.index(c) for c in active]
    X_init = sub[:, active_idx]

    vifs_before = compute_vif(X_init, active)
    max_vif_before = max(vifs_before.values()) if vifs_before else 1.0

    # Preferred domain features to keep when two features are collinear
    keep_priority = {
        "expected_baseline_kwh": 100,
        "feeder_mean": 95,
        "slot_shape_ratio": 90,
        "hour_wk_shape_ratio": 88,
        "recent_ratio": 86,
        "feeder_cv": 85,
        "slot_of_day": 80,
        "day_of_year": 78,
        "sin_h1": 75, "cos_h1": 75, "sin_h2": 74, "cos_h2": 74, "sin_h3": 73, "cos_h3": 73,
        "sin_doy1": 72, "cos_doy1": 72,
    }

    dropped: list[dict] = []
    # Step A: Pairwise correlation pruning (|r| > corr_threshold)
    while True:
        idx = [candidate_cols.index(c) for c in active]
        corr_mat = np.abs(np.corrcoef(sub[:, idx], rowvar=False))
        np.fill_diagonal(corr_mat, 0.0)
        max_r = float(np.nanmax(corr_mat))
        if max_r <= corr_threshold:
            break
        i, j = np.unravel_index(int(np.nanargmax(corr_mat)), corr_mat.shape)
        c1, c2 = active[i], active[j]
        # Drop the lower-priority feature
        drop_col = c2 if keep_priority.get(c1, 50) >= keep_priority.get(c2, 50) else c1
        kept_col = c1 if drop_col == c2 else c2
        active.remove(drop_col)
        dropped.append({"feature": drop_col, "reason": f"|r|={max_r:.3f} with {kept_col}"})

    # Step B: Iterative VIF pruning (VIF > vif_threshold)
    while len(active) > 5:
        idx = [candidate_cols.index(c) for c in active]
        vifs = compute_vif(sub[:, idx], active)
        worst_col = max(vifs, key=lambda c: vifs[c])
        if vifs[worst_col] <= vif_threshold:
            break
        # If worst_col is a protected high-priority feature, pick highest-VIF non-protected if any > threshold
        candidates_above = [c for c, v in vifs.items() if v > vif_threshold]
        non_protected = [c for c in candidates_above if keep_priority.get(c, 50) < 85]
        drop_col = max(non_protected, key=lambda c: vifs[c]) if non_protected else worst_col
        active.remove(drop_col)
        dropped.append({"feature": drop_col, "reason": f"VIF={vifs[drop_col]:.1f} > {vif_threshold}"})

    idx_final = [candidate_cols.index(c) for c in active]
    vifs_after = compute_vif(sub[:, idx_final], active)
    max_vif_after = max(vifs_after.values()) if vifs_after else 1.0

    audit = {
        "candidate_count": len(candidate_cols),
        "selected_count": len(active),
        "dropped_count": len(dropped),
        "corr_threshold": corr_threshold,
        "vif_threshold": vif_threshold,
        "max_vif_before": max_vif_before,
        "max_vif_after": max_vif_after,
        "dropped_features": dropped,
        "selected_vifs": vifs_after,
    }
    return active, audit


def build_clean_profile_tables(con: duckdb.DuckDBPyConnection, source_sql: str, recent_cutoff: str) -> dict:
    """Compute per-feeder outlier fences (max(P99.5, Q75 + 3*IQR)) and clean
    diurnal profiles while auditing missing, negative, and meter-off outage rows."""
    stats_row = con.execute(f"""
        SELECT
            COUNT(*) AS total_rows,
            SUM(CASE WHEN "Int-kWh-I" IS NULL THEN 1 ELSE 0 END) AS null_target_rows,
            SUM(CASE WHEN "Int-kWh-I" < 0 THEN 1 ELSE 0 END) AS neg_target_rows,
            SUM(CASE WHEN "Int-kWh-I" = 0 AND COALESCE(VR, 0) <= 0 AND COALESCE(VY, 0) <= 0 AND COALESCE(VB, 0) <= 0 THEN 1 ELSE 0 END) AS meter_off_outage_rows
        FROM ({source_sql}) t
    """).fetchone()

    # Step 1a: Per-feeder outlier upper fence (computed strictly on valid non-outage rows)
    con.execute(f"""
        CREATE OR REPLACE TEMP TABLE feeder_fences AS
        SELECT
            METER_CODE,
            QUANTILE_CONT("Int-kWh-I", 0.25) AS q25,
            QUANTILE_CONT("Int-kWh-I", 0.75) AS q75,
            QUANTILE_CONT("Int-kWh-I", 0.995) AS p995,
            GREATEST(
                QUANTILE_CONT("Int-kWh-I", 0.995),
                QUANTILE_CONT("Int-kWh-I", 0.75) + 3.0 * (QUANTILE_CONT("Int-kWh-I", 0.75) - QUANTILE_CONT("Int-kWh-I", 0.25)),
                0.5
            ) AS upper_fence
        FROM ({source_sql}) t
        WHERE "Int-kWh-I" IS NOT NULL
          AND "Int-kWh-I" >= 0
          AND NOT ("Int-kWh-I" = 0 AND COALESCE(VR, 0) <= 0 AND COALESCE(VY, 0) <= 0 AND COALESCE(VB, 0) <= 0)
        GROUP BY METER_CODE
    """)

    # Count how many training rows exceed the per-feeder outlier fence
    outlier_count = con.execute(f"""
        SELECT COUNT(*)
        FROM ({source_sql}) t
        JOIN feeder_fences ff ON t.METER_CODE = ff.METER_CODE
        WHERE t."Int-kWh-I" > ff.upper_fence
    """).fetchone()[0]

    # Step 1b: Build clean, winsorized per-feeder profiles
    con.execute(f"""
        CREATE OR REPLACE TEMP TABLE feeder_stats AS
        SELECT
            t.METER_CODE,
            AVG(LEAST(t."Int-kWh-I", ff.upper_fence)) AS feeder_mean,
            COALESCE(STDDEV_SAMP(LEAST(t."Int-kWh-I", ff.upper_fence)), 0.0) AS feeder_std,
            QUANTILE_CONT(LEAST(t."Int-kWh-I", ff.upper_fence), 0.90) AS feeder_p90,
            AVG(CASE WHEN t.INTERVAL_END_TIME >= TIMESTAMP '{recent_cutoff}' THEN LEAST(t."Int-kWh-I", ff.upper_fence) END) AS feeder_recent_mean,
            MAX(ff.upper_fence) AS upper_fence
        FROM ({source_sql}) t
        JOIN feeder_fences ff ON t.METER_CODE = ff.METER_CODE
        WHERE t."Int-kWh-I" IS NOT NULL
          AND t."Int-kWh-I" >= 0
          AND NOT (t."Int-kWh-I" = 0 AND COALESCE(t.VR, 0) <= 0 AND COALESCE(t.VY, 0) <= 0 AND COALESCE(t.VB, 0) <= 0)
        GROUP BY t.METER_CODE
    """)

    con.execute(f"""
        CREATE OR REPLACE TEMP TABLE feeder_hour_wk AS
        SELECT
            t.METER_CODE,
            EXTRACT(HOUR FROM t.INTERVAL_END_TIME)::INT AS hour,
            CASE WHEN EXTRACT(ISODOW FROM t.INTERVAL_END_TIME) >= 6 THEN 1 ELSE 0 END AS is_weekend,
            AVG(LEAST(t."Int-kWh-I", ff.upper_fence)) AS feeder_hour_wk_mean
        FROM ({source_sql}) t
        JOIN feeder_fences ff ON t.METER_CODE = ff.METER_CODE
        WHERE t."Int-kWh-I" IS NOT NULL
          AND t."Int-kWh-I" >= 0
          AND NOT (t."Int-kWh-I" = 0 AND COALESCE(t.VR, 0) <= 0 AND COALESCE(t.VY, 0) <= 0 AND COALESCE(t.VB, 0) <= 0)
        GROUP BY 1, 2, 3
    """)

    con.execute(f"""
        CREATE OR REPLACE TEMP TABLE feeder_slot AS
        SELECT
            t.METER_CODE,
            (EXTRACT(HOUR FROM t.INTERVAL_END_TIME)::INT * 4 + EXTRACT(MINUTE FROM t.INTERVAL_END_TIME)::INT / 15)::INT AS slot_of_day,
            AVG(LEAST(t."Int-kWh-I", ff.upper_fence)) AS feeder_slot_mean
        FROM ({source_sql}) t
        JOIN feeder_fences ff ON t.METER_CODE = ff.METER_CODE
        WHERE t."Int-kWh-I" IS NOT NULL
          AND t."Int-kWh-I" >= 0
          AND NOT (t."Int-kWh-I" = 0 AND COALESCE(t.VR, 0) <= 0 AND COALESCE(t.VY, 0) <= 0 AND COALESCE(t.VB, 0) <= 0)
        GROUP BY 1, 2
    """)

    global_mean = float(con.execute("SELECT AVG(feeder_mean) FROM feeder_stats").fetchone()[0] or 1.0)
    total_rows = int(stats_row[0])
    return {
        "total_train_rows": total_rows,
        "null_target_rows": int(stats_row[1]),
        "negative_target_rows": int(stats_row[2]),
        "meter_off_outage_rows_excluded_from_train": int(stats_row[3]),
        "meter_off_outage_pct": round(int(stats_row[3]) / max(total_rows, 1) * 100.0, 2),
        "outlier_rows_winsorized": int(outlier_count),
        "outlier_winsorized_pct": round(int(outlier_count) / max(total_rows, 1) * 100.0, 2),
        "outlier_method": "Per-feeder upper winsorization at max(P99.5, Q75 + 3.0*IQR)",
        "global_feeder_mean_kwh": round(global_mean, 4),
    }


def query_enriched(
    con: duckdb.DuckDBPyConnection,
    source_glob: str,
    master_path: str,
    *,
    sample_pct: float | None = None,
    include_target: bool = True,
    winsorize_target: bool = False,
    exclude_meter_off: bool = False,
) -> pd.DataFrame:
    sample_clause = f"USING SAMPLE {sample_pct} PERCENT (bernoulli, 42)" if sample_pct else ""
    if include_target:
        target_expr = 'LEAST(s."Int-kWh-I", COALESCE(fs.upper_fence, s."Int-kWh-I"))' if winsorize_target else 's."Int-kWh-I"'
        target_col = f"{target_expr} AS target,"
        filters = ['s."Int-kWh-I" IS NOT NULL', 's."Int-kWh-I" >= 0']
        if exclude_meter_off:
            filters.append('NOT (s."Int-kWh-I" = 0 AND COALESCE(s.VR, 0) <= 0 AND COALESCE(s.VY, 0) <= 0 AND COALESCE(s.VB, 0) <= 0)')
        where_clause = "WHERE " + " AND ".join(filters)
    else:
        target_col = ""
        where_clause = ""

    sql = f"""
        SELECT
            s.METER_CODE,
            s.INTERVAL_END_TIME,
            {target_col}
            COALESCE(m.circle, 'UNKNOWN') AS circle,
            COALESCE(m.division, 'UNKNOWN') AS division,
            COALESCE(m.multiplying_factor, 1)::DOUBLE AS multiplying_factor,
            COALESCE(fs.feeder_mean, 0.0)::DOUBLE AS feeder_mean,
            COALESCE(fs.feeder_std, 0.0)::DOUBLE AS feeder_std,
            COALESCE(fs.feeder_p90, 0.0)::DOUBLE AS feeder_p90,
            COALESCE(fs.feeder_recent_mean, fs.feeder_mean, 0.0)::DOUBLE AS feeder_recent_mean,
            COALESCE(fhw.feeder_hour_wk_mean, fs.feeder_mean, 0.0)::DOUBLE AS feeder_hour_wk_mean,
            COALESCE(fsl.feeder_slot_mean, fs.feeder_mean, 0.0)::DOUBLE AS feeder_slot_mean
        FROM (SELECT * FROM read_parquet('{source_glob}') {sample_clause}) s
        LEFT JOIN read_parquet('{master_path}') m
            ON s.METER_CODE = m.METER_CODE
        LEFT JOIN feeder_stats fs
            ON s.METER_CODE = fs.METER_CODE
        LEFT JOIN feeder_hour_wk fhw
            ON s.METER_CODE = fhw.METER_CODE
           AND EXTRACT(HOUR FROM s.INTERVAL_END_TIME)::INT = fhw.hour
           AND (CASE WHEN EXTRACT(ISODOW FROM s.INTERVAL_END_TIME) >= 6 THEN 1 ELSE 0 END) = fhw.is_weekend
        LEFT JOIN feeder_slot fsl
            ON s.METER_CODE = fsl.METER_CODE
           AND (EXTRACT(HOUR FROM s.INTERVAL_END_TIME)::INT * 4 + EXTRACT(MINUTE FROM s.INTERVAL_END_TIME)::INT / 15)::INT = fsl.slot_of_day
        {where_clause}
    """
    return con.execute(sql).df()


def fit_ridge(X: np.ndarray, y: np.ndarray, l2: float) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    mean = X.mean(axis=0)
    std = X.std(axis=0)
    std[std < 1e-8] = 1.0
    Xs = (X - mean) / std
    Xb = np.hstack([np.ones((Xs.shape[0], 1), dtype=np.float64), Xs])
    reg = np.eye(Xb.shape[1], dtype=np.float64) * l2
    reg[0, 0] = 0.0
    coef = np.linalg.solve(Xb.T @ Xb + reg, Xb.T @ y)
    return coef, mean, std


def predict_ridge(X: np.ndarray, coef: np.ndarray, mean: np.ndarray, std: np.ndarray) -> np.ndarray:
    Xs = (X - mean) / std
    Xb = np.hstack([np.ones((Xs.shape[0], 1), dtype=np.float64), Xs])
    return np.clip(Xb @ coef, 0.0, None)


def main():
    t0 = time.time()
    ARTIFACT_DIR.mkdir(parents=True, exist_ok=True)
    PRED_DIR.mkdir(parents=True, exist_ok=True)

    train_glob = str(DATA_DIR / "train" / "feeder_load_survey" / "*.parquet")
    val_glob = str(DATA_DIR / "val" / "feeder_load_survey" / "*.parquet")
    test_path = str(DATA_DIR / "test" / "feeder_load_survey" / "2026-10.parquet")
    master_path = str(DATA_DIR / "reference" / "feeder_master.parquet")

    con = duckdb.connect()
    con.execute("PRAGMA threads=4")

    # =========================================================================
    # STAGE 1: DATA PRE-PROCESSING (Missing, Outages, Outlier Winsorization)
    # =========================================================================
    print("[1/5] Data Pre-processing: auditing missing/outage rows & computing per-feeder outlier fences...")
    preproc_stats = build_clean_profile_tables(
        con,
        f"SELECT METER_CODE, INTERVAL_END_TIME, \"Int-kWh-I\", VR, VY, VB FROM read_parquet('{train_glob}')",
        recent_cutoff="2026-07-01 00:00:00",
    )
    global_mean = preproc_stats["global_feeder_mean_kwh"]
    print(
        f"   Audited {preproc_stats['total_train_rows']:,} train rows: "
        f"null={preproc_stats['null_target_rows']:,}, "
        f"meter-off outages excluded={preproc_stats['meter_off_outage_rows_excluded_from_train']:,} ({preproc_stats['meter_off_outage_pct']}%), "
        f"outliers winsorized={preproc_stats['outlier_rows_winsorized']:,} ({preproc_stats['outlier_winsorized_pct']}%)"
    )

    # =========================================================================
    # STAGE 2 & 3: FEATURE ENGINEERING, MULTI-COLLINEARITY PRUNING & DATA PREP
    # =========================================================================
    print("[2/5] Feature Engineering & Data Preparation (12% clean train sample + full val set)...")
    master_df = con.execute(f"SELECT DISTINCT circle, division FROM read_parquet('{master_path}')").df()
    circle_map = {c: i for i, c in enumerate(sorted(master_df["circle"].dropna().unique()))}
    division_map = {d: i for i, d in enumerate(sorted(master_df["division"].dropna().unique()))}

    train_df = query_enriched(
        con, train_glob, master_path,
        sample_pct=12.0, include_target=True, winsorize_target=True, exclude_meter_off=True,
    )
    # Validation set is NEVER winsorized or filtered for outages — scored on real raw observations!
    val_df = query_enriched(
        con, val_glob, master_path,
        sample_pct=None, include_target=True, winsorize_target=False, exclude_meter_off=False,
    )

    add_engineered_features(train_df, circle_map, division_map, global_mean)
    add_engineered_features(val_df, circle_map, division_map, global_mean)

    print("   Running multi-collinearity check (Pearson |r| > 0.90 & iterative VIF > 10.0)...")
    selected_numeric, vif_audit = run_multicollinearity_pruning(
        train_df, CANDIDATE_NUMERIC_FEATURES, corr_threshold=0.90, vif_threshold=10.0
    )
    lgbm_features = selected_numeric + CATEGORICAL_FEATURES
    print(
        f"   Multi-collinearity pruning: {vif_audit['candidate_count']} -> {vif_audit['selected_count']} numeric features "
        f"(dropped {vif_audit['dropped_count']}, max VIF {vif_audit['max_vif_before']} -> {vif_audit['max_vif_after']})"
    )

    X_train_num = train_df[selected_numeric].to_numpy(dtype=np.float64)
    y_train = train_df["target"].to_numpy(dtype=np.float32)
    X_val_num = val_df[selected_numeric].to_numpy(dtype=np.float64)
    y_val = val_df["target"].to_numpy(dtype=np.float32)

    X_train_lgb = train_df[lgbm_features].to_numpy(dtype=np.float32)
    X_val_lgb = val_df[lgbm_features].to_numpy(dtype=np.float32)
    val_peak_mask = val_df["hour"].isin([18, 19, 20, 21]).to_numpy()
    print(f"   Prepared matrices -> Train: {X_train_lgb.shape}, Val: {X_val_lgb.shape}")

    # =========================================================================
    # STAGE 4: MODEL BUILDING & HYPERPARAMETER FINETUNING (TRAIN + VAL)
    # =========================================================================
    print("[3/5] Evaluating Same-Time-Last-Week (STLW) persistence baseline on validation...")
    stlw_df = con.execute(f"""
        WITH all_hist AS (
            SELECT METER_CODE, INTERVAL_END_TIME, "Int-kWh-I" AS val_kwh
            FROM read_parquet('{train_glob}')
            WHERE INTERVAL_END_TIME >= TIMESTAMP '2026-07-20 00:00:00'
            UNION ALL
            SELECT METER_CODE, INTERVAL_END_TIME, "Int-kWh-I" AS val_kwh
            FROM read_parquet('{val_glob}')
        )
        SELECT
            v.METER_CODE,
            v.INTERVAL_END_TIME,
            v."Int-kWh-I" AS target,
            COALESCE(prev7.val_kwh, prev14.val_kwh, fs.feeder_mean, {global_mean}) AS pred_stlw
        FROM read_parquet('{val_glob}') v
        LEFT JOIN all_hist prev7
            ON v.METER_CODE = prev7.METER_CODE
           AND prev7.INTERVAL_END_TIME = v.INTERVAL_END_TIME - INTERVAL 7 DAYS
        LEFT JOIN all_hist prev14
            ON v.METER_CODE = prev14.METER_CODE
           AND prev14.INTERVAL_END_TIME = v.INTERVAL_END_TIME - INTERVAL 14 DAYS
        LEFT JOIN feeder_stats fs
            ON v.METER_CODE = fs.METER_CODE
        WHERE v."Int-kWh-I" IS NOT NULL AND v."Int-kWh-I" >= 0
    """).df()
    stlw_metrics = compute_metrics(stlw_df["target"].to_numpy(), stlw_df["pred_stlw"].to_numpy())
    stlw_peak_mask = pd.to_datetime(stlw_df["INTERVAL_END_TIME"]).dt.hour.isin([18, 19, 20, 21]).to_numpy()
    stlw_peak_metrics = compute_metrics(stlw_df["target"].to_numpy()[stlw_peak_mask], stlw_df["pred_stlw"].to_numpy()[stlw_peak_mask])
    print(f"   STLW Baseline  -> WAPE: {stlw_metrics['wape_pct']}% | MPE: {stlw_metrics['mpe_pct']}% | MAE: {stlw_metrics['mae_kwh']} kWh")

    print("[4/5] Hyperparameter Finetuning: Ridge Regression (L2 alpha grid) & LightGBM (5-trial grid)...")
    best_ridge_wape = float("inf")
    best_ridge_alpha = 10.0
    best_ridge_pred = None
    ridge_trials = []
    for alpha in (0.1, 1.0, 10.0, 50.0, 200.0, 1000.0):
        coef, r_mean, r_std = fit_ridge(X_train_num, y_train.astype(np.float64), l2=alpha)
        pred_r = predict_ridge(X_val_num, coef, r_mean, r_std)
        rm = compute_metrics(y_val, pred_r)
        ridge_trials.append({"alpha": alpha, **rm})
        if rm["wape_pct"] < best_ridge_wape:
            best_ridge_wape = rm["wape_pct"]
            best_ridge_alpha = alpha
            best_ridge_pred = pred_r

    ridge_metrics = compute_metrics(y_val, best_ridge_pred)
    ridge_peak_metrics = compute_metrics(y_val[val_peak_mask], best_ridge_pred[val_peak_mask])
    print(f"   Ridge (best alpha={best_ridge_alpha}) -> WAPE: {ridge_metrics['wape_pct']}% | MPE: {ridge_metrics['mpe_pct']}% | MAE: {ridge_metrics['mae_kwh']} kWh")

    dtrain = lgb.Dataset(X_train_lgb, label=y_train, feature_name=lgbm_features, categorical_feature=CATEGORICAL_FEATURES, free_raw_data=False)
    dval = lgb.Dataset(X_val_lgb, label=y_val, reference=dtrain, feature_name=lgbm_features, categorical_feature=CATEGORICAL_FEATURES, free_raw_data=False)

    tuning_grid = [
        {"name": "lgbm-l1-63",     "objective": "regression_l1", "num_leaves": 63,  "learning_rate": 0.08, "min_child_samples": 120, "feature_fraction": 0.85, "bagging_fraction": 0.85, "bagging_freq": 1, "reg_alpha": 1.0, "reg_lambda": 5.0},
        {"name": "lgbm-l1-127",    "objective": "regression_l1", "num_leaves": 127, "learning_rate": 0.06, "min_child_samples": 150, "feature_fraction": 0.85, "bagging_fraction": 0.85, "bagging_freq": 1, "reg_alpha": 2.0, "reg_lambda": 10.0},
        {"name": "lgbm-huber-95",  "objective": "huber",         "num_leaves": 95,  "learning_rate": 0.07, "min_child_samples": 120, "feature_fraction": 0.85, "bagging_fraction": 0.85, "bagging_freq": 1, "reg_alpha": 1.0, "reg_lambda": 5.0},
        {"name": "lgbm-huber-159", "objective": "huber",         "num_leaves": 159, "learning_rate": 0.05, "min_child_samples": 200, "feature_fraction": 0.80, "bagging_fraction": 0.85, "bagging_freq": 1, "reg_alpha": 2.0, "reg_lambda": 15.0},
        {"name": "lgbm-l2-95",     "objective": "regression",    "num_leaves": 95,  "learning_rate": 0.06, "min_child_samples": 150, "feature_fraction": 0.85, "bagging_fraction": 0.85, "bagging_freq": 1, "reg_alpha": 1.0, "reg_lambda": 10.0},
    ]

    tuning_results = []
    best_model = None
    best_wape = float("inf")
    best_cfg = None
    best_pred_val = None

    for cfg in tuning_grid:
        params = {k: v for k, v in cfg.items() if k != "name"}
        params.update({"metric": "l1", "verbose": -1, "n_jobs": 4, "seed": 42})
        model = lgb.train(
            params,
            dtrain,
            num_boost_round=320,
            valid_sets=[dval],
            callbacks=[lgb.early_stopping(stopping_rounds=25, verbose=False)],
        )
        preds = np.clip(model.predict(X_val_lgb, num_iteration=model.best_iteration), 0.0, None)
        m = compute_metrics(y_val, preds)
        trial = {
            "name": cfg["name"],
            "objective": cfg["objective"],
            "num_leaves": cfg["num_leaves"],
            "learning_rate": cfg["learning_rate"],
            "min_child_samples": cfg["min_child_samples"],
            "reg_lambda": cfg["reg_lambda"],
            "best_iteration": int(model.best_iteration),
            **m,
        }
        tuning_results.append(trial)
        print(f"   Trial {cfg['name']:15s} (iter={model.best_iteration:3d}) -> WAPE: {m['wape_pct']}% | MPE: {m['mpe_pct']}% | MAE: {m['mae_kwh']} kWh")
        if m["wape_pct"] < best_wape:
            best_wape = m["wape_pct"]
            best_model = model
            best_cfg = cfg
            best_pred_val = preds

    lgbm_metrics = compute_metrics(y_val, best_pred_val)
    lgbm_peak_metrics = compute_metrics(y_val[val_peak_mask], best_pred_val[val_peak_mask])
    improvement_vs_stlw = round((stlw_metrics["wape_pct"] - lgbm_metrics["wape_pct"]) / max(stlw_metrics["wape_pct"], 1e-9) * 100.0, 2)
    improvement_vs_ridge = round((ridge_metrics["wape_pct"] - lgbm_metrics["wape_pct"]) / max(ridge_metrics["wape_pct"], 1e-9) * 100.0, 2)

    # Circle-level breakdown on validation
    val_df["pred_lgbm"] = best_pred_val
    val_df["pred_ridge"] = best_ridge_pred
    circle_breakdown = []
    for circle_name, grp in val_df.groupby("circle"):
        cm = compute_metrics(grp["target"].to_numpy(), grp["pred_lgbm"].to_numpy())
        circle_breakdown.append({
            "circle": str(circle_name),
            "feeders": int(grp["METER_CODE"].nunique()),
            **cm,
        })
    circle_breakdown.sort(key=lambda r: r["wape_pct"])

    # Hourly aggregated validation chart series (Aug 24-30, 2026)
    val_df["ts"] = pd.to_datetime(val_df["INTERVAL_END_TIME"])
    aug_window = val_df[(val_df["ts"] >= "2026-08-24") & (val_df["ts"] < "2026-08-31")].copy()
    aug_window["hour_bucket"] = aug_window["ts"].dt.floor("h")
    val_hourly = (
        aug_window.groupby("hour_bucket", as_index=False)
        .agg(actual_mwh=("target", "sum"), lgbm_mwh=("pred_lgbm", "sum"), ridge_mwh=("pred_ridge", "sum"))
        .sort_values("hour_bucket")
    )
    stlw_df["ts"] = pd.to_datetime(stlw_df["INTERVAL_END_TIME"])
    stlw_aug = stlw_df[(stlw_df["ts"] >= "2026-08-24") & (stlw_df["ts"] < "2026-08-31")].copy()
    stlw_aug["hour_bucket"] = stlw_aug["ts"].dt.floor("h")
    stlw_hourly = stlw_aug.groupby("hour_bucket", as_index=False).agg(baseline_mwh=("pred_stlw", "sum"))
    val_hourly = val_hourly.merge(stlw_hourly, on="hour_bucket", how="left")

    val_chart_series = [
        {
            "timestamp": row.hour_bucket.isoformat(),
            "actual_kw": round(float(row.actual_mwh), 1),
            "forecast_lgbm_kw": round(float(row.lgbm_mwh), 1),
            "forecast_ridge_kw": round(float(row.ridge_mwh), 1),
            "baseline_stlw_kw": round(float(row.baseline_mwh) if pd.notna(row.baseline_mwh) else 0.0, 1),
        }
        for row in val_hourly.itertuples()
    ]

    # Normalized 24-hour weekday/weekend demand profiles & residual q10/q90 ratios for REO live consumer assets
    val_df["residual_rel"] = np.where(val_df["pred_lgbm"] > 0.05, (val_df["target"] - val_df["pred_lgbm"]) / val_df["pred_lgbm"], 0.0)
    hourly_profiles = {"weekday": [], "weekend": [], "q10_rel": [], "q90_rel": []}
    overall_max = float(val_df.groupby("hour")["pred_lgbm"].mean().max()) or 1.0
    for h in range(24):
        wk_val = float(val_df[(val_df["hour"] == h) & (val_df["is_weekend"] == 0)]["pred_lgbm"].mean())
        we_val = float(val_df[(val_df["hour"] == h) & (val_df["is_weekend"] == 1)]["pred_lgbm"].mean())
        res_h = val_df[val_df["hour"] == h]["residual_rel"].to_numpy()
        hourly_profiles["weekday"].append(round(wk_val / overall_max, 4))
        hourly_profiles["weekend"].append(round(we_val / overall_max, 4))
        hourly_profiles["q10_rel"].append(round(float(np.percentile(res_h, 10)), 4) if len(res_h) else -0.15)
        hourly_profiles["q90_rel"].append(round(float(np.percentile(res_h, 90)), 4) if len(res_h) else 0.15)

    # =========================================================================
    # STAGE 5: FINAL REFIT ON TRAIN + VAL & TEST SET SCORING (OCT 2026)
    # =========================================================================
    print("[5/5] Refitting winning LightGBM & Ridge on Train+Val and scoring Test set (Oct 2026, 3.77M rows)...")
    combined_sql = f"""
        SELECT METER_CODE, INTERVAL_END_TIME, "Int-kWh-I", VR, VY, VB FROM read_parquet('{train_glob}')
        UNION ALL
        SELECT METER_CODE, INTERVAL_END_TIME, "Int-kWh-I", VR, VY, VB FROM read_parquet('{val_glob}')
    """
    build_clean_profile_tables(con, combined_sql, recent_cutoff="2026-08-01 00:00:00")

    # Refit winning LightGBM and Ridge on clean Train + Val sample (keeping tuned best_iteration & alpha)
    val_clean_sample = query_enriched(
        con, val_glob, master_path,
        sample_pct=20.0, include_target=True, winsorize_target=True, exclude_meter_off=True,
    )
    add_engineered_features(val_clean_sample, circle_map, division_map, global_mean)

    X_refit_lgb = np.vstack([X_train_lgb, val_clean_sample[lgbm_features].to_numpy(dtype=np.float32)])
    y_refit = np.concatenate([y_train, val_clean_sample["target"].to_numpy(dtype=np.float32)])
    X_refit_num = np.vstack([X_train_num, val_clean_sample[selected_numeric].to_numpy(dtype=np.float64)])

    final_params = {k: v for k, v in best_cfg.items() if k != "name"}
    final_params.update({"metric": "l1", "verbose": -1, "n_jobs": 4, "seed": 42})
    dfull = lgb.Dataset(X_refit_lgb, label=y_refit, feature_name=lgbm_features, categorical_feature=CATEGORICAL_FEATURES)
    final_lgbm = lgb.train(final_params, dfull, num_boost_round=max(30, int(best_model.best_iteration)))
    final_ridge_coef, final_ridge_mean, final_ridge_std = fit_ridge(X_refit_num, y_refit.astype(np.float64), l2=best_ridge_alpha)

    model_path = ARTIFACT_DIR / "statement1_lgbm.txt"
    final_lgbm.save_model(str(model_path))

    # Score full Oct 2026 test set
    test_df = query_enriched(con, test_path, master_path, sample_pct=None, include_target=False)
    add_engineered_features(test_df, circle_map, division_map, global_mean)

    X_test_lgb = test_df[lgbm_features].to_numpy(dtype=np.float32)
    X_test_num = test_df[selected_numeric].to_numpy(dtype=np.float64)
    pred_test_lgbm = np.clip(final_lgbm.predict(X_test_lgb), 0.0, None)
    pred_test_ridge = predict_ridge(X_test_num, final_ridge_coef, final_ridge_mean, final_ridge_std)

    q10_arr = np.array(hourly_profiles["q10_rel"])[test_df["hour"].to_numpy()]
    q90_arr = np.array(hourly_profiles["q90_rel"])[test_df["hour"].to_numpy()]
    pred_test_q10 = np.clip(pred_test_lgbm * (1.0 + q10_arr), 0.0, None)
    pred_test_q90 = np.clip(pred_test_lgbm * (1.0 + q90_arr), 0.0, None)

    out_pred_df = pd.DataFrame({
        "METER_CODE": test_df["METER_CODE"],
        "INTERVAL_END_TIME": test_df["INTERVAL_END_TIME"],
        "pred_Int_kWh_I_lgbm": pred_test_lgbm.astype(np.float32),
        "pred_Int_kWh_I_ridge": pred_test_ridge.astype(np.float32),
        "pred_q10": pred_test_q10.astype(np.float32),
        "pred_q90": pred_test_q90.astype(np.float32),
    })
    pred_out_path = PRED_DIR / "test_2026_10_predictions.parquet"
    out_pred_df.to_parquet(pred_out_path, index=False)

    # Daily aggregated test forecast series (Oct 2026)
    test_df["pred_lgbm"] = pred_test_lgbm
    test_df["pred_ridge"] = pred_test_ridge
    test_df["pred_q10"] = pred_test_q10
    test_df["pred_q90"] = pred_test_q90
    test_df["day_bucket"] = pd.to_datetime(test_df["INTERVAL_END_TIME"]).dt.floor("D")
    test_daily = (
        test_df.groupby("day_bucket", as_index=False)
        .agg(
            lgbm_mwh=("pred_lgbm", lambda s: s.sum() / 1000.0),
            ridge_mwh=("pred_ridge", lambda s: s.sum() / 1000.0),
            q10_mwh=("pred_q10", lambda s: s.sum() / 1000.0),
            q90_mwh=("pred_q90", lambda s: s.sum() / 1000.0),
        )
        .sort_values("day_bucket")
    )
    test_chart_series = [
        {
            "date": row.day_bucket.strftime("%Y-%m-%d"),
            "forecast_lgbm_mwh": round(float(row.lgbm_mwh), 2),
            "forecast_ridge_mwh": round(float(row.ridge_mwh), 2),
            "q10_mwh": round(float(row.q10_mwh), 2),
            "q90_mwh": round(float(row.q90_mwh), 2),
        }
        for row in test_daily.itertuples()
    ]

    importances = sorted(
        zip(lgbm_features, final_lgbm.feature_importance(importance_type="gain").tolist()),
        key=lambda x: x[1],
        reverse=True,
    )
    total_gain = sum(g for _, g in importances) or 1.0
    feature_importance = [
        {"feature": f, "gain_pct": round(g / total_gain * 100.0, 2)}
        for f, g in importances[:10]
    ]

    summary = {
        "dataset": "Odisha Statement 1 (TPCODL 11 kV Feeder Load Survey)",
        "trained_at": datetime.now(timezone.utc).isoformat(),
        "duration_seconds": round(time.time() - t0, 1),
        "preprocessing_audit": {
            **preproc_stats,
            "multicollinearity": vif_audit,
            "final_lgbm_features": lgbm_features,
            "final_ridge_features": selected_numeric,
            "final_refit_on_train_plus_val": True,
            "refit_rows": int(len(y_refit)),
        },
        "splits": {
            "train_period": "2025-10 to 2026-07",
            "train_rows_sampled": int(len(train_df)),
            "train_rows_total": preproc_stats["total_train_rows"],
            "val_period": "2026-08 to 2026-09",
            "val_rows": int(len(val_df)),
            "test_period": "2026-10 (targets withheld)",
            "test_rows": int(len(test_df)),
            "n_feeders": int(val_df["METER_CODE"].nunique()),
        },
        "primary_model": best_cfg["name"],
        "models": {
            "lightgbm": {
                "label": f"LightGBM ({best_cfg['name']}, refitted)",
                **lgbm_metrics,
                "peak_wape_pct": lgbm_peak_metrics["wape_pct"],
                "peak_mpe_pct": lgbm_peak_metrics["mpe_pct"],
                "improvement_vs_baseline_pct": improvement_vs_stlw,
                "improvement_vs_ridge_pct": improvement_vs_ridge,
            },
            "ridge": {
                "label": f"Ridge Regression (alpha={best_ridge_alpha}, VIF-pruned)",
                **ridge_metrics,
                "peak_wape_pct": ridge_peak_metrics["wape_pct"],
                "peak_mpe_pct": ridge_peak_metrics["mpe_pct"],
                "improvement_vs_baseline_pct": round((stlw_metrics["wape_pct"] - ridge_metrics["wape_pct"]) / max(stlw_metrics["wape_pct"], 1e-9) * 100.0, 2),
            },
            "baseline_stlw": {
                "label": "Same-Time-Last-Week (Baseline)",
                **stlw_metrics,
                "peak_wape_pct": stlw_peak_metrics["wape_pct"],
                "peak_mpe_pct": stlw_peak_metrics["mpe_pct"],
                "improvement_vs_baseline_pct": 0.0,
            },
        },
        "tuning_trials": tuning_results,
        "ridge_tuning_trials": ridge_trials,
        "circle_breakdown": circle_breakdown,
        "feature_importance": feature_importance,
        "hourly_profiles": hourly_profiles,
        "val_chart_series": val_chart_series,
        "test_chart_series": test_chart_series,
        "test_predictions_path": str(pred_out_path),
        "test_summary": {
            "total_predicted_mwh": round(float(pred_test_lgbm.sum() / 1000.0), 2),
            "mean_interval_kwh": round(float(pred_test_lgbm.mean()), 4),
            "max_interval_kwh": round(float(pred_test_lgbm.max()), 4),
        },
    }

    summary_path = ARTIFACT_DIR / "statement1_summary.json"
    summary_path.write_text(json.dumps(summary, indent=2), encoding="utf-8")
    print(f"Done in {summary['duration_seconds']}s!")
    print(f"Summary saved to: {summary_path}")
    print(f"Test predictions saved to: {pred_out_path} ({len(out_pred_df):,} rows)")


if __name__ == "__main__":
    main()
