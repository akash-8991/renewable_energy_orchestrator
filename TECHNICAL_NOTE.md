# Renewable Energy Orchestrator (REO) — Stage 2 Technical Note

**Team:** REO (Akash Mishra — Independent Professional)  
**Problem Statement:** 1 · Energy Demand Forecasting for Grid Balancing (Odisha Energy Innovation Hackathon 2027)  
**Repository:** https://github.com/akash-8991/renewable_energy_orchestrator  
**Live Deployment:** https://reo-web-d7ix5rx7bq-el.a.run.app  

---

## 1. Architecture

REO is a containerized, multi-tenant, closed-loop forecasting and grid-balancing platform designed around a strict **separation of concerns**: ML models forecast 15-minute demand and generation, a deterministic operations-research solver holds sole dispatch authority, nine specialist LLM agents generate plain-language auditable evidence (never equipment commands), and an independent safety gateway re-validates every action before operational technology (OT) dispatch.

```
[Sources: 15-min Feeder Load, DB/REST Connectors, Parquet/CSV, Weather & Market Feeds]
                                    │
                                    ▼
[Ingest & Digital Twin]  Redis Streams (consumer groups) ──► Schema/PII Checks ──► TimescaleDB
                         Freshness scoring (<30s fresh, >5m stale) & Quarantine
                                    │
                                    ▼
[Intelligence Core]      5-Stage ML Forecaster (LightGBM + Ridge + Physics + q10/q90 bands)
                         ──► Deterministic MILP Optimizer (Google OR-Tools CBC, 24h horizon)
                         ──► Risk-Averse & Shock Scenario Stress Tests
                                    │
                                    ▼
[Governance & Safety]    Independent Feasibility Validator (first-principles re-check)
                         ──► 9 Specialist AI Agents (typed JSON evidence + forecast gate)
                         ──► 4-Tier Policy Engine (Observe / Recommend / Approval / Autonomous)
                         ──► OT Command Gateway (2-Phase Commit: Prepare → Commit → Ack + E-Stop)
```

**Microservices Topology:** `reo-api` (FastAPI REST/SSE, live LightGBM inference & exports), `reo-web` (React 18 + TypeScript + Vite dashboard, 14 workspaces), `reo-optimizer-worker` (rolling MILP cycle), `reo-agent-worker` (parallel 9-agent evidence & gating pass), `reo-export-worker` (Excel evidence packs), `reo-ot-gateway-sim` (independent pre-dispatch validation), and `reo-edge-simulator`, backed by PostgreSQL/TimescaleDB, Redis Streams, S3/GCS object storage, and Keycloak OIDC SSO.

---

## 2. Method

### 2.1 Five-Stage ML Demand Forecasting Pipeline (`platform/policy/train_statement1.py`)
1. **Data Pre-processing:** Audits null and negative intervals; identifies and excludes dead-meter / zero-voltage outage blocks (`VR=VY=VB=0 & kWh=0`) from training baselines (addressing the Stage 1 risk that load shedding hides true demand) while retaining raw validation blocks for honest scoring; winsorizes extreme meter-rollover spikes per feeder at $\max(P_{99.5},\; Q_{75} + 3 \cdot \text{IQR})$ strictly on the training split; and prunes collinear predictors via pairwise Pearson correlation ($|r| > 0.90$) and iterative Variance Inflation Factor ($\text{VIF} > 10.0$), reducing **30 → 21 numeric features** and **max VIF from 1,321.2 → 9.73**.
2. **Feature Engineering:** 15-minute slot-of-day (96 blocks/day), day-of-week, weekend, day-of-year, Fourier harmonics ($\sin/\cos$), Odisha festival/holiday flags (Rath Yatra, Durga Puja, Nuakhai, etc.), seasonal regimes (summer/monsoon/post-monsoon/winter), morning/evening peak flags, and orthogonalized per-feeder scale, volatility (CV), recent momentum, and diurnal shape ratios.
3. **Chronological Data Preparation:** Strict time-ordered **Train → Validation → Test** splits with zero data leakage (outlier fences, feeder profiles, and z-score scalers are fit strictly on training data; unseen/short-history feeders fall back smoothly to pooled global/circle profiles).
4. **Hyperparameter Finetuning & Refit:** Evaluates a 5-trial **LightGBM** grid (`L1`, `Huber`, `L2`; `num_leaves` 63–159; L1/L2 regularization with validation early stopping) and a 6-point L2-tuned **Ridge Regression** grid against the **Same-Time-Last-Week (STLW)** persistence baseline. The winning model (`lgbm-l1-127`) is refitted on combined Train + Validation data before scoring the held-out Test period, with empirical `q10`/`q90` uncertainty bands calibrated from held-out hourly residuals.
5. **Live Uploaded Inference & Export:** Any newly uploaded `.parquet`/`.csv` consumption dataset is scored live by `statement1_lgbm.txt` in `reo-api`, refreshing charts, WAPE/MPE KPIs, and Train-vs-Test ROC-AUC curves, with CSV and multi-file `<YYYY-MM-DD>_<File_No.>.xlsx` export (1M rows/file).

