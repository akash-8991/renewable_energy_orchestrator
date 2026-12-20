import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useEffect, useRef, useState } from "react";
import { Link, useSearchParams } from "react-router-dom";
import { api } from "../api/client";
import Badge from "../components/Badge";

interface SignalContextItem {
  id: string;
  target_asset_id: string;
  asset_name: string | null;
  asset_type: string | null;
  command_type: string;
  setpoint_value: number;
  unit: string;
  state: string;
  decision_id: string | null;
  decision_cycle_id: string | null;
  created_at: string;
  updated_at: string;
}

interface GuidedStep {
  title: string;
  issue: string;
  action_required: string;
  target_route: string;
  target_label: string;
  category: string;
  suggested_prompts: string[];
}

interface SystemReadiness {
  operating_state: string;
  active_connectors: number;
  has_data_source: boolean;
  asset_count: number;
  autonomy_mode: string;
  pending_approvals: number;
  e_stop_active: boolean;
  next_step?: GuidedStep | null;
}

interface ActionProposal {
  action_type: string;
  title: string;
  description: string;
  payload: Record<string, any>;
  status: "pending" | "ready" | "blocked";
  block_reason?: string | null;
}

interface ChatMessage {
  role: "user" | "assistant";
  content: string;
  actionProposal?: ActionProposal | null;
  guidedStep?: GuidedStep | null;
}

interface ChatQueryResponse {
  reply: string;
  signal_summary: string;
  key_reasons: string[];
  governed_action: string;
  expected_outcome: string;
  binding_constraints: string[];
  suggested_followups: string[];
  signal_context: any;
  action_context: any;
  decision_context: any;
  action_proposal?: ActionProposal | null;
  guided_step?: GuidedStep | null;
  system_readiness?: SystemReadiness | null;
}

const DEFAULT_SUGGESTIONS = [
  "What should I do next?",
  "Start optimizer",
  "Stop optimizer",
  "Why was this setpoint chosen?",
  "What is the expected outcome on cost and battery SoC?",
];

function formatMarkdown(text: string) {
  const lines = text.split("\n");
  const elements: JSX.Element[] = [];

  lines.forEach((line, i) => {
    const trimmed = line.trim();
    if (!trimmed) {
      elements.push(<div key={i} style={{ height: 6 }} />);
    } else if (trimmed.startsWith("### ")) {
      elements.push(<h3 key={i} style={{ margin: "10px 0 4px", fontSize: 15, fontWeight: 700 }}>{trimmed.replace("### ", "")}</h3>);
    } else if (trimmed.startsWith("#### ")) {
      elements.push(<h4 key={i} style={{ margin: "8px 0 3px", fontSize: 14, fontWeight: 600 }}>{trimmed.replace("#### ", "")}</h4>);
    } else if (trimmed.startsWith("- ") || trimmed.startsWith("* ")) {
      const content = trimmed.substring(2);
      elements.push(
        <div key={i} style={{ display: "flex", gap: 6, margin: "2px 0 2px 8px" }}>
          <span style={{ color: "var(--accent-text)" }}>•</span>
          <span>{renderInline(content)}</span>
        </div>
      );
    } else {
      elements.push(<p key={i} style={{ margin: "4px 0" }}>{renderInline(trimmed)}</p>);
    }
  });

  return <div>{elements}</div>;
}

function renderInline(str: string) {
  const parts = str.split(/(\*\*.*?\*\*|`.*?`|\[.*?\]\(.*?\))/g);
  return parts.map((part, index) => {
    if (part.startsWith("**") && part.endsWith("**")) {
      return <strong key={index}>{part.slice(2, -2)}</strong>;
    }
    if (part.startsWith("`") && part.endsWith("`")) {
      return (
        <code
          key={index}
          style={{
            background: "var(--bg-code)",
            padding: "2px 5px",
            borderRadius: 4,
            fontSize: 12.5,
            fontFamily: "var(--font-mono)",
          }}
        >
          {part.slice(1, -1)}
        </code>
      );
    }
    if (part.startsWith("[") && part.includes("](") && part.endsWith(")")) {
      const label = part.slice(1, part.indexOf("]("));
      const url = part.slice(part.indexOf("](") + 2, -1);
      return (
        <Link key={index} to={url} style={{ color: "var(--accent)", fontWeight: 600, textDecoration: "underline" }}>
          {label}
        </Link>
      );
    }
    return part;
  });
}

