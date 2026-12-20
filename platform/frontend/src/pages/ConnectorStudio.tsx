import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { FormEvent, useState } from "react";
import { api } from "../api/client";
import Badge from "../components/Badge";

interface Connector {
  id: string; name: string; kind: string; endpoint_url: string; method: string; status: string;
  auth_type: string | null; credential_masked: Record<string, string> | null; schema_mapping: Record<string, string>;
  created_by: string | null; activated_by: string | null; last_test_result: any; last_auto_ingest?: { polled_at: string; outcome: string; rows: number; error?: string } | null; created_at: string;
}

const KIND_OPTIONS = [
  { value: "generic", label: "Generic API", help: "Any external REST endpoint — an ERP/CRM webhook, a notification service, a custom integration." },
  { value: "market_energy_purchase", label: "Market energy purchase API", help: "A power exchange/aggregator's price API. Once active, \"Ingest now\" fetches a JSON array (or {\"prices\": [...]}) of {timestamp, price_per_mwh} and writes it as a real price forecast, taking over from the synthetic price curve for whatever it covers. Does not unlock Start Optimizer on its own — only a database/data_table connector does that." },
  { value: "scada", label: "SCADA API", help: "An external SCADA/OPC-UA gateway. Registers and reachability-tests the endpoint — live OT dispatch always goes through the separate, safety-critical ot-gateway-sim path, never a registered connector, regardless of activation status." },
  { value: "iot", label: "IoT API", help: "A device/sensor platform (smart meters, edge gateways). Once active, \"Ingest now\" fetches its JSON in the generic asset_id/metric/event_time/value/unit shape and publishes it as real telemetry — the same path a file upload uses. Does not unlock Start Optimizer on its own." },
  { value: "database", label: "Database", help: "A Postgres connection string (postgresql://user:pass@host:port/db) — e.g. the bundled reference source-db: postgresql://reo_source:reo-source-secret@source-db:5432/client_export. Once active, set a table name and \"Ingest now\" connects and pulls that table in, through the same reference-dataset mapping data_table ingestion uses below." },
  { value: "data_table", label: "Data table (path/link)", help: "A CSV/JSON/XLSX URL, a filename in the platform's data folder (e.g. 03_renewable_generation.csv), or \".\" for every supported file in that folder. A recognized reference-dataset filename is mapped onto real telemetry/customers automatically; anything else is expected in the generic asset_id/metric/event_time/value/unit shape." },
];

// Matches backend/app/routers/operations.py's has_data_source check exactly:
// only an active database or data_table connector counts — market_energy_
// purchase/iot connectors ingest real data too (see the Ingest-now button
// below) but neither they nor a Document Intake upload unlock Start
// Optimizer on their own, by explicit request — see operations.py's module
// docstring. scada never ingests anything; OT dispatch stays exclusively
// on ot-gateway-sim regardless of a connector's activation status.
const DATA_INGESTION_KINDS = ["database", "data_table"];
const INGESTABLE_KINDS = ["database", "data_table", "market_energy_purchase", "iot"];