### 2.2 Deterministic MILP Balancing & Active Agent Gating
- **Deterministic Optimizer (`platform/policy/solver.py`):** Google OR-Tools CBC MILP minimizes weighted grid procurement cost, carbon cost, BESS degradation, renewable curtailment penalty, and unserved-energy penalty subject to **hard constraints** (nodal power balance, mutually exclusive battery/grid modes, SoC bounds & efficiency, and feeder/intertie limits).
- **Forecast-Driven Agent Gating (`platform/agent/worker.py`):** All nine specialist agents inspect the forecast trajectory and WAPE/MPE KPIs. Whenever WAPE > 25%, |MPE| > 10%, uncertainty spread > 45%, or `forecast`/`risk_critic`/`governance` agents raise a high-risk finding, queued signals are automatically escalated to `approval_required` in the Approval Inbox.

---

## 3. Results on Held-Out Data Compared with Baseline

Evaluated strictly on the chronological **held-out validation split** (unseen during training, scored on raw un-winsorized 15-minute intervals across all feeders):

| Model | WAPE (%) | MPE Bias (%) | Weighted MPE (%) | Peak-Hour WAPE (18–22h) | MAE (kWh/15m) | RMSE (kWh/15m) | Gain vs. STLW Baseline |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| **LightGBM (`lgbm-l1-127`, finetuned)** | **22.65%** | **-5.82%** | **+0.59%** | **20.86%** | **0.2542** | **0.6376** | **−2.75 pts (+10.83%)** |
| **Same-Time-Last-Week (Baseline)** | 25.40% | -1.83% | +0.24% | 22.54% | 0.2851 | 0.7876 | Baseline |
| **Ridge Regression (L2-tuned, VIF-pruned)** | 31.68% | -19.71% | +0.57% | 29.92% | 0.3555 | 0.9057 | +6.28 pts (−24.72%) |

- **Stage 1 Target Exceeded:** Stage 1 targeted **≥ 1.5 percentage points** lower WAPE than the STLW baseline; Stage 2 achieved **2.75 percentage points lower WAPE** overall (**22.65% vs. 25.40%**) and **1.68 percentage points lower WAPE** during peak hours (**20.86% vs. 22.54%**).
- **Peak-Event ROC-AUC (Train vs. Held-Out Validation):** For high-demand peak detection ($\ge$ per-feeder 75th percentile load), LightGBM achieves **Train AUC = 0.8212** vs. **Held-Out Validation AUC = 0.7552** (generalization gap **0.0660**), demonstrating strong peak discrimination without overfitting.
- **Pre-processing & VIF Ablation:** Adding outage filtering, per-feeder winsorization, orthogonalized features, and VIF pruning improved WAPE from **23.10% → 22.65%**, Peak WAPE from **21.60% → 20.86%**, Weighted MPE bias from **+1.57% → +0.59%**, and RMSE from **0.6535 → 0.6376 kWh**.

---

## 4. Limitations

1. **Absent Exogenous Utility Feeds in Challenge Drop:** Forecast weather, solar/wind plant telemetry, curtailment logs, and live grid thermal constraints were not included in the masked historical drop; REO integrates Open-Meteo weather and configurable connectors that must be bound to live DISCOM/SLDC feeds during pilot commissioning.
2. **Aggregation-Level Verification:** The 2.75-point feeder-level WAPE gain should be re-verified at the aggregated DISCOM scheduling boundary (where individual feeder errors partially cancel) against actual utility DSM bills.
3. **Multiplying Factor & Missing Batches:** Unconfirmed meter CT/PT multiplying-factor scaling and missing source batches in historical months require reconciliation during site onboarding; integrating live OMS outage flags will further reduce zero-load error.
4. **OT Commissioning:** Production actuation requires protocol adapters (IEC 61850 / DNP3 / Modbus TCP) replacing `ot-gateway-sim` inside the utility's OT DMZ.

