import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useRef, useState } from "react";
import {
  Area,
  CartesianGrid,
  ComposedChart,
  Legend,
  Line,
  ResponsiveContainer,
  Tooltip,
  XAxis,
  YAxis,
} from "recharts";
import { api } from "../api/client";
import Badge from "./Badge";

interface ModelMetrics {
  label: string;
  wape_pct: number;
  mpe_pct: number;
  weighted_mpe_pct: number;
  mae_kwh: number;
  rmse_kwh: number;
  peak_wape_pct: number;
  peak_mpe_pct: number;
  improvement_vs_baseline_pct: number;
  improvement_vs_ridge_pct?: number;
  n_rows: number;
}

interface TuningTrial {
  name: string;
  objective: string;
  num_leaves: number;
  learning_rate: number;
  best_iteration: number;
  wape_pct: number;
  mpe_pct: number;
  mae_kwh: number;
  rmse_kwh: number;
}

interface CircleRow {
  circle: string;
  feeders: number;
  wape_pct: number;
  mpe_pct: number;
  mae_kwh: number;
  n_rows: number;
}

interface ValPoint {
  timestamp: string;
  actual_kw: number;
  forecast_lgbm_kw: number;
  forecast_ridge_kw: number;
  baseline_stlw_kw: number;
}

interface TestPoint {
  date: string;
  forecast_lgbm_mwh: number;
  forecast_ridge_mwh?: number;
  actual_mwh?: number;
  q10_mwh: number;
  q90_mwh: number;
}

interface RocPoint {
  fpr: number;
  train_tpr: number;
  test_tpr: number;
  baseline_tpr: number;
}

interface RocAucReport {
  event_definition: string;
  train_auc: number;
  test_auc: number;
  test_source: string;
  generalization_gap: number;
  curve: RocPoint[];
}

interface UploadedMetrics {
  wape_pct: number;
  mpe_pct: number;
  weighted_mpe_pct: number;
  mae_kwh: number;
  rmse_kwh: number;
  n_rows: number;
  peak_wape_pct?: number;
  peak_mpe_pct?: number;
}

interface PreprocessingAudit {
  total_train_rows: number;
  null_target_rows: number;
  negative_target_rows: number;
  meter_off_outage_rows_excluded_from_train: number;
  meter_off_outage_pct: number;
  outlier_rows_winsorized: number;
  outlier_winsorized_pct: number;
  outlier_method: string;
  final_refit_on_train_plus_val: boolean;
  refit_rows: number;
  multicollinearity: {
    candidate_count: number;
    selected_count: number;
    dropped_count: number;
    corr_threshold: number;
    vif_threshold: number;
    max_vif_before: number;
    max_vif_after: number;
    dropped_features: { feature: string; reason: string }[];
  };
}

interface TestDataInfo {
  uploaded: boolean;
  filename: string;
  source_kind?: string;
  row_count: number;
  n_feeders: number;
  has_actuals?: boolean;
  load_column?: string | null;
  start_time: string | null;
  end_time: string | null;
  uploaded_by: string;
  uploaded_at: string;
}

interface Statement1Report {
  available: boolean;
  test_data_uploaded?: boolean;
  test_data_info?: TestDataInfo | null;
  uploaded_metrics?: UploadedMetrics | null;
  roc_auc?: RocAucReport | null;
  dataset?: string;
  trained_at?: string;
  primary_model?: string;
  preprocessing_audit?: PreprocessingAudit;
  splits?: {
    train_period: string;
    train_rows_total: number;
    val_period: string;
    val_rows: number;
    test_period: string;
    test_rows: number;
    n_feeders: number;
  };
  models?: {
    lightgbm: ModelMetrics;
    ridge: ModelMetrics;
    baseline_stlw: ModelMetrics;
  };
  tuning_trials?: TuningTrial[];
  circle_breakdown?: CircleRow[];
  val_chart_series?: ValPoint[];
  test_chart_series?: TestPoint[];
  test_summary?: {
    total_predicted_mwh: number;
    mean_interval_kwh: number;
    max_interval_kwh: number;
  };
  kpi_snapshot?: {
    high_error_risk: boolean;
    gate_reasons: string[];
  };
}