export default function ConnectorStudio() {
  const qc = useQueryClient();
  const [showForm, setShowForm] = useState(false);
  const [name, setName] = useState("");
  const [kind, setKind] = useState("generic");
  const [url, setUrl] = useState("https://");
  const [apiKey, setApiKey] = useState("");
  const [tableName, setTableName] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [ingestMessage, setIngestMessage] = useState<string | null>(null);
  const [uploading, setUploading] = useState(false);
  const [uploadProgress, setUploadProgress] = useState<string | null>(null);

  const { data, isLoading } = useQuery<Connector[]>({
    queryKey: ["connectors"],
    queryFn: async () => (await api.get("/connectors")).data,
    refetchInterval: 15000,
  });

  const invalidate = () => {
    qc.invalidateQueries({ queryKey: ["connectors"] });
    qc.invalidateQueries({ queryKey: ["operations-status"] });
  };

  async function handleFileUpload(e: React.ChangeEvent<HTMLInputElement>) {
    const files = e.target.files;
    if (!files || files.length === 0) return;
    setUploading(true);
    setError(null);
    setIngestMessage(null);
    const summary: string[] = [];
    try {
      for (let i = 0; i < files.length; i++) {
        const file = files[i];
        setUploadProgress(`Processing [${i + 1}/${files.length}]: ${file.name} (${Math.round(file.size / (1024 * 1024))}MB)...`);

        if (file.size > 20 * 1024 * 1024) {
          // Large file (>20MB) -> Upload directly to Cloud Storage via Presigned URL, bypassing Cloud Run 32MB limit
          setUploadProgress(`Requesting direct cloud storage upload for ${file.name}...`);
          const urlRes = await api.post("/ingestion/direct-upload-url", {
            file_name: file.name,
            content_type: file.type || "text/csv",
          });
          const { upload_url, object_key } = urlRes.data;

          setUploadProgress(`Uploading ${file.name} directly to Cloud Storage...`);
          // Direct PUT to GCS without touching Cloud Run proxy
          const uploadHeaders: Record<string, string> = { "Content-Type": file.type || "text/csv" };
          const response = await fetch(upload_url, {
            method: "PUT",
            headers: uploadHeaders,
            body: file,
          });
          if (!response.ok) {
            throw new Error(`Direct cloud upload failed with status ${response.status}`);
          }

          setUploadProgress(`Processing and ingesting ${file.name} from cloud storage...`);
          const res = await api.post("/ingestion/ingest-direct-upload", {
            object_key,
            file_name: file.name,
          }, { timeout: 300000 });
          const d = res.data;
          summary.push(d.detail?.status === "not_mapped" ? `${file.name}: skipped (not mapped)` : `${file.name}: ${d.rows_queued} rows queued`);
        } else {
          // Standard upload for files under 20MB
          const formData = new FormData();
          formData.append("file", file);
          const res = await api.post("/ingestion/files", formData, { timeout: 180000 });
          const d = res.data;
          const msg = d.detail?.status === "not_mapped"
            ? `${file.name}: skipped (not mapped)`
            : `${file.name}: ${d.rows_queued} rows queued`;
          summary.push(msg);
        }
      }
      setIngestMessage(`Upload complete: ${summary.join(" · ")}`);
      invalidate();
    } catch (err: any) {
      setError(err?.response?.data?.detail || err?.message || "File upload failed");
    } finally {
      setUploading(false);
      setUploadProgress(null);
      if (e.target) e.target.value = "";
    }
  }

  const create = useMutation({
    mutationFn: async () =>
      (
        await api.post("/connectors", {
          name, kind, endpoint_url: url, method: "GET",
          auth_type: apiKey ? "api_key" : "none",
          credential_payload: apiKey ? { api_key: apiKey } : undefined,
          schema_mapping: kind === "database" && tableName ? { table_name: tableName } : {},
        })
      ).data,
    onSuccess: () => {
      invalidate();
      setShowForm(false);
      setName("");
      setKind("generic");
      setUrl("https://");
      setApiKey("");
      setTableName("");
      setError(null);
    },
    onError: (err: any) => setError(err?.response?.data?.detail || "Failed to create connector"),
  });

  const test = useMutation({ mutationFn: async (id: string) => (await api.post(`/connectors/${id}/test`)).data, onSuccess: invalidate });
  const activate = useMutation({
    mutationFn: async (id: string) => (await api.post(`/connectors/${id}/activate`)).data,
    onSuccess: invalidate,
    onError: (err: any) => setError(err?.response?.data?.detail || "Activation failed"),
  });
  const disable = useMutation({ mutationFn: async (id: string) => (await api.post(`/connectors/${id}/disable`)).data, onSuccess: invalidate });
  const remove = useMutation({ mutationFn: async (id: string) => (await api.delete(`/connectors/${id}`)).data, onSuccess: invalidate });
  const removeAll = useMutation({ mutationFn: async () => (await api.delete("/connectors")).data, onSuccess: invalidate });
  const ingest = useMutation({
    mutationFn: async (id: string) => (await api.post(`/connectors/${id}/ingest`, {}, { timeout: 180000 })).data,
    onSuccess: (result) => {
      const detail = result.detail;
      const folderMessage = detail?.status === "folder"
        ? `Folder "${detail.folder}": ${detail.files_ingested} file(s) ingested (${result.rows_queued} rows), ${detail.files_unchanged} unchanged` +
          (detail.files_failed ? `, ${detail.files_failed} failed — ` + detail.files.filter((f: any) => f.status === "error").map((f: any) => `${f.file}: ${f.error}`).join("; ") : "") +
          (detail.files.some((f: any) => f.status === "not_mapped") ? `. Not mapped: ${detail.files.filter((f: any) => f.status === "not_mapped").map((f: any) => f.file).join(", ")}` : "") + "."
        : null;
      const message = folderMessage ? folderMessage : detail && detail.status !== "ingested"
        ? (detail.message || `${detail.table}: ${detail.status}`)
        : `${result.rows_queued} row(s)/reading(s) processed${detail?.table ? ` for ${detail.table}` : ""}.`;
      setIngestMessage(message);
      invalidate();
    },
    onError: (err: any) => setError(err?.response?.data?.detail || "Ingest failed"),
  });

  function onSubmit(e: FormEvent) {
    e.preventDefault();
    create.mutate();
  }

  const isDataTable = kind === "data_table";
  const isDatabase = kind === "database";

  return (
    <div>
      <div className="page-header" style={{ marginBottom: 6 }}>
        <h2 className="page-title flush">Connector Studio</h2>
        <div className="row" style={{ gap: 8 }}>
          {data && data.length > 0 && (
            <button className="danger" onClick={() => { if (confirm("Clear all connectors?")) removeAll.mutate(); }} disabled={removeAll.isPending}>
              {removeAll.isPending ? "Clearing..." : "Clear all"}
            </button>
          )}
          <button onClick={() => setShowForm((v) => !v)}>{showForm ? "Cancel" : "+ New connector"}</button>
        </div>
      </div>
      <p className="page-intro">
        Register the APIs agents use to act on the outside world — a market energy purchase API, a SCADA API, an
        IoT device API — or a data table path/link for the platform to ingest as telemetry. Credentials go
        straight to the secrets vault and are never shown again. Activation requires a different user than the
        one who created it (maker-checker).
      </p>

      <div className="card" style={{ marginBottom: 16, border: "1px dashed #3a4256", padding: "12px 16px" }}>
        <div className="row" style={{ justifyContent: "space-between", alignItems: "center", flexWrap: "wrap", gap: 12 }}>
          <div>
            <strong>Direct Dataset File Ingestion (Cloud Storage Accelerated)</strong>
            <p className="muted" style={{ margin: "2px 0 0", fontSize: 13 }}>
              Upload local CSV, JSON, or Excel datasets directly. Files of any size (including the 80MB reference customer tariff) stream seamlessly via direct cloud storage upload without HTTP size limits.
            </p>
          </div>
          <div>
            <label className="button" style={{ display: "inline-block", cursor: uploading ? "wait" : "pointer", margin: 0 }}>
              {uploading ? (uploadProgress || "Uploading...") : "📁 Upload dataset file(s)"}
              <input
                type="file"
                multiple
                accept=".csv,.json,.xlsx,.xlsm"
                onChange={handleFileUpload}
                disabled={uploading}
                style={{ display: "none" }}
              />
            </label>
          </div>
        </div>
        {uploadProgress && <div style={{ fontSize: 12, marginTop: 8, color: "#60a5fa" }}>{uploadProgress}</div>}
      </div>

      {error && <div className="error-banner">{error}</div>}
      {ingestMessage && <div className="evidence-box"><div className="finding">{ingestMessage}</div></div>}
      {showForm && (
        <form onSubmit={onSubmit} className="card" style={{ marginBottom: 16 }}>
          <div className="field">
            <label>Name</label>
            <input value={name} onChange={(e) => setName(e.target.value)} required style={{ width: "100%" }} />
          </div>
          <div className="field">
            <label>Kind</label>
            <select value={kind} onChange={(e) => setKind(e.target.value)} style={{ width: "100%" }}>
              {KIND_OPTIONS.map((k) => (
                <option key={k.value} value={k.value}>{k.label}</option>
              ))}
            </select>
            <p className="muted" style={{ fontSize: 12, marginTop: 4 }}>
              {KIND_OPTIONS.find((k) => k.value === kind)?.help}
            </p>
          </div>
          <div className="field">
            <label>
              {isDataTable ? "Data path / link (.csv/.json/.xlsx URL, a filename in the data folder, or . for the whole folder)"
                : isDatabase ? "Connection string (postgresql://...)" : "Endpoint URL"}
            </label>
            <input
              value={url}
              onChange={(e) => setUrl(e.target.value)}
              required
              placeholder={
                isDataTable ? "03_renewable_generation.csv   or   .   (every file in the data folder)"
                  : isDatabase ? "postgresql://reo_source:reo-source-secret@source-db:5432/client_export" : undefined
              }
              style={{ width: "100%" }}
            />
            {isDataTable && (
              <p className="muted" style={{ fontSize: 12, marginTop: 4 }}>
                For local files, place them in this platform's own <code className="mono">data/</code> folder, then enter one
                filename (e.g. <code className="mono">03_renewable_generation.csv</code>) or <code className="mono">.</code> to
                ingest every .csv/.json/.xlsx file in that folder (a sub-folder name works too). Re-checked every
                minute; only new or changed files are ingested.
              </p>
            )}
          </div>
          {isDatabase && (
            <div className="field">
              <label>Table name</label>
              <input
                value={tableName}
                onChange={(e) => setTableName(e.target.value)}
                placeholder="renewable_generation"
                style={{ width: "100%" }}
              />
              <p className="muted" style={{ fontSize: 12, marginTop: 4 }}>
                Reference tables available on source-db: customer_demographics, customer_energy_consumption_tariff,
                renewable_generation, grid, market, external_weather.
              </p>
            </div>
          )}
          <div className="field">
            <label>API key (optional — stored encrypted, never shown again)</label>
            <input value={apiKey} onChange={(e) => setApiKey(e.target.value)} type="password" style={{ width: "100%" }} />
          </div>
          <button type="submit" disabled={create.isPending}>Create (draft)</button>
        </form>
      )}
      {isLoading && <div className="empty-state">Loading...</div>}
      {data && (
        <div className="table-scroll">
        <table>
          <thead><tr><th>Name</th><th>Kind</th><th>Endpoint</th><th>Status</th><th>Credential</th><th>Last test</th><th>Auto-ingest (every min)</th><th></th></tr></thead>
          <tbody>
            {data.map((c) => (
              <tr key={c.id}>
                <td>{c.name}</td>
                <td><Badge text={c.kind} /></td>
                <td className="mono" style={{ whiteSpace: "nowrap" }}>
                  {c.endpoint_url}
                  {c.kind === "database" && c.schema_mapping?.table_name && (
                    <div className="muted" style={{ fontSize: 12 }}>table: {c.schema_mapping.table_name}</div>
                  )}
                </td>
                <td><Badge text={c.status} /></td>
                <td className="muted">{c.credential_masked ? JSON.stringify(c.credential_masked) : "none"}</td>
                <td>{c.last_test_result ? (c.last_test_result.note ?? c.last_test_result.http_status ?? (c.last_test_result.ssrf_allowed ? "reachable?" : "blocked")) : "—"}</td>
                <td className="muted" style={{ fontSize: 13 }} title={c.last_auto_ingest?.error}>
                  {c.last_auto_ingest
                    ? `${c.last_auto_ingest.outcome === "ingested" ? `${c.last_auto_ingest.rows} new rows` : c.last_auto_ingest.outcome === "no_new_data" ? "monitoring · no new data" : c.last_auto_ingest.outcome} · ${new Date(c.last_auto_ingest.polled_at).toLocaleTimeString()}`
                    : "—"}
                </td>
                <td className="row">
                  <button className="secondary" onClick={() => test.mutate(c.id)} disabled={test.isPending}>Test</button>
                  {c.status !== "active" && c.status !== "disabled" && (
                    <button onClick={() => activate.mutate(c.id)} disabled={activate.isPending}>Activate</button>
                  )}
                  {INGESTABLE_KINDS.includes(c.kind) && c.status === "active" && (
                    <button onClick={() => ingest.mutate(c.id)} disabled={ingest.isPending}>
                      {ingest.isPending ? "Ingesting..." : "Ingest now"}
                    </button>
                  )}
                  {c.status !== "disabled" && (
                    <button className="danger" onClick={() => disable.mutate(c.id)} disabled={disable.isPending}>Disable</button>
                  )}
                  <button className="secondary" style={{ color: "var(--red)" }} onClick={() => { if (confirm("Delete this connector?")) remove.mutate(c.id); }} disabled={remove.isPending}>Delete</button>
                </td>
              </tr>
            ))}
          </tbody>
        </table>
        </div>
      )}
      {data && !data.some((c) => c.status === "active" && DATA_INGESTION_KINDS.includes(c.kind)) && (
        <p className="muted" style={{ fontSize: 12, marginTop: 10 }}>
          No active database or data_table connector yet — Portfolio Operations' Start Optimizer needs one of those
          two kinds active before it can begin.
        </p>
      )}
    </div>
  );
}