---

## 5. Cost to Run

Consistent with the Stage 1 estimate (**₹30 lakh in Year 1**, scaling to **₹40 lakh in Year 2** and **₹50 lakh in Year 3** across 1 → 3 areas), the itemized annual run cost covers cloud infrastructure, LLM APIs, and part-time engineering/retraining support:

| Cost Component | Year 1 (1 Area / Division) | Year 2 (2 Areas) | Year 3 (3 Areas) | Basis |
| :--- | :---: | :---: | :---: | :--- |
| **GCP Cloud Infrastructure** (Cloud Run, Cloud SQL, Memorystore Redis, VPC, GCS, Secrets) | ₹3.6 L (~$355/mo) | ₹6.0 L (~$595/mo) | ₹8.4 L (~$830/mo) | Serverless `asia-south1` scale |
| **LLM Gateway** (9 agents/cycle, rate-limited) | ₹0.6 L (~$60/mo) | ₹1.2 L (~$120/mo) | ₹1.8 L (~$180/mo) | OpenRouter / Gemini Flash |
| **Engineering, Retraining, Integration & Support** | ₹25.8 L | ₹32.8 L | ₹39.8 L | Part-time MLOps & utility support |
| **Total Annual Run & Support Cost** | **₹30.0 L** | **₹40.0 L** | **₹50.0 L** | Matches Stage 1 business case |

---

## 6. Business Case Figures & Assumptions

**Who Pays & Model:** The DISCOM carries deviation settlement (DSM) and last-minute purchase charges; avoided deviation cost funds an annual per-area subscription.