function fmtPct(v: number | undefined | null, signed = false) {
  if (v === undefined || v === null) return "—";
  const prefix = signed && v > 0 ? "+" : "";
  return `${prefix}${v.toFixed(2)}%`;
}

export default function ForecastingDashboardSection() {
  const qc = useQueryClient();
  const fileInputRef = useRef<HTMLInputElement | null>(null);
  const [tab, setTab] = useState<"validation" | "test" | "roc" | "details">("validation");
  const [uploadError, setUploadError] = useState<string | null>(null);
  const [downloading, setDownloading] = useState<string | null>(null);

  const { data, isLoading, error } = useQuery<Statement1Report>({
    queryKey: ["forecast-statement1"],
    queryFn: async () => (await api.get("/forecasting/statement1")).data,
    refetchInterval: 60000,
  });

  const { data: exportMeta, refetch: refetchExportMeta } = useQuery<{
    scope: string;
    row_count: number;
    excel_max_rows_per_file: number;
    excel_parts: number;
    csv_filename: string;
    excel_filenames: string[];
    excel_zip_filename: string;
  }>({
    queryKey: ["forecast-export-meta", data?.test_data_uploaded, data?.test_data_info?.uploaded_at],
    queryFn: async () => (await api.get("/forecasting/export/meta", { params: { scope: "auto" } })).data,
    enabled: Boolean(data?.available),
  });

  const triggerDownload = async (fmt: "csv" | "xlsx", part?: number) => {
    const key = part ? `${fmt}-${part}` : fmt;
    setDownloading(key);
    setUploadError(null);
    try {
      const resp = await api.get("/forecasting/export", {
        params: { format: fmt, scope: "auto", ...(part ? { part } : {}) },
        responseType: "blob",
      });
      const disp: string = resp.headers["content-disposition"] || "";
      const match = disp.match(/filename="([^"]+)"/);
      const fallbackName =
        fmt === "csv"
          ? exportMeta?.csv_filename || "forecast.csv"
          : part
            ? exportMeta?.excel_filenames?.[part - 1] || `forecast_${part}.xlsx`
            : (exportMeta?.excel_parts || 1) > 1
              ? exportMeta?.excel_zip_filename || "forecast_excel.zip"
              : exportMeta?.excel_filenames?.[0] || "forecast_1.xlsx";
      const filename = match ? match[1] : fallbackName;
      const url = window.URL.createObjectURL(new Blob([resp.data]));
      const a = document.createElement("a");
      a.href = url;
      a.download = filename;
      document.body.appendChild(a);
      a.click();
      a.remove();
      window.URL.revokeObjectURL(url);
    } catch (err: any) {
      setUploadError(err?.response?.data?.detail || `Failed to download ${fmt.toUpperCase()} export`);
    } finally {
      setDownloading(null);
    }
  };

  const uploadTest = useMutation({
    mutationFn: async (file: File) => {
      const form = new FormData();
      form.append("file", file);
      return (await api.post("/forecasting/test-data/upload", form)).data as Statement1Report;
    },
    onSuccess: (updated) => {
      setUploadError(null);
      qc.setQueryData(["forecast-statement1"], updated);
      refetchExportMeta();
      setTab("test");
    },
    onError: (err: any) => setUploadError(err?.response?.data?.detail || "Failed to upload test dataset"),
  });

  const syncConnectors = useMutation({
    mutationFn: async () => (await api.post("/forecasting/sync-connectors")).data as Statement1Report,
    onSuccess: (updated) => {
      setUploadError(null);
      qc.setQueryData(["forecast-statement1"], updated);
      refetchExportMeta();
      setTab("test");
    },
    onError: (err: any) => setUploadError(err?.response?.data?.detail || "Failed to sync from Connector Studio"),
  });

  const clearTest = useMutation({
    mutationFn: async () => (await api.delete("/forecasting/test-data")).data as Statement1Report,
    onSuccess: (updated) => {
      setUploadError(null);
      qc.setQueryData(["forecast-statement1"], updated);
      refetchExportMeta();
    },
    onError: (err: any) => setUploadError(err?.response?.data?.detail || "Failed to clear test dataset"),
  });

  const onFileSelected = (e: React.ChangeEvent<HTMLInputElement>) => {
    const f = e.target.files?.[0];
    if (f) uploadTest.mutate(f);
    e.target.value = "";
  };

  if (isLoading) {
    return (
      <div className="card" style={{ marginBottom: 20 }}>
        <h3>Demand Forecasting &amp; Model Accuracy</h3>
        <div className="empty-state">Loading forecasting telemetry &amp; KPIs...</div>
      </div>
    );
  }

  if (error || !data || !data.available || !data.models) {
    return (
      <div className="card" style={{ marginBottom: 20 }}>
        <h3>Demand Forecasting &amp; Model Accuracy</h3>
        <div className="empty-state">
          No trained Statement 1 forecasting artifact found yet. Run <code>train_statement1.py</code> to populate WAPE, MPE, and forecast charts.
        </div>
      </div>
    );
  }

  const lgbm = data.models.lightgbm;
  const ridge = data.models.ridge;
  const baseline = data.models.baseline_stlw;
  const gateTriggered = data.kpi_snapshot?.high_error_risk;
  const testUploaded = Boolean(data.test_data_uploaded && data.test_summary);

  const valChartData = (data.val_chart_series || []).map((p) => ({
    ...p,
    label: new Date(p.timestamp).toLocaleString(undefined, {
      month: "short",
      day: "numeric",
      hour: "2-digit",
    }),
  }));

  return (
    <div className="card" style={{ marginBottom: 20 }}>
      <div className="row-between" style={{ marginBottom: 14, flexWrap: "wrap", gap: 10 }}>
        <div>
          <div className="row" style={{ gap: 8, alignItems: "center" }}>
            <h3 style={{ margin: 0 }}>Demand Forecasting &amp; Accuracy KPIs</h3>
            <Badge text={data.primary_model || "lgbm-statement1-v1"} />
            {gateTriggered ? (
              <Badge text="agent-gate: approval required" />
            ) : (
              <Badge text="agent-gate: healthy" />
            )}
          </div>
          <p className="muted" style={{ fontSize: 13, margin: "4px 0 0" }}>
            {data.dataset} · {data.splits?.n_feeders?.toLocaleString()} feeders · Train ({data.splits?.train_period}) →
            Finetune/Val ({data.splits?.val_period}) → Test ({data.splits?.test_period})
          </p>
        </div>
        <div className="row" style={{ gap: 6 }}>
          <button
            className={tab === "validation" ? "" : "secondary"}
            style={{ padding: "5px 12px", fontSize: 13 }}
            onClick={() => setTab("validation")}
          >
            Validation (Actual vs Forecast)
          </button>
          <button
            className={tab === "test" ? "" : "secondary"}
            style={{ padding: "5px 12px", fontSize: 13 }}
            onClick={() => setTab("test")}
          >
            Test / Uploaded Forecast
          </button>
          <button
            className={tab === "roc" ? "" : "secondary"}
            style={{ padding: "5px 12px", fontSize: 13 }}
            onClick={() => setTab("roc")}
          >
            ROC-AUC (Train vs Test)
          </button>
          <button
            className={tab === "details" ? "" : "secondary"}
            style={{ padding: "5px 12px", fontSize: 13 }}
            onClick={() => setTab("details")}
          >
            Model &amp; Audit
          </button>
          <button
            className="secondary"
            style={{ padding: "5px 10px", fontSize: 13 }}
            onClick={() => triggerDownload("csv")}
            disabled={downloading !== null}
            title={`Download ${exportMeta?.csv_filename || "CSV"}`}
          >
            {downloading === "csv" ? "Exporting CSV..." : "⬇ CSV"}
          </button>
          <button
            className="secondary"
            style={{ padding: "5px 10px", fontSize: 13 }}
            onClick={() => triggerDownload("xlsx")}
            disabled={downloading !== null}
            title={
              (exportMeta?.excel_parts || 1) > 1
                ? `${exportMeta?.row_count?.toLocaleString()} rows split into ${exportMeta?.excel_parts} Excel files (${exportMeta?.excel_filenames?.[0]} … ${exportMeta?.excel_filenames?.[exportMeta.excel_filenames.length - 1]})`
                : `Download ${exportMeta?.excel_filenames?.[0] || "Excel"}`
            }
          >
            {downloading === "xlsx"
              ? "Exporting Excel..."
              : (exportMeta?.excel_parts || 1) > 1
                ? `⬇ Excel (${exportMeta?.excel_parts} files ZIP)`
                : "⬇ Excel"}
          </button>
        </div>
      </div>

      {exportMeta && exportMeta.excel_parts > 1 && (
        <div className="row" style={{ gap: 8, flexWrap: "wrap", alignItems: "center", marginBottom: 12, fontSize: 12, color: "#475467" }}>
          <span>
            <b>Multi-file Excel export</b> ({exportMeta.row_count.toLocaleString()} rows &gt; {exportMeta.excel_max_rows_per_file.toLocaleString()} Excel limit):
          </span>
          {exportMeta.excel_filenames.map((fname, idx) => (
            <button
              key={fname}
              className="secondary"
              style={{ padding: "2px 8px", fontSize: 12 }}
              onClick={() => triggerDownload("xlsx", idx + 1)}
              disabled={downloading !== null}
            >
              {downloading === `xlsx-${idx + 1}` ? "Exporting..." : `⬇ ${fname}`}
            </button>
          ))}
        </div>
      )}

      {/* KPI Strip: WAPE, MPE, Peak WAPE, Test Volume */}
      <div className="grid grid-cards" style={{ marginBottom: 18 }}>
        <div className="card" style={{ margin: 0 }}>
          <h3>WAPE (Validation)</h3>
          <div className="big">{fmtPct(lgbm.wape_pct)}</div>
          <div className="muted" style={{ fontSize: 12, marginTop: 4 }}>
            <span style={{ color: lgbm.improvement_vs_baseline_pct > 0 ? "var(--green)" : undefined, fontWeight: 600 }}>
              {lgbm.improvement_vs_baseline_pct > 0 ? `↓ ${lgbm.improvement_vs_baseline_pct}%` : `${lgbm.improvement_vs_baseline_pct}%`}
            </span>{" "}
            vs STLW baseline ({fmtPct(baseline.wape_pct)})
          </div>
        </div>

        <div className="card" style={{ margin: 0 }}>
          <h3>MPE (Bias)</h3>
          <div className="big">{fmtPct(lgbm.mpe_pct, true)}</div>
          <div className="muted" style={{ fontSize: 12, marginTop: 4 }}>
            Weighted MPE: <b>{fmtPct(lgbm.weighted_mpe_pct, true)}</b> · MAE {lgbm.mae_kwh} kWh
          </div>
        </div>

        <div className="card" style={{ margin: 0 }}>
          <h3>Peak-Hour WAPE (18–22h)</h3>
          <div className="big">{fmtPct(lgbm.peak_wape_pct)}</div>
          <div className="muted" style={{ fontSize: 12, marginTop: 4 }}>
            Peak MPE: <b>{fmtPct(lgbm.peak_mpe_pct, true)}</b> · Baseline {fmtPct(baseline.peak_wape_pct)}
          </div>
        </div>

        <div className="card" style={{ margin: 0 }}>
          <h3>Test / Live Forecast</h3>
          {testUploaded ? (
            <>
              <div className="big">
                {data.test_summary?.total_predicted_mwh?.toLocaleString(undefined, { maximumFractionDigits: 0 })}{" "}
                {(data.test_summary as any)?.unit || "MWh"}
              </div>
              <div className="muted" style={{ fontSize: 12, marginTop: 4 }}>
                {data.test_data_info?.filename} · {data.test_data_info?.row_count?.toLocaleString()} rows
                {data.uploaded_metrics && (
                  <> · WAPE <b>{fmtPct(data.uploaded_metrics.wape_pct)}</b></>
                )}
              </div>
            </>
          ) : (
            <>
              <div className="big" style={{ fontSize: 18, color: "#64748b" }}>Awaiting upload</div>
              <div style={{ marginTop: 6 }}>
                <button
                  style={{ padding: "4px 10px", fontSize: 12 }}
                  onClick={() => fileInputRef.current?.click()}
                  disabled={uploadTest.isPending}
                >
                  {uploadTest.isPending ? "Running Forecast..." : "Upload Load Dataset"}
                </button>
              </div>
            </>
          )}
        </div>
      </div>

      <input
        ref={fileInputRef}
        type="file"
        accept=".parquet,.csv"
        style={{ display: "none" }}
        onChange={onFileSelected}
      />
      {uploadError && <div className="error-banner" style={{ marginBottom: 12 }}>{uploadError}</div>}

      {/* Tab 1: Validation Actual vs Forecast */}
      {tab === "validation" && (
        <div>
          <p className="muted" style={{ fontSize: 13, margin: "0 0 8px" }}>
            Hourly aggregated feeder load across validation holdout (Aug 24–30, 2026): Actual vs. Finetuned LightGBM,
            Ridge Regression, and Same-Time-Last-Week Baseline.
          </p>
          <ResponsiveContainer width="100%" height={280}>
            <ComposedChart data={valChartData} margin={{ top: 10, right: 10, left: 0, bottom: 0 }}>
              <defs>
                <linearGradient id="valActualGrad" x1="0" y1="0" x2="0" y2="1">
                  <stop offset="5%" stopColor="#0f172a" stopOpacity={0.22} />
                  <stop offset="95%" stopColor="#0f172a" stopOpacity={0.02} />
                </linearGradient>
              </defs>
              <CartesianGrid strokeDasharray="3 3" stroke="#e1e5ec" />
              <XAxis dataKey="label" tick={{ fontSize: 12, fill: "#475467" }} minTickGap={30} />
              <YAxis
                tick={{ fontSize: 12, fill: "#475467" }}
                width={62}
                label={{ value: "kWh / h", angle: -90, position: "insideLeft", fontSize: 12, fill: "#475467" }}
              />
              <Tooltip
                contentStyle={{ background: "#fff", border: "1px solid #e1e5ec", borderRadius: 8, fontSize: 13 }}
                formatter={(value: number) => value.toLocaleString(undefined, { maximumFractionDigits: 1 }) + " kWh"}
              />
              <Legend wrapperStyle={{ fontSize: 13 }} />
              <Area type="monotone" dataKey="actual_kw" name="Actual Load" stroke="#0f172a" fill="url(#valActualGrad)" strokeWidth={2} />
              <Line type="monotone" dataKey="forecast_lgbm_kw" name="LightGBM Forecast" stroke="#16a34a" strokeWidth={2.2} dot={false} />
              <Line type="monotone" dataKey="forecast_ridge_kw" name="Ridge Forecast" stroke="#2563eb" strokeWidth={1.6} strokeDasharray="4 4" dot={false} />
              <Line type="monotone" dataKey="baseline_stlw_kw" name="STLW Baseline" stroke="#9ca3af" strokeWidth={1.5} strokeDasharray="2 3" dot={false} />
            </ComposedChart>
          </ResponsiveContainer>
        </div>
      )}

      {/* Tab 2: Live Forecast on Uploaded Consumption / Test Dataset */}
      {tab === "test" && (
        <div>
          {!testUploaded ? (
            <div className="empty-state" style={{ padding: 28 }}>
              <div style={{ fontWeight: 600, marginBottom: 6 }}>
                No consumption / test dataset loaded yet
              </div>
              <p className="muted" style={{ fontSize: 13, margin: "0 0 14px" }}>
                Connect a load table / streaming feed in <b>Connector Studio</b> (auto-refreshes here on ingest/poll),
                click <b>Sync from Connectors</b>, or upload a <code>.parquet</code> / <code>.csv</code> consumption dataset
                to run live LightGBM forecasting and update the ROC-AUC curve.
              </p>
              <div className="row" style={{ gap: 8, justifyContent: "center", flexWrap: "wrap" }}>
                <button onClick={() => syncConnectors.mutate()} disabled={syncConnectors.isPending}>
                  {syncConnectors.isPending ? "Syncing Connector Telemetry..." : "Sync from Connector Studio"}
                </button>
                <button className="secondary" onClick={() => fileInputRef.current?.click()} disabled={uploadTest.isPending}>
                  {uploadTest.isPending ? "Running Live LightGBM Forecast..." : "Upload Consumption / Test Data (.parquet / .csv)"}
                </button>
              </div>
            </div>
          ) : (
            <>
              <div className="row-between" style={{ marginBottom: 8, flexWrap: "wrap", gap: 8 }}>
                <p className="muted" style={{ fontSize: 13, margin: 0 }}>
                  <Badge tone={data.test_data_info?.source_kind === "connector_stream" ? "ok" : "info"}>
                    {data.test_data_info?.source_kind === "connector_stream" ? "Connector Studio · Live" : "Uploaded File"}
                  </Badge>{" "}
                  Live LightGBM forecast on <b>{data.test_data_info?.filename}</b> ({data.test_data_info?.row_count?.toLocaleString()} rows
                  across {data.test_data_info?.n_feeders?.toLocaleString()} meters)
                  {data.uploaded_metrics && (
                    <>
                      {" "}· Live WAPE: <b>{fmtPct(data.uploaded_metrics.wape_pct)}</b> · Live MPE:{" "}
                      <b>{fmtPct(data.uploaded_metrics.mpe_pct, true)}</b> · MAE: <b>{data.uploaded_metrics.mae_kwh}</b>
                    </>
                  )}
                </p>
                <div className="row" style={{ gap: 6 }}>
                  <button
                    className="secondary"
                    style={{ padding: "4px 10px", fontSize: 12 }}
                    onClick={() => syncConnectors.mutate()}
                    disabled={syncConnectors.isPending}
                  >
                    {syncConnectors.isPending ? "Syncing..." : "Sync from Connectors"}
                  </button>
                  <button
                    className="secondary"
                    style={{ padding: "4px 10px", fontSize: 12 }}
                    onClick={() => fileInputRef.current?.click()}
                    disabled={uploadTest.isPending}
                  >
                    {uploadTest.isPending ? "Scoring..." : "Upload New Dataset"}
                  </button>
                  <button
                    className="secondary"
                    style={{ padding: "4px 10px", fontSize: 12 }}
                    onClick={() => clearTest.mutate()}
                    disabled={clearTest.isPending}
                  >
                    {clearTest.isPending ? "Clearing..." : "Clear Test Data"}
                  </button>
                </div>
              </div>
              <ResponsiveContainer width="100%" height={280}>
                <ComposedChart data={data.test_chart_series || []} margin={{ top: 10, right: 10, left: 0, bottom: 0 }}>
                  <defs>
                    <linearGradient id="testBandGrad" x1="0" y1="0" x2="0" y2="1">
                      <stop offset="5%" stopColor="#2563eb" stopOpacity={0.22} />
                      <stop offset="95%" stopColor="#2563eb" stopOpacity={0.04} />
                    </linearGradient>
                  </defs>
                  <CartesianGrid strokeDasharray="3 3" stroke="#e1e5ec" />
                  <XAxis dataKey="date" tick={{ fontSize: 12, fill: "#475467" }} minTickGap={20} />
                  <YAxis
                    tick={{ fontSize: 12, fill: "#475467" }}
                    width={62}
                    label={{ value: (data.test_summary as any)?.unit || "MWh", angle: -90, position: "insideLeft", fontSize: 12, fill: "#475467" }}
                  />
                  <Tooltip
                    contentStyle={{ background: "#fff", border: "1px solid #e1e5ec", borderRadius: 8, fontSize: 13 }}
                    formatter={(value: number) => value.toLocaleString(undefined, { maximumFractionDigits: 2 }) + " " + ((data.test_summary as any)?.unit || "MWh")}
                  />
                  <Legend wrapperStyle={{ fontSize: 13 }} />
                  <Area type="monotone" dataKey="q90_mwh" name="Upper Band (q90)" stroke="#93c5fd" fill="url(#testBandGrad)" strokeWidth={1} />
                  <Area type="monotone" dataKey="q10_mwh" name="Lower Band (q10)" stroke="#93c5fd" fill="#ffffff" fillOpacity={0.85} strokeWidth={1} />
                  {data.test_data_info?.has_actuals && (
                    <Line type="monotone" dataKey="actual_mwh" name="Actual Load" stroke="#0f172a" strokeWidth={2.2} dot={false} />
                  )}
                  <Line type="monotone" dataKey="forecast_lgbm_mwh" name="LightGBM Live Forecast" stroke="#16a34a" strokeWidth={2.5} dot={false} />
                </ComposedChart>
              </ResponsiveContainer>
            </>
          )}
        </div>
      )}

      {/* Tab 3: ROC-AUC Curve comparing Train vs Test */}
      {tab === "roc" && (
        <div>
          {!data.roc_auc ? (
            <div className="empty-state">ROC-AUC curve data is not available yet.</div>
          ) : (
            <>
              <div className="row-between" style={{ marginBottom: 10, flexWrap: "wrap", gap: 10 }}>
                <div>
                  <p className="muted" style={{ fontSize: 13, margin: 0 }}>
                    <b>{data.roc_auc.event_definition}</b> · Comparing <b>Train</b> vs. <b>{data.roc_auc.test_source}</b>
                  </p>
                </div>
                <div className="row" style={{ gap: 10, fontSize: 13 }}>
                  <span>Train AUC: <strong style={{ color: "#16a34a" }}>{data.roc_auc.train_auc.toFixed(4)}</strong></span>
                  <span>Test AUC: <strong style={{ color: "#2563eb" }}>{data.roc_auc.test_auc.toFixed(4)}</strong></span>
                  <span>Gap: <strong>{data.roc_auc.generalization_gap.toFixed(4)}</strong></span>
                </div>
              </div>
              <ResponsiveContainer width="100%" height={290}>
                <ComposedChart data={data.roc_auc.curve} margin={{ top: 10, right: 20, left: 6, bottom: 16 }}>
                  <CartesianGrid strokeDasharray="3 3" stroke="#e1e5ec" />
                  <XAxis
                    dataKey="fpr"
                    type="number"
                    domain={[0, 1]}
                    tickCount={6}
                    tick={{ fontSize: 12, fill: "#475467" }}
                    label={{ value: "False Positive Rate (FPR)", position: "insideBottom", offset: -8, fontSize: 12, fill: "#475467" }}
                  />
                  <YAxis
                    domain={[0, 1]}
                    tickCount={6}
                    tick={{ fontSize: 12, fill: "#475467" }}
                    width={54}
                    label={{ value: "True Positive Rate (TPR)", angle: -90, position: "insideLeft", fontSize: 12, fill: "#475467" }}
                  />
                  <Tooltip
                    contentStyle={{ background: "#fff", border: "1px solid #e1e5ec", borderRadius: 8, fontSize: 13 }}
                    labelFormatter={(v) => `FPR: ${Number(v).toFixed(2)}`}
                    formatter={(value: number) => Number(value).toFixed(4)}
                  />
                  <Legend wrapperStyle={{ fontSize: 13, paddingTop: 6 }} />
                  <Line type="monotone" dataKey="train_tpr" name={`Train ROC (AUC = ${data.roc_auc.train_auc.toFixed(3)})`} stroke="#16a34a" strokeWidth={2.5} dot={false} />
                  <Line type="monotone" dataKey="test_tpr" name={`Test ROC (AUC = ${data.roc_auc.test_auc.toFixed(3)})`} stroke="#2563eb" strokeWidth={2.5} dot={false} />
                  <Line type="linear" dataKey="baseline_tpr" name="Random Classifier (AUC = 0.500)" stroke="#9ca3af" strokeWidth={1.5} strokeDasharray="5 5" dot={false} />
                </ComposedChart>
              </ResponsiveContainer>
            </>
          )}
        </div>
      )}

      {/* Tab 3: Model Comparison, Tuning Trials & Circle Breakdown */}
      {tab === "details" && (
        <div className="grid" style={{ gap: 16 }}>
          <div className="table-scroll">
            <table className="compact">
              <thead>
                <tr>
                  <th>Model</th>
                  <th>WAPE</th>
                  <th>MPE (Bias)</th>
                  <th>Weighted MPE</th>
                  <th>Peak WAPE</th>
                  <th>MAE (kWh)</th>
                  <th>RMSE (kWh)</th>
                  <th>vs Baseline</th>
                </tr>
              </thead>
              <tbody>
                {[lgbm, ridge, baseline].map((m) => (
                  <tr key={m.label}>
                    <td><strong>{m.label}</strong></td>
                    <td><strong>{fmtPct(m.wape_pct)}</strong></td>
                    <td>{fmtPct(m.mpe_pct, true)}</td>
                    <td>{fmtPct(m.weighted_mpe_pct, true)}</td>
                    <td>{fmtPct(m.peak_wape_pct)}</td>
                    <td>{m.mae_kwh}</td>
                    <td>{m.rmse_kwh}</td>
                    <td style={{ color: m.improvement_vs_baseline_pct > 0 ? "var(--green)" : undefined, fontWeight: 600 }}>
                      {m.improvement_vs_baseline_pct > 0 ? `+${m.improvement_vs_baseline_pct}% better` : "Baseline"}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>

          {data.preprocessing_audit && (
            <div className="card" style={{ margin: 0, background: "#f8fafc" }}>
              <h3 style={{ marginBottom: 8 }}>ML Pipeline Audit (Preprocessing, Outliers &amp; Multi-collinearity)</h3>
              <div className="grid grid-cards" style={{ marginBottom: 10 }}>
                <div>
                  <div className="muted" style={{ fontSize: 12 }}>Outliers Winsorized</div>
                  <strong>
                    {data.preprocessing_audit.outlier_rows_winsorized.toLocaleString()} ({data.preprocessing_audit.outlier_winsorized_pct}%)
                  </strong>
                  <div className="muted" style={{ fontSize: 11 }}>{data.preprocessing_audit.outlier_method}</div>
                </div>
                <div>
                  <div className="muted" style={{ fontSize: 12 }}>Meter-Off Outages Excluded (Train)</div>
                  <strong>
                    {data.preprocessing_audit.meter_off_outage_rows_excluded_from_train.toLocaleString()} ({data.preprocessing_audit.meter_off_outage_pct}%)
                  </strong>
                  <div className="muted" style={{ fontSize: 11 }}>VR=VY=VB=0 &amp; kWh=0</div>
                </div>
                <div>
                  <div className="muted" style={{ fontSize: 12 }}>VIF Multi-collinearity Pruning</div>
                  <strong>
                    {data.preprocessing_audit.multicollinearity.candidate_count} → {data.preprocessing_audit.multicollinearity.selected_count} features
                  </strong>
                  <div className="muted" style={{ fontSize: 11 }}>
                    Max VIF: {data.preprocessing_audit.multicollinearity.max_vif_before} → {data.preprocessing_audit.multicollinearity.max_vif_after}
                  </div>
                </div>
                <div>
                  <div className="muted" style={{ fontSize: 12 }}>Final Test Refit</div>
                  <strong>{data.preprocessing_audit.final_refit_on_train_plus_val ? "Train + Val Refitted" : "Train Only"}</strong>
                  <div className="muted" style={{ fontSize: 11 }}>{data.preprocessing_audit.refit_rows.toLocaleString()} clean rows</div>
                </div>
              </div>
              {data.preprocessing_audit.multicollinearity.dropped_features.length > 0 && (
                <div className="muted" style={{ fontSize: 12 }}>
                  <b>Dropped collinear features:</b>{" "}
                  {data.preprocessing_audit.multicollinearity.dropped_features.map((d) => `${d.feature} (${d.reason})`).join(" · ")}
                </div>
              )}
            </div>
          )}

          {data.circle_breakdown && data.circle_breakdown.length > 0 && (
            <div className="table-scroll">
              <table className="compact">
                <thead>
                  <tr><th>Circle</th><th>Feeders</th><th>WAPE</th><th>MPE</th><th>MAE (kWh)</th><th>Val Rows</th></tr>
                </thead>
                <tbody>
                  {data.circle_breakdown.map((c) => (
                    <tr key={c.circle}>
                      <td><strong>{c.circle}</strong></td>
                      <td>{c.feeders}</td>
                      <td>{fmtPct(c.wape_pct)}</td>
                      <td>{fmtPct(c.mpe_pct, true)}</td>
                      <td>{c.mae_kwh}</td>
                      <td>{c.n_rows.toLocaleString()}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
        </div>
      )}
    </div>
  );
}