export default function SignalChat() {
  const queryClient = useQueryClient();
  const [searchParams, setSearchParams] = useSearchParams();
  const initialSignalId = searchParams.get("signal_id") || "";

  const [selectedSignalId, setSelectedSignalId] = useState<string>(initialSignalId);
  const [messages, setMessages] = useState<ChatMessage[]>([
    {
      role: "assistant",
      content:
        "### Control-Room Chat Assistant & Workflow Guide\n" +
        "I guide you step-by-step through platform operations and signal analysis.\n\n" +
        "- **Next Steps**: Ask *'What should I do next?'* for architectural guidance.\n" +
        "- **Operate**: Say *'Start optimizer'*, *'Stop optimizer'*, or *'Emergency Stop'*.\n" +
        "- **Explain**: Ask *'Why was this setpoint chosen?'* or *'What was the expected outcome?'*.",
    },
  ]);
  const [input, setInput] = useState("");
  const [loading, setLoading] = useState(false);
  const [executing, setExecuting] = useState(false);
  const [latestResponse, setLatestResponse] = useState<ChatQueryResponse | null>(null);

  const scrollRef = useRef<HTMLDivElement>(null);

  // 1. Fetch system readiness
  const { data: readiness } = useQuery<SystemReadiness>({
    queryKey: ["chat-readiness"],
    queryFn: async () => (await api.get("/chat/readiness")).data,
    refetchInterval: 6000,
  });

  // 2. Fetch signal context list
  const { data: signals } = useQuery<SignalContextItem[]>({
    queryKey: ["chat-signals-context"],
    queryFn: async () => (await api.get("/chat/signals-context")).data,
    refetchInterval: 12000,
  });

  useEffect(() => {
    if (!selectedSignalId && signals && signals.length > 0) {
      setSelectedSignalId(signals[0].id);
    }
  }, [signals, selectedSignalId]);

  useEffect(() => {
    if (scrollRef.current) {
      scrollRef.current.scrollTop = scrollRef.current.scrollHeight;
    }
  }, [messages, loading, executing]);

  const activeSignal = signals?.find((s) => s.id === selectedSignalId);

  // Send query or command
  const handleSend = async (messageText: string) => {
    const text = messageText.trim();
    if (!text || loading || executing) return;

    const userMsg: ChatMessage = { role: "user", content: text };
    const newHistory = [...messages, userMsg];
    setMessages(newHistory);
    setInput("");
    setLoading(true);

    try {
      const res = await api.post("/chat/query", {
        message: text,
        signal_id: selectedSignalId || undefined,
        history: messages.slice(-4),
      });
      const data: ChatQueryResponse = res.data;
      setLatestResponse(data);
      setMessages([
        ...newHistory,
        {
          role: "assistant",
          content: data.reply,
          actionProposal: data.action_proposal || null,
          guidedStep: data.guided_step || null,
        },
      ]);
    } catch (err: any) {
      setMessages([
        ...newHistory,
        {
          role: "assistant",
          content:
            "⚠️ **Could not generate response**: " +
            (err?.response?.data?.detail || err?.message || "Internal server error connecting to reasoning engine."),
        },
      ]);
    } finally {
      setLoading(false);
    }
  };

  // Execute operational command
  const handleExecuteProposal = async (proposal: ActionProposal) => {
    if (executing || proposal.status === "blocked") return;
    setExecuting(true);

    try {
      const res = await api.post("/chat/execute", {
        action_type: proposal.action_type,
        payload: proposal.payload || {},
      });
      const resData = res.data;

      // Invalidate queries to refresh platform states
      queryClient.invalidateQueries({ queryKey: ["chat-readiness"] });
      queryClient.invalidateQueries({ queryKey: ["operations-status"] });
      queryClient.invalidateQueries({ queryKey: ["chat-signals-context"] });

      setMessages((prev) => [
        ...prev,
        {
          role: "assistant",
          content:
            `✅ **Operation Executed Successfully**\n\n` +
            `**Action**: \`${resData.action_type}\`\n` +
            `**Result**: ${resData.message}\n` +
            `**Operating State**: **${resData.operating_state.toUpperCase()}** (Audit event logged in immutable ledger).`,
        },
      ]);
    } catch (err: any) {
      setMessages((prev) => [
        ...prev,
        {
          role: "assistant",
          content:
            `❌ **Operation Execution Failed**\n\n` +
            (err?.response?.data?.detail || err?.message || "Command rejected by safety gate or permission error."),
        },
      ]);
    } finally {
      setExecuting(false);
    }
  };

  const currentSuggestions =
    latestResponse?.suggested_followups && latestResponse.suggested_followups.length > 0
      ? latestResponse.suggested_followups
      : DEFAULT_SUGGESTIONS;

  const isRunning = readiness?.operating_state === "running";

  return (
    <div>
      <div className="page-header">
        <div>
          <div className="row" style={{ gap: 10, marginBottom: 4 }}>
            <h2 className="page-title flush">Signal Assistant & Workflow Guide</h2>
            <Badge text={isRunning ? "RUNNING" : "IDLE"} />
            {readiness?.e_stop_active && <Badge text="E-STOP ACTIVE" />}
            <span className="muted" style={{ fontSize: 13 }}>
              {readiness?.active_connectors ?? 0} active data source(s) · {readiness?.asset_count ?? 0} asset(s)
            </span>
          </div>
          <p className="page-intro" style={{ marginBottom: 0 }}>
            Intelligent guide through pipeline prerequisites, signal rationales, and platform control.
          </p>
        </div>
        <div className="row" style={{ gap: 8 }}>
          <label style={{ margin: 0, fontSize: 13, color: "var(--text-dim)" }}>Focus Signal:</label>
          <select
            value={selectedSignalId}
            onChange={(e) => {
              const val = e.target.value;
              setSelectedSignalId(val);
              if (val) setSearchParams({ signal_id: val });
              else setSearchParams({});
            }}
            style={{ maxWidth: 360, minWidth: 260 }}
          >
            <option value="">-- All Signals / General Query --</option>
            {signals?.map((s) => (
              <option key={s.id} value={s.id}>
                {s.asset_name || s.target_asset_id.slice(0, 8)}: {s.command_type} {s.setpoint_value} {s.unit} ({s.state})
              </option>
            ))}
          </select>
        </div>
      </div>

      <div className="chat-layout">
        {/* Left Column: Conversational Area */}
        <div className="card chat-main-card">
          <div className="chat-thread-container" ref={scrollRef}>
            {messages.map((m, idx) => (
              <div key={idx} className={`chat-bubble ${m.role}`}>
                {m.role === "assistant" ? formatMarkdown(m.content) : m.content}

                {/* Guided Next Step Banner */}
                {m.guidedStep && (
                  <div
                    style={{
                      marginTop: 12,
                      padding: "12px 14px",
                      borderRadius: 8,
                      background: "#f8fafc",
                      border: "1px solid #cbd5e1",
                    }}
                  >
                    <div className="row-between" style={{ marginBottom: 6 }}>
                      <strong style={{ fontSize: 13, color: "var(--accent-text)", display: "flex", alignItems: "center", gap: 6 }}>
                        🧭 RECOMMENDED NEXT STEP: {m.guidedStep.title}
                      </strong>
                      <span className="mono" style={{ fontSize: 11, background: "var(--bg-code)", padding: "2px 6px", borderRadius: 4 }}>
                        {m.guidedStep.category}
                      </span>
                    </div>
                    <p style={{ margin: "0 0 6px", fontSize: 13, color: "var(--text)" }}>
                      <strong>Condition:</strong> {m.guidedStep.issue}
                    </p>
                    <p style={{ margin: "0 0 10px", fontSize: 13, color: "var(--text-dim)" }}>
                      <strong>Action:</strong> {m.guidedStep.action_required}
                    </p>
                    <div className="row" style={{ gap: 8 }}>
                      {m.guidedStep.target_route === "/chat" ? (
                        <button
                          type="button"
                          className="chat-chip"
                          onClick={() => handleSend(m.guidedStep!.suggested_prompts[0] || m.guidedStep!.target_label)}
                          style={{ background: "var(--accent)", color: "#fff", fontWeight: 600, padding: "6px 14px" }}
                        >
                          ▶ {m.guidedStep.target_label}
                        </button>
                      ) : (
                        <Link
                          to={m.guidedStep.target_route}
                          style={{
                            background: "var(--accent)",
                            color: "#fff",
                            fontWeight: 600,
                            padding: "6px 14px",
                            borderRadius: 6,
                            fontSize: 13,
                            display: "inline-flex",
                            alignItems: "center",
                            gap: 4,
                          }}
                        >
                          {m.guidedStep.target_label}
                        </Link>
                      )}
                    </div>
                  </div>
                )}

                {/* Interactive Operational Proposal Card */}
                {m.actionProposal && (
                  <div
                    style={{
                      marginTop: 12,
                      padding: "12px 14px",
                      borderRadius: 8,
                      background: m.actionProposal.status === "blocked" ? "#fff1f2" : "#f0fdf4",
                      border: `1px solid ${m.actionProposal.status === "blocked" ? "#fecdd3" : "#bbf7d0"}`,
                    }}
                  >
                    <div className="row-between" style={{ marginBottom: 6 }}>
                      <strong style={{ fontSize: 13, color: m.actionProposal.status === "blocked" ? "#9f1239" : "#166534" }}>
                        {m.actionProposal.status === "blocked" ? "🛑 ACTION BLOCKED" : "⚡ ACTION READY FOR EXECUTION"}
                      </strong>
                      <span className="mono" style={{ fontSize: 11, fontWeight: 600 }}>
                        {m.actionProposal.action_type}
                      </span>
                    </div>
                    <p style={{ margin: "0 0 8px", fontSize: 13, color: "var(--text)" }}>
                      {m.actionProposal.description}
                    </p>
                    {m.actionProposal.status === "ready" ? (
                      <button
                        type="button"
                        onClick={() => handleExecuteProposal(m.actionProposal!)}
                        disabled={executing}
                        style={{
                          background: m.actionProposal.action_type === "EMERGENCY_STOP" ? "var(--red)" : "var(--green)",
                          color: "#fff",
                          fontWeight: 600,
                          fontSize: 13,
                          padding: "6px 14px",
                          minHeight: 32,
                        }}
                      >
                        {executing ? "Executing..." : `Confirm & Execute ${m.actionProposal.title}`}
                      </button>
                    ) : (
                      <div style={{ fontSize: 12, color: "#9f1239", fontWeight: 500 }}>
                        ⚠️ {m.actionProposal.block_reason}
                      </div>
                    )}
                  </div>
                )}
              </div>
            ))}
            {loading && (
              <div className="chat-bubble assistant" style={{ fontStyle: "italic", color: "var(--text-dim)" }}>
                Evaluating system architecture and decision ledger...
              </div>
            )}
          </div>

          {/* Quick Suggestion & Operational Control Chips */}
          <div className="chat-chips">
            <button
              type="button"
              className="chat-chip"
              onClick={() => handleSend("What should I do next?")}
              disabled={loading || executing}
              style={{ fontWeight: 600, color: "var(--accent-text)", background: "var(--accent-dim)" }}
            >
              🧭 What should I do next?
            </button>
            <button
              type="button"
              className="chat-chip"
              onClick={() => handleSend("Start optimizer")}
              disabled={loading || executing}
              style={{ fontWeight: 600, color: "var(--green)" }}
            >
              ⚡ Start Optimizer
            </button>
            <button
              type="button"
              className="chat-chip"
              onClick={() => handleSend("Stop optimizer")}
              disabled={loading || executing}
              style={{ fontWeight: 600, color: "var(--amber)" }}
            >
              ⏸️ Stop Optimizer
            </button>
            <button
              type="button"
              className="chat-chip"
              onClick={() => handleSend("Emergency Stop")}
              disabled={loading || executing}
              style={{ fontWeight: 600, color: "var(--red)" }}
            >
              🚨 Emergency Stop
            </button>
            {currentSuggestions.slice(2).map((s, idx) => (
              <button
                key={idx}
                type="button"
                className="chat-chip"
                onClick={() => handleSend(s)}
                disabled={loading || executing}
              >
                💡 {s}
              </button>
            ))}
          </div>

          {/* User Input Bar */}
          <form
            className="chat-input-bar"
            onSubmit={(e) => {
              e.preventDefault();
              handleSend(input);
            }}
          >
            <input
              type="text"
              placeholder={
                activeSignal
                  ? `Ask why ${activeSignal.asset_name || activeSignal.target_asset_id.slice(0, 8)} had setpoint ${activeSignal.setpoint_value} ${activeSignal.unit}, or ask 'what next?'...`
                  : "Type 'what next?', 'start optimizer', 'setup connector', or ask about signals..."
              }
              value={input}
              onChange={(e) => setInput(e.target.value)}
              disabled={loading || executing}
            />
            <button type="submit" disabled={loading || executing || !input.trim()}>
              {loading ? "Analyzing..." : "Send Command / Query"}
            </button>
          </form>
        </div>

        {/* Right Column: Readiness Pipeline & Evidence Inspector */}
        <div className="evidence-stack">
          {/* Card 0: Platform Readiness Checklist */}
          <div className="evidence-tile" style={{ borderColor: readiness?.has_data_source ? "var(--border)" : "#fecaca" }}>
            <div className="evidence-tile-header">
              <span className="evidence-tile-title">🏗️ Pipeline Architecture Readiness</span>
            </div>
            <div>
              <div className="evidence-fact-row">
                <span className="evidence-fact-label">1. Telemetry Ingestion</span>
                <span className="evidence-fact-value">
                  {readiness?.has_data_source ? (
                    <span style={{ color: "var(--green)", fontWeight: 600 }}>Active ({readiness.active_connectors})</span>
                  ) : (
                    <Link to="/connectors" style={{ color: "var(--red)", fontWeight: 600 }}>
                      Missing (Connect) →
                    </Link>
                  )}
                </span>
              </div>
              <div className="evidence-fact-row">
                <span className="evidence-fact-label">2. Portfolio Assets</span>
                <span className="evidence-fact-value">
                  {readiness && readiness.asset_count > 0 ? (
                    <span style={{ color: "var(--green)", fontWeight: 600 }}>{readiness.asset_count} Registered</span>
                  ) : (
                    <Link to="/portfolio" style={{ color: "var(--amber)", fontWeight: 600 }}>
                      0 Assets (Add) →
                    </Link>
                  )}
                </span>
              </div>
              <div className="evidence-fact-row">
                <span className="evidence-fact-label">3. Autonomy Policy</span>
                <span className="evidence-fact-value">
                  <Badge text={readiness?.autonomy_mode || "APPROVAL_REQUIRED"} />
                </span>
              </div>
              <div className="evidence-fact-row">
                <span className="evidence-fact-label">4. Decision Optimizer</span>
                <span className="evidence-fact-value">
                  <Badge text={readiness?.operating_state?.toUpperCase() || "IDLE"} />
                </span>
              </div>
              <div className="evidence-fact-row">
                <span className="evidence-fact-label">5. Safety Interlocks</span>
                <span className="evidence-fact-value">
                  {readiness?.e_stop_active ? (
                    <span style={{ color: "var(--red)", fontWeight: 700 }}>E-STOP ACTIVE</span>
                  ) : (
                    <span style={{ color: "var(--green)", fontWeight: 600 }}>DISARMED (NORMAL)</span>
                  )}
                </span>
              </div>

              {readiness?.next_step && (
                <div style={{ marginTop: 10, padding: "8px 10px", background: "var(--accent-dim)", borderRadius: 6, fontSize: 12 }}>
                  <strong style={{ color: "var(--accent-text)", display: "block", marginBottom: 2 }}>
                    ⚠️ Next Prerequisite: {readiness.next_step.title}
                  </strong>
                  <span style={{ color: "var(--text-dim)" }}>{readiness.next_step.issue}</span>
                </div>
              )}
            </div>
          </div>

          {/* Card 1: Signal Generated */}
          <div className="evidence-tile">
            <div className="evidence-tile-header">
              <span className="evidence-tile-title">🎯 Signal Generated</span>
              {activeSignal && <Badge text={activeSignal.state} />}
            </div>
            {activeSignal ? (
              <div>
                <div className="evidence-fact-row">
                  <span className="evidence-fact-label">Target Asset</span>
                  <span className="evidence-fact-value">{activeSignal.asset_name || activeSignal.target_asset_id.slice(0, 8)}</span>
                </div>
                <div className="evidence-fact-row">
                  <span className="evidence-fact-label">Command Type</span>
                  <span className="evidence-fact-value mono">{activeSignal.command_type}</span>
                </div>
                <div className="evidence-fact-row">
                  <span className="evidence-fact-label">Setpoint</span>
                  <span className="evidence-fact-value" style={{ fontWeight: 700, color: "var(--accent-text)" }}>
                    {activeSignal.setpoint_value} {activeSignal.unit}
                  </span>
                </div>
                <div className="evidence-fact-row">
                  <span className="evidence-fact-label">Created At</span>
                  <span className="evidence-fact-value">{new Date(activeSignal.created_at).toLocaleTimeString()}</span>
                </div>
              </div>
            ) : (
              <div className="muted" style={{ fontSize: 13 }}>No specific signal selected.</div>
            )}
          </div>

          {/* Card 2: Governed Action */}
          <div className="evidence-tile">
            <div className="evidence-tile-header">
              <span className="evidence-tile-title">⚡ Governed Action</span>
              {latestResponse?.action_context?.risk_level && (
                <Badge text={latestResponse.action_context.risk_level} />
              )}
            </div>
            <div>
              <div className="evidence-fact-row">
                <span className="evidence-fact-label">Action Family</span>
                <span className="evidence-fact-value">
                  {latestResponse?.action_context?.action_type || (activeSignal ? activeSignal.command_type : "Scheduled Dispatch")}
                </span>
              </div>
              <div className="evidence-fact-row">
                <span className="evidence-fact-label">Authorized Quantity</span>
                <span className="evidence-fact-value">
                  {latestResponse?.action_context?.quantity !== undefined
                    ? `${latestResponse.action_context.quantity} ${latestResponse.action_context.unit || "kW"}`
                    : activeSignal
                    ? `${activeSignal.setpoint_value} ${activeSignal.unit}`
                    : "—"}
                </span>
              </div>
              <div className="evidence-fact-row">
                <span className="evidence-fact-label">Requires Approval</span>
                <span className="evidence-fact-value">
                  {latestResponse?.action_context?.requires_approval ? "Yes (Manual Gate)" : "No (Autonomous Safe Envelope)"}
                </span>
              </div>
            </div>
          </div>

          {/* Card 3: Reason Behind Signal */}
          <div className="evidence-tile">
            <div className="evidence-tile-header">
              <span className="evidence-tile-title">🧠 Reason Behind Signal</span>
            </div>
            <div>
              {latestResponse?.key_reasons && latestResponse.key_reasons.length > 0 ? (
                <ul style={{ margin: "4px 0 8px", paddingLeft: 16, fontSize: 13 }}>
                  {latestResponse.key_reasons.map((r, i) => (
                    <li key={i} style={{ marginBottom: 4 }}>{r}</li>
                  ))}
                </ul>
              ) : (
                <p className="muted" style={{ fontSize: 13, margin: "4px 0" }}>
                  Dispatched to minimize peak energy tariff while satisfying inverter and state-of-charge envelopes.
                </p>
              )}
              {latestResponse?.binding_constraints && latestResponse.binding_constraints.length > 0 && (
                <div style={{ marginTop: 8 }}>
                  <span style={{ fontSize: 12, fontWeight: 600, color: "var(--text-dim)", display: "block", marginBottom: 4 }}>
                    Binding Constraints:
                  </span>
                  <div className="row" style={{ gap: 4 }}>
                    {latestResponse.binding_constraints.map((c, i) => (
                      <span
                        key={i}
                        className="mono"
                        style={{
                          background: "var(--bg-code)",
                          padding: "2px 6px",
                          borderRadius: 4,
                          fontSize: 11.5,
                          border: "1px solid var(--border)",
                        }}
                      >
                        {c}
                      </span>
                    ))}
                  </div>
                </div>
              )}
            </div>
          </div>

          {/* Card 4: Expected Outcome */}
          <div className="evidence-tile">
            <div className="evidence-tile-header">
              <span className="evidence-tile-title">📊 Expected Outcome</span>
            </div>
            <div>
              <p style={{ fontSize: 13, margin: "4px 0 8px", lineHeight: 1.5 }}>
                {latestResponse?.expected_outcome ||
                  "Maintains battery reserve above safety threshold, reduces reliance on expensive grid import, and prevents renewable curtailment."}
              </p>
              {latestResponse?.decision_context?.scenarios && latestResponse.decision_context.scenarios.length > 0 && (
                <div style={{ marginTop: 8 }}>
                  <span style={{ fontSize: 12, fontWeight: 600, color: "var(--text-dim)", display: "block", marginBottom: 4 }}>
                    Scenario Resilience:
                  </span>
                  <div style={{ fontSize: 12 }}>
                    {latestResponse.decision_context.scenarios.slice(0, 3).map((sc: any, idx: number) => (
                      <div key={idx} className="evidence-fact-row" style={{ padding: "2px 0" }}>
                        <span className="muted">{sc.name}</span>
                        <span style={{ fontWeight: 500 }}>{sc.status}</span>
                      </div>
                    ))}
                  </div>
                </div>
              )}
            </div>
          </div>
        </div>
      </div>
    </div>
  );
}
