# Renewable Energy Orchestrator (REO)

An autonomous, governed, closed-loop decision-and-control platform for coordinating renewable generation (solar & wind), battery energy storage systems (BESS), flexible consumer demand, grid interconnection, and wholesale energy market participation.

**Live Application:** https://reo-web-d7ix5rx7bq-el.a.run.app  
**Demo Video:** https://drive.google.com/file/d/10KbwFBoxSTxhLnkxDWe_xF1ogUdtcyL5/view?usp=drive_link
**Windows Launcher (Latest Release):** https://github.com/akash-8991/renewable_energy_orchestrator/releases/latest

> **Implementation Details:** The platform implementation lives in [`platform/`](platform/README.md), and the reference specification lives in `renewable_energy_orchestrator/`.

---

## 1. Problem Solved

Multi-million-dollar renewable, storage, and grid assets are still widely coordinated with siloed vendor portals and manual spreadsheets—wasting clean energy while consumers pay peak power prices.

Specifically, REO addresses four structural gaps in modern power operations:
1. **Supply Volatility:** Cloud cover and wind gusts swing clean generation within minutes, rendering day-ahead static schedules stale.
2. **Surging, Variable Demand:** Industrial, commercial, and weather-sensitive loads shift rapidly across diurnal, seasonal, and holiday cycles, causing costly imbalance/deviation charges.
3. **Siloed Operations:** Solar inverters, wind turbines, battery management systems (BMS), and energy exchange feeds operate in disconnected tools with no cross-asset optimization.
4. **The "Black-Box AI" Trust Deficit:** High-voltage equipment cannot be controlled by unconstrained LLMs. Control-room operators require deterministic safety guarantees, hard physical limits, explainable plain-language evidence, and auditable human governance.

---

## 2. Solution Overview

REO operates as a **continuous, closed-loop orchestrator** on a rolling decision cycle, strictly separating **predictive intelligence**, **deterministic optimization**, **explainable AI review**, and **governed OT execution**:

```
Field Assets & IoT / SCADA Meters (Solar, Wind, BESS, Consumers, Grid Exchange)
        │  Real-time Telemetry & Historical Load Connectors
        ▼
Digital Twin & Data Quality Layer (Freshness Scoring, Schema Checks, Quarantine)
        │
        ▼
Forecasting Engine (Physics Baselines + ML / LightGBM + Uncertainty Bands q10/q50/q90)
        │
        ▼
Deterministic MILP Optimizer (OR-Tools CBC — Sole Dispatch Authority)
        │  Base Plan + Risk-Averse Alternative + Scenario Stress Tests
        ▼
Independent Feasibility Validator (First-Principles Safety Re-Check)
        │
        ▼
9 Specialist AI Agents (Typed JSON Evidence, Forecast-Gated Escalation & Explanations)
        │
        ▼
Policy Engine & 4-Tier Autonomy Ladder (Observe → Recommend → Approval → Autonomous Bounded)
        │
        ▼
OT Command Gateway (2-Phase Commit: Prepare → Commit → Acknowledge) ──► Physical Assets
        └────────────────── Continuous Closed-Loop Telemetry Feedback ──────────────────┘
```

### Core Operating Decisions
1. **Maximize Clean Energy Self-Consumption:** Prioritizes zero-marginal-cost solar and wind generation to meet consumer load first, minimizing renewable curtailment.
2. **Smart Battery Recharging & Peak Shaving:** Automatically charges discharged BESS units from renewable surplus or low-tariff off-peak windows, and discharges during high-price peaks while respecting State of Charge (SoC) and degradation bounds.
3. **Lowest-Cost Grid / Exchange Procurement:** When weather reduces renewable generation and batteries are depleted, schedules grid imports during the lowest-cost market windows to satisfy demand without outage risk.
4. **Demand & Tariff Lookahead:** Uses rolling 24-hour forecasts of consumer demand, generation, and tariffs to plan procurement and storage proactively rather than reacting to emergencies.

### 4-Tier Autonomy Ladder
Operators govern every site and action class explicitly via **Policy Studio**:
- **Tier 1 — `OBSERVE`:** Monitoring and shadow analysis only (no commands queued).
- **Tier 2 — `RECOMMEND`:** Generates ranked operator recommendations without raising dispatch signals.
- **Tier 3 — `APPROVAL_REQUIRED`:** Queues dispatch signals into the **Approval Inbox** (with optional four-eyes approval for high-risk actions).
- **Tier 4 — `AUTONOMOUS_BOUNDED`:** Dispatches low-risk actions automatically within hard safety bounds backed by a recorded safety case; automatically escalates to human approval if forecast error or agent risk checks trigger.