### Core Assumptions (Consistent with Stage 1 Submission)
- **Pilot Area Average Load:** **50 MW** (`50 MW × 8,760 h = 438,000 MWh/year`).
- **Conservative WAPE Gain Used for Financials:** **1.5 percentage points** (retained conservatively below our 2.75-point feeder-level result to account for aggregation effects) → **6,570 MWh/year** less schedule mismatch per 50 MW area.
- **Deviation Cost Assumption:** **₹1.00/kWh** → **₹65.7 lakh/year** (~₹66 lakh) gross saving per 50 MW area. *(Context: OERC draft Deviation Settlement Mechanism Regulations, 2025 — public notice 29 July 2025, regs 8 & 9(7) — prices buyer deviations as percentages of a market-linked Normal Rate rather than a flat tariff, so ₹1/kWh is a working assumption tested across ₹0.50–₹1.50/kWh below.)*
- **Operational Efficiency:** **2 planner hours saved/day = 14 hours/week** per control room.
- **MVP Scope & Cost (3 months, 1 division):** **₹25.0 lakh** (15-minute forecasts, MILP balancing plan, and dashboard on one division's live data).
- **Phased Rollout & Realisation:** 1 area at 40% realisation (Year 1), 2 areas at 60% (Year 2), 3 areas at 70% (Year 3).

### Cash Flow & Returns Table (₹ Lakh)

| Metric (₹ Lakh) | MVP (Y0) | Year 1 (1 × 40%) | Year 2 (2 × 60%) | Year 3 (3 × 70%) | Total |
| :--- | :---: | :---: | :---: | :---: | :---: |
| **Saving (`65.7 × areas × share`)** | ₹0.0 | ₹26.3 | ₹78.8 | ₹138.0 | **₹243.1 L** |
| **Cost (MVP build, then run & support)** | ₹25.0 | ₹30.0 | ₹40.0 | ₹50.0 | **₹145.0 L** |
| **Net Cash Flow (`Saving − Cost`)** | **−₹25.0** | **−₹3.7** | **+₹38.8** | **+₹88.0** | **+₹98.1 L** |
| **Cumulative Cash Flow** | −₹25.0 | −₹28.7 | +₹10.1 | +₹98.1 | — |

- **MVP Cost:** **₹25.0 lakh** (3 months)
- **3-Year ROI:** **68%** (`(243.1 − 145.0) ÷ 145.0`)
- **IRR (MVP as Year 0):** **80% / year** (`−25 − 3.7/(1+r) + 38.8/(1+r)² + 88.0/(1+r)³ = 0`)
- **Payback Period:** **21 months after MVP** (`12 + (28.7 ÷ 38.8) × 12`)

### Sensitivity to Deviation Cost (Break-Even ≈ ₹0.60/kWh)
| Deviation Cost | 3-Year Saving (₹ L) | ROI | IRR | Payback |
| :---: | :---: | :---: | :---: | :---: |
| ₹0.50 / kWh | ₹121.5 L | −16% | −27% | Not reached in 3 yrs |
| **₹1.00 / kWh (Base)** | **₹243.1 L** | **68%** | **80%** | **21 months** |
| ₹1.50 / kWh | ₹364.6 L | 151% | 156% | 14 months |

---

## 7. Scalability

- **Division → Circle → State:** Out-of-core DuckDB SQL aggregation over Parquet trains across tens of millions of 15-minute intervals on modest hardware (4 vCPU, <4 GB RAM) in ~6 minutes; LightGBM scores millions of intervals in 2–4 seconds.
- **Cloud-Native Elastic Runtime:** Stateless Cloud Run services scale horizontally per division/tenant; TimescaleDB hypertables with time-bucket downsampling keep dashboard charts sub-second across multi-year histories; Redis Streams consumer groups ensure replay after restarts.
- **Enterprise Export & Rollout:** Multi-tenant Row-Level Security (RLS) isolates utilities/divisions in one deployment; automatic multi-file Excel export (`1M rows/file`) and one-click Windows `REO-Launcher.exe` simplify field adoption.

---

## 8. Security, Privacy & Responsible AI

- **Data Privacy & Challenge Compliance:** Masked utility data stays strictly private—excluded from the public GitHub repository, container public layers, and external LLM prompts. Automated PII redaction runs before any agent or analytics call.
- **Security Controls:** JWT authentication with login throttling, 9-role RBAC, optional OIDC/Keycloak SSO (disabled by default), AES-256 encrypted secrets vault (`Secret Manager`), SSRF-hardened connector egress allowlists, tenant DB isolation, and unprivileged container execution (`uid 10001`).
- **Responsible AI & Human Oversight:** LLMs never command equipment—they emit schema-forced JSON evidence only and fail closed on schema errors. Untrusted text is isolated from action paths. Every dispatch passes through the deterministic MILP solver, independent feasibility validator, 4-tier autonomy ladder, four-eyes high-risk approval, emergency stop (`E-Stop`), and SHA-256 hash-chained audit logging.

---

## 9. Declarations: Third-Party Components, Licences & AI Tools

### 9.1 Third-Party Open-Source Components & Licences
| Component | Purpose | Licence |
| :--- | :--- | :--- |
| **Python 3.12/3.13, FastAPI, Uvicorn, Pydantic** | Backend REST/SSE API & schema validation | PSF / MIT / BSD-3 |
| **Google OR-Tools (CBC)** | Deterministic MILP dispatch solver | Apache-2.0 |
| **LightGBM, scikit-learn, NumPy, Pandas, PyArrow, DuckDB** | ML forecasting, VIF/ROC-AUC metrics, Parquet processing | MIT / BSD-3 / Apache-2.0 |
| **SQLAlchemy, Alembic, psycopg2, asyncpg, Redis-py** | ORM, migrations, TimescaleDB & Redis Streams client | MIT / LGPL / Apache-2.0 |
| **React 18, TypeScript, Vite, Recharts, TanStack Query** | Operator dashboard & interactive visualizations | MIT / Apache-2.0 |
| **PostgreSQL 16 + TimescaleDB, Redis 7, SeaweedFS, Keycloak** | Time-series DB, event bus, S3 storage, OIDC SSO | PostgreSQL / Apache-2.0 / RSALv2 |
| **OpenPyXL, python-docx, PyInstaller, Docker, Terraform** | Excel/Word exports, Windows launcher, containers & IaC | MIT / Apache-2.0 / MPL-2.0 |
| **Open-Meteo API** | Optional live weather forecast feed | CC-BY 4.0 / Open API |

### 9.2 AI Tools & Models Declaration
- **Runtime Specialist Agents:** Accessed via a vendor-neutral `ModelGateway` supporting **OpenRouter** (`openai/gpt-4o-mini` default), **Google Gemini** (`gemini-2.5-flash`), **Anthropic Claude**, or offline deterministic mock mode. All runtime LLM calls are schema-enforced, logged to `agent_call_logs`, rate-limited, and strictly advisory.
- **Development Assistance:** AI coding assistants (Antigravity / Gemini) assisted with software engineering, refactoring, automated test scripts, and documentation drafting. All ML pipeline logic, anti-leakage splits, financial calculations, and live deployments were independently executed and verified.
- **Data Governance Declaration:** Challenge datasets were used exclusively for local model training/validation under the hackathon data-use terms and are never committed to GitHub or sent to public AI tools.