---

## 3. Multi-Agent Architecture (9 Specialist AI Agents)

REO includes nine domain-specialist LLM agents orchestrated asynchronously in `platform/agent/worker.py` behind a vendor-neutral model gateway (supporting OpenRouter, Gemini, Anthropic, OpenAI, or deterministic mock mode for offline testing).

**Core Safety Principle:** Agents **never** issue equipment commands directly. Every agent outputs strict, schema-validated JSON evidence (`AgentEnvelope`) grounded in cited `evidence_id` records and fails closed (`INSUFFICIENT_EVIDENCE`) on any schema error.

| # | Agent | Responsibility |
| :--- | :--- | :--- |
| 1 | **Data Quality Agent** (`data_quality.py`) | Evaluates telemetry freshness, missing readings, communication gaps, and quarantined rows before trusting a snapshot. |
| 2 | **Forecast Agent** (`forecast_agent.py`) | Reviews point & quantile (`q10`/`q50`/`q90`) spreads, model versions vs. fallbacks, WAPE/MPE accuracy KPIs, and directional bias. |
| 3 | **Asset Agent** (`asset_agent.py`) | Monitors battery State of Health (SoH), thermal stress, warranty cycle budgets, and asset availability constraints. |
| 4 | **Market Agent** (`market_agent.py`) | Evaluates wholesale tariff spreads, arbitrage economics, carbon cost exposure, and demand-response incentives. |
| 5 | **Grid Agent** (`grid_agent.py`) | Checks interconnection import/export headroom, feeder thermal limits, voltage bounds, and line congestion risks. |
| 6 | **Optimisation Reviewer** (`optimisation_reviewer.py`) | Independently audits the MILP solver outcome, binding constraints, and objective weights (`POLICY_BLOCK` if any hard constraint category is unverified). |
| 7 | **Risk / Critic Agent** (`risk_critic.py`) | Adversarial challenger looking for stale state, single-asset concentration, sustained limit saturation, and forecast-error tail risk. |
| 8 | **Governance Agent** (`governance_agent.py`) | Classifies overall decision risk tier (`LOW`/`MEDIUM`/`HIGH`/`CRITICAL`) and determines whether human approval is required based on policy, constraints, and forecast KPIs. |
| 9 | **Explanation Agent** (`explanation_agent.py`) | Translates the plan, trade-offs, binding constraints, and forecast uncertainty into plain-language control-room explanations. |

### Active Forecast-Based Agent Gating
Every agent receives the portfolio's **forecast trajectory** (peak demand timing, deficit hours, uncertainty spread) and **model accuracy KPIs** (WAPE, MPE, Peak WAPE). If model error exceeds guardrails, uncertainty spread widens excessively, or `forecast` / `risk_critic` / `governance` agents flag elevated risk, the worker actively escalates queued signals to `approval_required` and creates pending records in the **Approval Inbox**.

---

## 4. Forecasting Approach & ML Pipeline

REO combines **physics-based baselines** (diurnal solar curves, cubic wind power curves, and live Open-Meteo weather integration) with a **5-stage Machine Learning demand forecasting pipeline** (`platform/policy/train_statement1.py` and `platform/packages/reo_common/reo_common/forecast_ml.py`):

1. **Data Pre-processing:**
   - **Missing & Invalid Data Handling:** Audits null and negative interval readings; applies cold-start median imputation for unseen assets/meters.
   - **Outage Filtering:** Excludes dead-meter / zero-voltage outage intervals from training baselines while keeping raw validation intervals untouched for realistic evaluation.
   - **Outlier Treatment:** Applies per-asset upper winsorization at $\max(P_{99.5},\; Q_{75} + 3 \cdot \text{IQR})$ strictly on the training split to prevent meter-rollover spikes from distorting model splits.
   - **Multi-collinearity Check & Pruning:** Computes pairwise Pearson correlation ($|r| > 0.90$) and iterative Variance Inflation Factor ($\text{VIF} > 10.0$), dropping redundant collinear predictors prior to model fitting.
2. **Feature Engineering:**
   - Calendar & cyclical Fourier harmonics (15-minute slot-of-day, day-of-week, weekend, day-of-year), regional public holiday/festival flags, seasonal regimes, and morning/evening peak indicators.
   - Orthogonalized per-asset scale, volatility (coefficient of variation), recent trend momentum, and diurnal shape ratios.
3. **Chronological Data Preparation:**
   - Strict time-ordered **Train → Validation → Test** splits with zero data leakage (outlier fences, asset profiles, and z-score scalers are fit strictly on training data).
4. **Model Training, Comparison & Hyperparameter Finetuning:**
   - **Primary Model — LightGBM (Gradient Boosted Trees):** Hyperparameter-tuned across loss functions (L1, Huber, L2), leaf counts, learning rates, and L1/L2 regularization with validation early stopping, then refitted on combined Train + Validation data.
   - **Linear Benchmark — Ridge Regression:** L2 regularization (`alpha`) grid-searched on the VIF-pruned standardized feature set.
   - **Utility Persistence Baseline:** Same-Time-Last-Week (STLW) persistence model.
   - **Calibrated Uncertainty Bands:** Empirical `q10` and `q90` prediction intervals derived from held-out hourly residuals.
5. **Evaluation KPIs, Live Inference & Exports:**
   - **Regression Accuracy KPIs:** **WAPE** (Weighted Absolute Percentage Error), **MPE** (Mean Percentage Error / directional bias), **Weighted MPE**, **Peak-Hour WAPE**, **MAE**, and **RMSE**.
   - **Peak-Event Discrimination (ROC-AUC):** Compares **Train vs. Test ROC-AUC** curves for high-demand peak-event detection ($\ge$ per-asset 75th percentile load) to verify generalization without overfitting.
   - **Live Uploaded Dataset Inference:** Uploading any `.parquet` or `.csv` consumption load dataset in the Dashboard runs live LightGBM inference, refreshes charts/KPIs, and recomputes live WAPE, MPE, and Test ROC-AUC when actuals are included.
   - **CSV & Multi-File Excel Export:** Exports forecast results as `<YYYY-MM-DD>_1.csv` or `<YYYY-MM-DD>_1.xlsx`, automatically splitting Excel downloads into `<YYYY-MM-DD>_1.xlsx`, `<YYYY-MM-DD>_2.xlsx`, … (1M rows per workbook) when datasets exceed Excel's worksheet row limit.

---

## 5. Deterministic Optimization & Safety Spine

While ML and AI agents handle forecasting and explainability, **every dispatch setpoint is computed deterministically** (`platform/policy/solver.py`):

- **Solver:** Mixed-Integer Linear Programming (**MILP**) powered by **Google OR-Tools (CBC)** over a rolling 24-hour horizon.
- **Hard Technical & Safety Constraints (Never Penalty Terms):**
  - Portfolio power balance at every time step: $\text{Renewables} - \text{Curtailment} + \text{BESS Discharge} - \text{BESS Charge} + \text{Grid Import} - \text{Grid Export} = \text{Demand} - \text{Shed}$.
  - Mutually exclusive binary modes for battery charge/discharge and grid import/export.
  - Strict BESS State of Charge ($\text{SoC}_{\min} \le \text{SoC}_t \le \text{SoC}_{\max}$), round-trip efficiency physics, and power limits.
  - Maximum grid import/export capacity, congestion derates, and maximum consumer load-shedding fractions.
- **Weighted Multi-Objective Function:** Minimizes weighted grid procurement cost, carbon emissions cost, battery cycling degradation, renewable curtailment penalty, and unserved-energy reliability penalty.
- **Risk-Averse & Scenario Stress Testing:** Every cycle also solves a conservative tail-risk alternative and forward-looking shock scenarios (cloud drop, price spike, battery outage, line congestion).
- **Independent Feasibility Validator & OT Gateway:** `platform/guardrails/validator.py` re-checks every solver output from first principles before any signal is built. Approved signals pass through the segregated **OT Command Gateway** via a two-phase commit (`prepare` → `commit` → `acknowledge`) with emergency-stop (`E-Stop`) and hash-chained SHA-256 audit logging.

---

## 6. How to Use the Platform

1. **Log In:** Open the web dashboard (local `http://localhost:5173` or live Cloud Run URL) and sign in with your tenant slug, email, and password (or enable OIDC SSO in Configuration Studio).
2. **Connect Data Sources (`Connector Studio`):** Activate a database, table/file, IoT stream, weather, or market connector. Verify healthy ingestion and zero quarantined schema errors.
3. **Start the Optimizer (`Portfolio Operations`):** Click **Start Optimizer** to activate the live decision cycle. Once running, the Dashboard unlocks:
   - Live generation, demand, and battery SoC KPIs.
   - **Generation, Demand, Battery & 24h Forecast Trend** chart (with toggleable ML forecast overlay).
   - **Demand Forecasting & Accuracy KPIs** section (WAPE, MPE, Peak WAPE, Validation Actual vs. Forecast, **ROC-AUC Train vs. Test** curve, and ML Pipeline Audit).
4. **Run Live Forecasts & Export Data:** Inside the Forecasting section's **Test / Uploaded Forecast** tab, upload any `.parquet` or `.csv` consumption load dataset to run live LightGBM inference and download results via **⬇ CSV** or **⬇ Excel** (`<Today's_Date>_<File_No.>`).
5. **Configure Governance (`Policy Studio`):** Set autonomy mode (`OBSERVE`, `RECOMMEND`, `APPROVAL_REQUIRED`, or `AUTONOMOUS_BOUNDED`), risk ceilings, and objective weights.
6. **Review & Approve (`Decision Ledger`, `Approval Inbox`, `Live Signal Monitor`):** Inspect MILP plans, scenario stress tests, and specialist agent findings; approve or reject pending actions in **Approval Inbox**; track 2-phase commit dispatch states in **Live Signal Monitor**; or click **Explain** to query decisions in **Signal Chat**.
7. **Audit & Export (`Audit & Exports`):** Review the tamper-evident hash-chained audit trail and generate Excel evidence packs.

---

## 7. Deployment Methodology

REO supports three deployment paths from the same containerized codebase:

### A. Local Development & Testing (Docker Compose)
```bash
docker compose -f platform/infrastructure/docker-compose.yml up -d --build
```
Starts the complete 12-service stack locally: `api` (`:8000`), `web` (`:5173`), `optimizer-worker`, `agent-worker`, `export-worker`, `edge-simulator`, `ot-gateway-sim` (`:8010`), `postgres` (TimescaleDB, `:5433`), `redis` (`:6380`), `seaweedfs` (S3-compatible storage, `:9000`), `source-db` (`:5434`), and `keycloak` (`:8081`).

### B. One-Click Windows Desktop (`REO-Launcher.exe`)
Download `REO-Launcher.exe` from the [GitHub Releases](https://github.com/akash-8991/renewable_energy_orchestrator/releases/latest) page (automatically compiled on Windows runners via `.github/workflows/build-launcher.yml`). The standalone Tkinter launcher manages Docker Compose startup, health checks, and browser launch with zero CLI setup.

### C. Production Cloud Deployment (Google Cloud Platform)
Provisioned via Terraform (`platform/infrastructure/terraform_gcp/`) and automated via `platform/infrastructure/deploy_gcp.sh`:
- **Compute:** Serverless containers on **Google Cloud Run** (`reo-api`, `reo-web`, `reo-optimizer-worker`, `reo-agent-worker`, `reo-export-worker`, `reo-edge-simulator`, `reo-ot-gateway-sim`).
- **Data & Messaging:** **Cloud SQL for PostgreSQL** (private VPC), **Memorystore for Redis** (Streams & cache), and **Cloud Storage** (object storage & GCSFuse mounts).
- **Networking & Security:** Dedicated VPC + **Serverless VPC Access Connector**, **Artifact Registry** for container images, **Secret Manager** for encrypted credentials, **Cloud IAM** least-privilege workload service accounts, and optional **OIDC/Keycloak SSO**.

---

## Repository Structure

```
renewable_energy_orchestrator/   Reference architecture & client specification documents
platform/
├── backend/                     FastAPI REST API, ingestion, live LightGBM inference & exports
├── frontend/                    React + TypeScript + Vite operator dashboard (14 workspaces)
├── policy/                      OR-Tools MILP optimizer, forecasting pipeline & autonomy engine
├── agent/                       9 specialist LLM agents & forecast-gated worker loop
├── guardrails/                  First-principles feasibility validator, PII/SSRF & OT gateway
├── evaluation/                  Agent observability & evaluation harness
├── models/ & database/          Canonical SQLAlchemy schema, Alembic migrations & seed
├── output/                      Hash-chained audit log & Excel evidence-pack worker
├── packages/reo_common/         Shared kernel (model gateway, Redis bus, RBAC, runtime loader)
├── launcher/                    Standalone Windows desktop launcher (REO-Launcher.exe)
└── infrastructure/              Docker Compose, GCP Terraform IaC & Cloud Run deploy scripts
```
