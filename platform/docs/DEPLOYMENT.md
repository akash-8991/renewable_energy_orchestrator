# Deployment guide

**Windows, no terminal at all?** See **Part 0** — download one `.exe`, run it, paste an API key.
Otherwise: **Part A** runs the whole platform on your own machine with Docker Compose from a
terminal (5–10 minutes, free). **Part B** hosts it for real on AWS using the Terraform in
`infrastructure/terraform/` (~45–60 minutes the first time, real AWS cost — see the estimate in
that section before you start). **Part C** provides the full Google Cloud Platform (GCP) deployment using Google Cloud Run (and GKE Autopilot), Cloud SQL for PostgreSQL, and Memorystore Redis.

Every command below is written to be copy-pasted as-is from `platform/` unless a step says
otherwise.

**This guide gets the platform running.** Once it's up, switch to **`docs/USAGE_GUIDE.md`** for the
operator runbook — logging in, creating users/tenants, connecting a real backend database, weather
feed, market-data site, IoT source, LLM provider and SSO setup, RBAC roles, and (read this one) what
the battery-charging/renewable-optimization SCADA control question does and doesn't cover today. Its
last section walks through every one of those from the dashboard alone, with no API calls at all,
for anyone who'd rather not use curl/Postman/scripts.

---

## Part 0 — One-click Windows launcher (no terminal, no `git clone`)

For anyone who just wants the dashboard running without touching a command line: download
**`REO-Launcher.exe`** from the repo's **Releases** page
(https://github.com/akash-8991/renewable_energy_orchestrator/releases) and double-click it.

What it does, in order:

1. Checks that Docker Desktop is installed and running — if not, it links you to
   https://www.docker.com/products/docker-desktop/ and lets you retry once it's up. This is the
   only other thing you need installed; the launcher itself needs nothing (no Python, no Git, no
   Node).
2. Downloads this repo's `platform/` source straight from GitHub into a per-user app-data folder
   (`%LOCALAPPDATA%\REOPlatform` on Windows) — no manual `git clone` needed.
3. Asks you to pick an LLM provider (OpenRouter/Anthropic/OpenAI) and paste an API key — or skip
   for the free, deterministic mock provider — and writes it into `infrastructure/.env` for you.
4. Runs `docker compose up -d --build` (first run: 5–15 minutes while images build), waits for the
   API to report healthy, then runs the same idempotent `database/seed.py` from A6 below.
5. Opens the dashboard at http://localhost:5173 in your default browser and shows the demo login
   from A7's table.

Re-running the launcher later re-fetches the latest source from GitHub every time (cheap — a few
MB — and means a fix pushed upstream reaches you on your next launch instead of being stuck behind
a stale local copy) but reuses the already-built Docker images, so only a genuine code change
triggers a rebuild. A "Stop platform" button in the launcher's final screen runs
`docker compose down` when you're done. Everything past this point (A1–A10, B, C) is the
command-line path the launcher automates — read on if you want to run it by hand, customize it, or
you're not on Windows.

To build `REO-Launcher.exe` yourself instead of downloading a release build: see
`.github/workflows/build-launcher.yml` (a `workflow_dispatch` or push to `platform/launcher/**`
builds it on `windows-latest` and uploads it as an Actions artifact), or run
`pyinstaller --onefile --windowed --name REO-Launcher platform/launcher/reo_launcher.py` yourself
on Windows with `pip install pyinstaller`.

---

## Part A — Run it locally

### A1. Install prerequisites

1. **Docker Desktop** — download from https://www.docker.com/products/docker-desktop/ and install
   it for your OS. Open it once and confirm it says "Docker Desktop is running" (whale icon in
   your menu bar/system tray). Everything else in this platform runs *inside* Docker, so this is
   the only heavyweight install you need for Part A.
2. **Git** — `git --version` in a terminal; if that fails, install from https://git-scm.com/downloads.
3. (Optional, only needed if you want to run the Python test suite outside Docker) **Python 3.12+**.

### A2. Get the code

```bash
git clone <your-fork-or-repo-url>
cd Hackathon_ET_Accenture/platform
```

### A3. Get an OpenRouter API key (optional but recommended)

The platform defaults to a **mock** model gateway with zero setup — every agent still runs and
returns schema-valid responses, so you can see the whole pipeline work with no API key at all. For
*real* LLM reasoning:

1. Open https://openrouter.ai in your browser and sign up (or sign in).
2. Click your account menu (top right) → **Keys** (or go directly to
   https://openrouter.ai/settings/keys).
3. Click **Create Key**, give it a name (e.g. `reo-local`), and copy the value — it starts with
   `sk-or-v1-`. You will not be able to see it again after leaving the page.
4. Add a small amount of credit on the **Credits** page if your account is new (OpenRouter is
   pay-as-you-go; `openai/gpt-4o-mini`, the platform's default model, costs fractions of a cent per
   agent call).

### A4. Configure environment variables

`docker compose` reads a `.env` file from the same folder as `docker-compose.yml`
(`infrastructure/`). Easiest: run the helper script, which creates it from `.env.example` if
needed and prompts for the key with hidden input (never echoed, never in shell history):

```bash
./infrastructure/set_api_key.sh OPENROUTER_API_KEY
```

It also offers to set `MODEL_PROVIDER=openrouter` to match. Re-run it any time to rotate the key
or switch provider (`GEMINI_API_KEY`/`ANTHROPIC_API_KEY`/`OPENAI_API_KEY` are supported the same way).

Or by hand: `cp .env.example infrastructure/.env`, then open `infrastructure/.env` in your editor
and fill in:

```bash
MODEL_PROVIDER=openrouter
OPENROUTER_API_KEY=sk-or-v1-...          # from step A3; leave MODEL_PROVIDER=mock and skip this to run with no key
OPENROUTER_MODEL=openai/gpt-4o-mini
```

`infrastructure/.env` is in `.gitignore` — it will never be committed. Never paste a real API key
into any file that isn't gitignored.

### A5. Bring the stack up

```bash
cd infrastructure
docker compose up -d --build
```

**Object storage: SeaweedFS, not MinIO.** This was MinIO until MinIO discontinued free
distribution of its Docker images entirely (`minio/minio`/`minio/mc` on Docker Hub, and even the
`dl.min.io` binary download server, all now return access-denied/410 — not a version bump, a full
shutdown of their free channel). SeaweedFS's S3 gateway is a verified drop-in: the app code only
ever does plain boto3 S3 calls (put/get object, presigned URLs), nothing MinIO-specific, so nothing
above changes except the container running underneath `S3_ENDPOINT_URL`.

First run pulls base images (including a real Keycloak identity-provider image for SSO login — see
A7 below) and builds 9 containers — expect 3–8 minutes depending on your connection. Watch progress
with:

```bash
docker compose ps
```

Wait until every row shows `Up` (and `healthy` for `postgres`/`redis`/`seaweedfs`/`source-db`). Then
check the API directly:

```bash
curl http://localhost:8000/health
# {"status":"ok"}
```

### A6. Seed the reference tenant

This creates the demo utility's portfolio (5 solar farms, 3 wind farms, 2 battery units, 6
consumer load groups, one grid interconnection) and one login per role:

```bash
docker compose run --rm api python /app/platform/database/seed.py
```

You'll see a line ending `demo login: any email above / password 'Password123!' / tenant_slug
'demo-utility'`.

### A7. Open the dashboard

1. Open your browser to **http://localhost:5173**.
2. Log in with:
   - Tenant slug: `demo-utility`
   - Email: any seeded email from the table below
   - Password: `Password123!`
3. You should land on **Portfolio Operations** showing an **idle** state — a fresh tenant doesn't
   start making decisions on its own. Starting requires an active `database` or `data_table`
   connector in Connector Studio:
   - Go to **Connector Studio**, register a `database` connector (e.g. the bundled `source-db`
     reference database) or a `data_table` connector (a CSV/JSON/XLSX path or link), have a
     *different* user activate it (maker-checker — e.g. `tenant.admin` creates, `platform.admin`
     activates), then back on Portfolio Operations click **Start Optimizer** (enabled once
     `has_data_source=true`).
   - **Document Intake** (`POST /ingestion/files`/`/ingestion/documents`, API-only — no dashboard
     page) is a separate, independent ingestion path — uploading a `.csv`/`.json`/`.xlsx`
     (structured telemetry) or `.pdf`/`.png`/`.jpg`/`.docx` (a document, read via vision or
     extracted text) really does ingest the data, but by design it no longer auto-starts the
     optimizer; only the Connector Studio route above does that. See `docs/USAGE_GUIDE.md` §6 for
     the curl walkthrough. `market_energy_purchase`/`iot` connectors also ingest real data (a price
     forecast series / telemetry — see A9a) but likewise don't count toward this gate;
     `generic`/`scada` remain registration/reachability-test only (see `ARCHITECTURE.md`).
4. Once started, Portfolio Operations fills in with live generation/demand numbers that update
   every few seconds (the built-in `edge-simulator` publishes synthetic telemetry continuously
   regardless of this gate — starting/stopping controls the decision cycle and dashboard display,
   not the underlying telemetry stream), and the sidebar's 14 workspaces come alive — Decision
   Centre is a good second stop; it fills in with a new entry roughly every 2 minutes as the
   optimizer's decision cycle runs. **Stop Optimizer** on Portfolio Operations returns to idle at
   any time.

#### Configuration Studio

A dedicated workspace for the production-readiness knobs that are runtime-configurable rather than
env-var-only (`manage:settings`/`manage:platform_config`, so `tenant.admin`/`platform.admin`):

- **Live weather feed** — enable it and set a site latitude/longitude to replace the synthetic
  solar/wind forecast curves with real data from Open-Meteo (free, no API key). Takes effect on the
  next decision cycle.
- **Model gateway circuit breaker** — call timeout, failure threshold and cooldown for the per-tenant
  breaker around every LLM call (`guardrails/circuit_breaker.py`).
- **SSO** — toggles whether this tenant's users may log in via the identity provider below, in
  addition to email/password.

#### Logging in via SSO (real Keycloak IdP)

`docker compose up` also brings up a **Keycloak** container — a real, spec-compliant OIDC identity
provider, not a mock — pre-loaded with a "reo" realm, a "reo-platform" client, and one demo user
(`sso.demo` / `Password123!`) from `infrastructure/keycloak-init/realm-export.json`, and its own
login page reskinned (`infrastructure/keycloak-theme/reo`) to match the dashboard's own login
screen's full two-column layout — the same branded left panel (logo, description, checklist) and
right-hand form card, not just matching colors — so it doesn't feel like a jump to an unrelated
product mid-flow. To try it:

1. In Configuration Studio, enable **SSO** for the `demo-utility` tenant (any user with
   `manage:settings` can do this — a first-time login enables it via the API too:
   `curl -X PUT http://localhost:8000/configuration/settings -H "Authorization: Bearer $TOKEN" -d
   '{"sso_enabled": true}'`).
2. On the login screen, enter the tenant slug and click **Log in with SSO** — you're redirected to
   Keycloak's own real login page (`http://localhost:8081/realms/reo/...`), styled to match.
3. Sign in as `sso.demo` / `Password123!`. Keycloak redirects back to `/auth/sso/callback`, which
   exchanges the code for tokens, verifies the `id_token`'s signature against Keycloak's own
   published JWKS, and issues this platform's own JWT — landing you back on Portfolio Operations,
   authenticated. First login auto-provisions a local account (linked by email if one already
   exists) with the `VIEWER` role.

Keycloak's admin console is at `http://localhost:8081` (`admin`/`admin`) if you want to inspect or
extend the realm — e.g. add a user whose email matches a seeded platform account (like
`tenant.admin@demo-utility.test`) to test SSO login *linking into* an existing, more privileged
account rather than provisioning a new viewer.

**The platform is up.** For everything past this point — connecting a real backend database,
weather feed, market-data site, IoT source, or SCADA system, creating additional users/tenants, and
configuring the LLM provider — see **`docs/USAGE_GUIDE.md`**, including its dashboard-only walkthrough
(no curl needed) of everything in it.

#### Demo accounts (one per role)

All 9 seeded accounts share the same tenant slug and password — these are local/demo-only
credentials from `database/seed.py`, never used outside seed data. Pick whichever role you want to
test; the dashboard's RBAC gates what each one can see and do (e.g. only Operator/Senior Operator
can decide items in Approval Inbox — everyone else sees it read-only).

**Tenant slug:** `demo-utility` · **Password (all accounts):** `Password123!`

| Role | Email | Can do |
|---|---|---|
| Viewer | `viewer@demo-utility.test` | Read-only dashboard/decisions/audit |
| Operator | `operator@demo-utility.test` | + Approve assigned items, acknowledge signals, bounded override |
| Senior Operator | `senior.operator@demo-utility.test` | + Four-eyes approval, pause ops, e-stop |
| Portfolio Manager | `portfolio.manager@demo-utility.test` | Objective policy, scenarios, constraints, file ingestion, economics |
| OT Admin | `ot.admin@demo-utility.test` | Adapters, command envelopes, control readiness |
| Model Admin | `model.admin@demo-utility.test` | Model registry, eval runs, model deploys |
| Tenant Admin | `tenant.admin@demo-utility.test` | Users, settings, connectors, policies, file ingestion |
| Auditor / DPO | `auditor@demo-utility.test` | Evidence export, privacy, DSR |
| Platform Admin | `platform.admin@demo-utility.test` | **Superuser — every permission that exists, not just the roles above combined** (`packages/reo_common/reo_common/security.py`'s `AuthContext.permissions` special-cases this role by design, not by accumulating individual grants) |

Other useful local URLs:
- API interactive docs: http://localhost:8000/docs
- OT gateway simulator health: http://localhost:8010/health
- SeaweedFS file browser (object storage): http://localhost:9001 (a plain file-tree view, not a
  bucket-oriented console — see A5's "Object storage" note for why this isn't MinIO)

### A8. Run the test suite and the live demo script

```bash
cd ..   # back to platform/
python3 -m venv .venv && source .venv/bin/activate
pip install -e packages/reo_common
pip install -r backend/requirements.txt -r policy/requirements.txt -r agent/requirements.txt
pip install pytest

# Use a throwaway database, not the one the platform runs on: several tests commit, and a committed
# test connector would be picked up by the running api's poller. (`docker compose down -v` deletes
# this database along with everything else — if the suite suddenly errors on connect, recreate it.)
docker compose exec -T postgres psql -U reo -d postgres -c "CREATE DATABASE reo_test"
(cd database && DATABASE_URL=postgresql+psycopg2://reo:reo@127.0.0.1:5433/reo_test alembic upgrade head)

DATABASE_URL=postgresql+psycopg2://reo:reo@127.0.0.1:5433/reo_test \
REDIS_URL=redis://127.0.0.1:6380/0 \
pytest tests -v
```

Then, with the stack still running, drive the live 10-step demo script (doc 08 §4) end-to-end:

```bash
python3 tests/demo_runner.py --base-url http://localhost:8000
```

### A9. (optional) Ingest the reference dataset

If you have the reference dataset (`Renewable_Energy_Orchestrator_Dataset`, ~100MB of CSVs) in
`../data/` — see `docs/DATA_INGESTION.md` for exactly what it contains — load it:

```bash
docker compose exec api python3 -m app.ingestion.hackathon_dataset
```

This does two things: loads the four portfolio-level files as real telemetry (solar/wind output,
grid frequency, market price, weather — a few seconds), and ingests the 100 retail/SME/industrial
customer accounts (~10-15s, since it aggregates 863,600 15-minute readings down to 9,000 daily
rows on the way in). The customer data then shows up in the dashboard's **Customers** workspace
(Customer Insights tab), filterable by type/region/customer ID.

That's the one-shot manual script. To exercise the same mapping through the dashboard's own
Connector Studio instead — e.g. to demo or test the two ways of connecting a data source — see A9a
below; both routes are equivalent (same `hackathon_dataset.py` mapping underneath) and safe to run
alongside or instead of the script above (everything's idempotent).

### A9a. (optional) Test Connector Studio's two ingestion paths against the same dataset

`infrastructure/docker-compose.yml` also brings up **`source-db`**, a plain Postgres container
pre-loaded on first boot with the reference dataset's 8 CSVs as real SQL tables (see
`infrastructure/source-db-init/`) — standing in for "a client's own database" so both of Connector
Studio's real ingestion paths have something to point at. Since `../data/` is gitignored (a
~100MB, user-provided dataset, never committed), `source-db` gracefully creates these 8 tables
*empty* if that folder is missing or empty when it first boots (a fresh clone, or CI) — get the
reference dataset into `platform/../data/` first, then recreate just this service's volume and
reload it:

```bash
docker compose stop source-db && docker compose rm -f source-db
docker volume rm reo_reo-source-db-data
docker compose up -d source-db
```

1. **File or folder path** — Connector Studio → *+ New connector* → kind **Data table (path/link)** →
   for "Data path / link" enter either a bare filename, e.g. `03_renewable_generation.csv` (any file
   from the list in A9's table), or **`.`** to ingest *every* supported file in the data folder in one
   connector (it is then re-checked every minute, and only new or changed files are ingested). Don't
   enter your machine's own path to a *file* — that host path means nothing inside the containers (the
   one exception: a path ending in `/data` is understood as "the data folder"). Test it, activate it
   as a *different* user (maker-checker), then **Ingest now**. Loading all eight reference files this
   way takes about 90 seconds and reports each file's outcome (`05_battery.csv` and
   `08_scenario_actions.csv` come back `not_mapped`, by design).
2. **Database connection** — kind **Database** → connection string
   `postgresql://reo_source:reo-source-secret@source-db:5432/client_export` → table name e.g.
   `renewable_generation`, `grid`, `market`, `external_weather`, `customer_demographics`, or
   `customer_energy_consumption_tariff`. Same test/activate/**Ingest now** flow.

Either path recognizes these specific file/table names and routes them through the exact same
canonical mapping A9's script uses (real Asset telemetry for the four portfolio-level series, real
Customer/CustomerReading rows for the two retail-customer tables) — `battery`/`scenario_actions`
are recognized but report `not_mapped` rather than silently ingesting nothing, matching A9's
documented scope. Anything else (a file/table name Connector Studio doesn't recognize) falls back
to the generic `asset_id`/`metric`/`event_time`/`value`/`unit` shape a file upload expects.
`source-db` is only reachable by its docker-network name — a `database` connector pointed anywhere
else is rejected by the same SSRF-style egress check an HTTP connector goes through (see
`docs/SIMPLIFICATIONS.md`).

### A10. Stopping / cleaning up

```bash
cd infrastructure
docker compose down          # stop everything, keep the database volume
docker compose down -v       # stop everything AND delete all data — database, object store, source-db and Redis volumes (fresh slate next time)
```

`down -v` removes the Postgres, object-store and source-db volumes, so the next `docker compose up -d`
starts with a completely **empty** database — no tenant and no users, which means nobody can log in
yet. Re-run the seed (A6) once the API is healthy to get back to the reference state:

```bash
docker compose up -d
docker compose run --rm api python /app/platform/database/seed.py
```

### Port conflicts

The stack publishes these host ports: `5173` (dashboard), `8000` (API), `8081` (Keycloak), `5433`
(Postgres), `5434` (source-db), `6380` (Redis), `9000`/`9001` (object store), `8010` (OT gateway sim).
If another project already uses one, compose fails with `Bind for 127.0.0.1:<port> failed` /
`address already in use`. Find the owner with `lsof -nP -iTCP:<port> -sTCP:LISTEN`, and rather than
killing it, remap the platform's side with an override file outside the repo (`!override` replaces
the base `ports:` list instead of appending to it):

```yaml
# /tmp/reo-ports.yml  — example: Postgres on 5436, dashboard on 5174
services:
  postgres:
    ports: !override
      - "127.0.0.1:5436:5432"
  web:
    ports: !override
      - "127.0.0.1:5174:5173"
  api:
    environment:
      FRONTEND_BASE_URL: http://localhost:5174   # SSO bounces back through the API to this URL
```

```bash
docker compose -p reo -f docker-compose.yml -f /tmp/reo-ports.yml up -d
```

Pick a port that is genuinely free (`5434` is already used by `source-db`). Only the *host* side
changes: containers keep talking to each other as `postgres:5432` etc., and the API's CORS policy is
open for local dev, so a different dashboard port needs no other change. Use the same `-f` pair for
later `down`/`up`/`run` calls so compose doesn't try to recreate the container on the old port.

### Troubleshooting (local)

| Symptom | Fix |
|---|---|
| `docker compose up` fails with a port-already-in-use error on 5432/6379 | You likely have a native Postgres/Redis running. This platform already maps around that (host ports `5433`/`6380`) — check nothing *else* is also on those two, or remap with an override file (see *Port conflicts* above). Same fix for `5173` (dashboard) clashing with another dev server. |
| `api` container keeps restarting | `docker compose logs api --tail 50` — almost always either the `migrate` service hasn't finished (check `docker compose logs migrate`) or `infrastructure/.env` has a typo. |
| Dashboard loads but shows no data | Two possible causes: (1) Did you run step A6 (seed)? `docker compose run --rm api python /app/platform/database/seed.py` is safe to re-run — it no-ops if the tenant already exists. (2) Portfolio Operations shows an **idle** empty state by design until you connect a data source and click Start Optimizer (see A7 step 3) — this isn't a bug. |
| I changed my data file/table but no new decision appeared | Automatic re-ingestion runs every `CONNECTOR_POLL_SECONDS` (default 60) and only for **active** connectors; check Connector Studio's *Auto-ingest* column (`unchanged` = the content really is identical; `error` = hover for the reason). A decision is only requested while Portfolio Operations is **running**. `docker compose logs api --tail 50 \| grep connector` shows each poll. |
| `migrate` exits with `Can't locate revision '00NN'` after pulling new code | The `migrate` service builds its own image, so a pull that adds a migration needs it rebuilt: `docker compose build migrate` (or just `docker compose up -d --build`). |
| `migrate` / `seaweedfs-init` log `not ready yet — retrying` on the first start | Normal: both one-shot steps now wait (up to ~2 minutes / ~90 seconds) for Postgres and the object store's S3 gateway to accept connections — a fresh Postgres restarts once while initialising, and SeaweedFS reports healthy slightly before its gateway does. They exit 0 once the dependency is up; no second `docker compose up` is needed. |
| Every sign-in returns `429 too many failed sign-in attempts` | The login throttle: 5 failures per account / 30 per IP per 15 minutes. Wait for `Retry-After`, or clear it: `docker compose exec redis redis-cli --scan --pattern 'reo:login:fail:*' \| xargs -r docker compose exec -T redis redis-cli del`. |
| The api container exits immediately with `refusing to start with insecure configuration` | `ENVIRONMENT` is not `local` and a development secret / wildcard CORS is still set. The message lists which; see the *Production hardening checklist*. For local use keep `ENVIRONMENT=local`. |
| A user says they were signed out / get 401 after an admin changed their account | Expected: deactivating a user or removing their role applies on their next request. Reactivate them under Tenant Administration. |
| `edge-simulator` / `ot-gateway-sim` exit with `refuses to run with ENVIRONMENT=...` | They fabricate data, so they only run locally unless `SIMULATORS_ENABLED=true`. |
| Policy Studio's Forecast criteria show `insufficient data` for an asset | A forecast model needs at least `min_training_hours` (default 168 = one week) of ingested history for that asset. Connect a data source and let it accumulate, or ingest a historical file (e.g. `03_renewable_generation.csv`), then **Retrain now**. Until an operator accepts or sets criteria the physics baseline is used regardless. |
| Agents seem to give generic/templated answers | You're on the mock gateway — check `MODEL_PROVIDER=openrouter` and a real `OPENROUTER_API_KEY` are set in `infrastructure/.env`, then `docker compose up -d --build api agent-worker` to pick up the change. |
| `pip install` fails on `psycopg2-binary` (Apple Silicon) | Install PostgreSQL client libs first: `brew install postgresql`, then retry. |
| `docker compose up` fails to pull `minio/minio:latest` ("repository does not exist") | Your checkout predates the SeaweedFS switch (see A5) — `git pull` to get the current `infrastructure/docker-compose.yml`, which no longer references any MinIO image. |
| Just did a full database wipe (`TRUNCATE ... CASCADE`, or `docker compose down -v`) and want a genuinely clean state | Reseed (`database/seed.py`) — that's it. `edge-simulator` re-checks the current tenant every ~10s tick and reloads its portfolio automatically when it changes (a fresh `Tenant` row means a new id); `api`/`optimizer-worker`/`agent-worker` already re-resolve the current tenant on every request/cycle, so nothing needs a manual restart. |

---

## Part B — Deploy to AWS

### B0. What this creates, and what it costs

`infrastructure/terraform/` provisions, in one AWS account/region (default `eu-west-1`):

- A VPC across 3 Availability Zones with public / private-app / private-data / isolated-OT-DMZ
  subnet tiers, 3 NAT gateways
- ECS Fargate running all 6 backend services (`api`, `optimizer-worker`, `agent-worker`,
  `ot-gateway-sim`, `edge-simulator`, `export-worker`), each in its own ECR repository
- RDS PostgreSQL (Multi-AZ) and ElastiCache Redis (2 nodes, automatic failover)
- An Application Load Balancer in front of the API
- An S3 bucket + CloudFront distribution serving the built React dashboard
- KMS-encrypted Secrets Manager entries for every credential (DB URL, Redis URL, JWT secret,
  OpenRouter/Anthropic API keys)

**This is real infrastructure with a real ongoing bill.** At the Terraform's documented defaults
(`db.r6g.large`, `cache.r6g.large`, Multi-AZ RDS, 3 NAT gateways) this is roughly
**$450–650/month** — appropriate for a genuine staging/production environment, not for "let me
just look at it in AWS." For a cheap evaluation deployment, override the instance sizes at apply
time (shown in B6) to bring it down to roughly **$120–180/month**; the dominant remaining costs at
that size are the 3 NAT gateways (~$32/month each) and Multi-AZ RDS. **Always run
`terraform destroy` (step B15) when you're done evaluating** — nothing here has a free tier.

### B1. Open the AWS console and create an account (skip if you already have one)

1. Go to https://aws.amazon.com/ and click **Create an AWS Account** (top right).
2. Follow the signup flow: email, password, AWS account name, contact information, and a payment
   card (AWS requires one even if you stay within any free tier — this deployment will exceed free
   tier limits, per B0 above).
3. Choose the **Basic support plan** (free) unless you specifically want paid support.
4. Once signed up, you land on the **AWS Management Console** at https://console.aws.amazon.com/.
   Note the account ID shown under your account name (top right) — you'll need it later.

### B2. Create an IAM user for Terraform (don't use your root account)

Using the AWS account's root login for day-to-day work (including running Terraform) is against
AWS's own guidance. Create a dedicated user:

1. In the console's top search bar, type **IAM** and click the **IAM** service.
2. In the left sidebar, click **Users**, then click **Create user** (top right).
3. User name: `terraform-deploy`. Do **not** check "Provide user access to the AWS Management
   Console" (this user only needs API access). Click **Next**.
4. On the permissions step, choose **Attach policies directly**. For a first deployment, search
   for and check **AdministratorAccess** (this Terraform creates VPCs, IAM roles, RDS, ECS, KMS,
   CloudFront and more — scoping a minimal policy down is a good follow-up once you've deployed
   successfully once, not a first-run task). Click **Next**, then **Create user**.
5. Click into the new `terraform-deploy` user, go to the **Security credentials** tab, scroll to
   **Access keys**, and click **Create access key**.
6. Choose **Command Line Interface (CLI)**, acknowledge the recommendation, click **Next**, then
   **Create access key**.
7. Copy the **Access key ID** and **Secret access key** shown (or click **Download .csv file**) —
   the secret is shown only once.

### B3. Install and configure the AWS CLI and Terraform locally

1. Install the AWS CLI: https://docs.aws.amazon.com/cli/latest/userguide/getting-started-install.html
   (macOS: `brew install awscli`).
2. Install Terraform (>= 1.7): https://developer.hashicorp.com/terraform/install
   (macOS: `brew install terraform`).
3. Configure your credentials from step B2:

   ```bash
   aws configure
   # AWS Access Key ID: <paste from B2>
   # AWS Secret Access Key: <paste from B2>
   # Default region name: eu-west-1
   # Default output format: json
   ```
4. Verify:

   ```bash
   aws sts get-caller-identity
   ```

   should print your new user's account ID and ARN.

### B4. Set up remote Terraform state (recommended)

By default this Terraform stores state as a local file, which is fine solo but risky the moment
more than one person (or CI) touches it. To use the S3 backend already stubbed in
`infrastructure/terraform/providers.tf`:

1. In the console, go to **S3** → **Create bucket**. Name it something globally unique like
   `reo-terraform-state-<your-account-id>` (use the account ID from B1). Region: `eu-west-1`.
   Leave "Block all public access" checked. Enable **Bucket Versioning** under the bucket's
   **Properties** tab after creation. Click **Create bucket**.
2. Go to **DynamoDB** → **Create table**. Table name: `reo-terraform-locks`. Partition key:
   `LockID` (type String). Leave everything else default. Click **Create table**.
3. Open `infrastructure/terraform/providers.tf`, uncomment the `backend "s3" { ... }` block, and
   fill in the bucket name from step 1.
4. You'll run `terraform init` in B6 below, which picks this up.

(Skip this section and stay on local state if you're just doing a one-off evaluation deploy — B6's
`terraform init` works either way.)

### B5. Get an OpenRouter API key

Same as step A3 above if you haven't already: https://openrouter.ai/settings/keys.

### B6. Initialize and apply the Terraform

Every command from here through B10 assumes your terminal is at the **repository root** — the
folder containing `platform/` (if you're continuing on from Part A, that's `cd ../..` from
`platform/infrastructure`, or just open a fresh terminal and `cd` to wherever you cloned it in A2).

```bash
cd platform/infrastructure/terraform
terraform init
```

Review the plan before applying anything — **always read what Terraform intends to create**:

```bash
terraform plan \
  -var="openrouter_api_key=sk-or-v1-..." \
  -out=tfplan
```

For a cheaper evaluation deployment, also override the instance sizes (see B0's cost note):

```bash
terraform plan \
  -var="openrouter_api_key=sk-or-v1-..." \
  -var="db_instance_class=db.t4g.medium" \
  -var="redis_node_type=cache.t4g.small" \
  -out=tfplan
```

Read through the plan output — it should list ~60–70 resources to add, 0 to change, 0 to destroy.
Then apply:

```bash
terraform apply tfplan
```

This takes **15–25 minutes** (RDS and the NAT gateways are the slow parts). When it finishes,
capture the outputs:

```bash
terraform output
terraform output -raw api_base_url          # the ALB URL the frontend and you will use
terraform output -raw ecs_cluster_name
terraform output ecr_repository_urls
```

### B7. Build and push the container images

Each of the 6 backend services needs its image built and pushed to the ECR repository Terraform
just created for it. From `platform/`:

```bash
cd ../..   # back to platform/
AWS_ACCOUNT_ID=$(aws sts get-caller-identity --query Account --output text)
AWS_REGION=eu-west-1
REGISTRY="$AWS_ACCOUNT_ID.dkr.ecr.$AWS_REGION.amazonaws.com"

aws ecr get-login-password --region $AWS_REGION \
  | docker login --username AWS --password-stdin $REGISTRY
```

Then build and push each of the 6 (this is deliberately six separate copy-pasteable commands per
service, not a loop over an associative array — those need bash 4+, and macOS ships bash 3.2 by
default):

```bash
docker build --platform linux/amd64 -f backend/Dockerfile -t "$REGISTRY/reo-api:latest" .. && docker push "$REGISTRY/reo-api:latest"
docker build --platform linux/amd64 -f policy/Dockerfile -t "$REGISTRY/reo-optimizer-worker:latest" .. && docker push "$REGISTRY/reo-optimizer-worker:latest"
docker build --platform linux/amd64 -f agent/Dockerfile -t "$REGISTRY/reo-agent-worker:latest" .. && docker push "$REGISTRY/reo-agent-worker:latest"
docker build --platform linux/amd64 -f guardrails/ot-gateway-sim/Dockerfile -t "$REGISTRY/reo-ot-gateway-sim:latest" .. && docker push "$REGISTRY/reo-ot-gateway-sim:latest"
docker build --platform linux/amd64 -f infrastructure/edge-simulator/Dockerfile -t "$REGISTRY/reo-edge-simulator:latest" .. && docker push "$REGISTRY/reo-edge-simulator:latest"
docker build --platform linux/amd64 -f output/export-worker/Dockerfile -t "$REGISTRY/reo-export-worker:latest" .. && docker push "$REGISTRY/reo-export-worker:latest"
```

(`--platform linux/amd64`: Fargate runs x86_64 by default; include this even if you're building on
an Apple Silicon Mac, or add `runtime_platform` to the task definitions for `ARM64` instead.)

### B8. Redeploy the ECS services to pick up the images

The ECS services were created in B6 pointing at the `:latest` tag, but they started before any
image existed at that tag. Force a new deployment now that images are pushed:

```bash
CLUSTER=$(terraform -chdir=infrastructure/terraform output -raw ecs_cluster_name)
for name in api optimizer-worker agent-worker ot-gateway-sim edge-simulator export-worker; do
  aws ecs update-service --cluster "$CLUSTER" --service "reo-$name" --force-new-deployment --region eu-west-1
done
```

Watch a service come up (repeat for others, or check the console: **ECS** → your cluster →
**Services**):

```bash
aws ecs describe-services --cluster "$CLUSTER" --services reo-api --region eu-west-1 \
  --query 'services[0].deployments'
```

### B9. Run database migrations

There's no standing "migrate" service on AWS (it's a one-off, unlike the always-on services) — run
it as a one-off ECS task using the `api` task definition with its command overridden:

1. Get the network config the other tasks use (console: **ECS** → cluster → **Configuration** →
   note the private subnet IDs and the app security group; or):

   ```bash
   SUBNETS=$(aws ec2 describe-subnets --filters "Name=tag:Tier,Values=private-app" \
     --query 'Subnets[].SubnetId' --output text --region eu-west-1 | tr '\t' ',')
   SG=$(aws ec2 describe-security-groups --filters "Name=group-name,Values=reo-app-*" \
     --query 'SecurityGroups[0].GroupId' --output text --region eu-west-1)
   ```

2. Run the migration task:

   ```bash
   aws ecs run-task \
     --cluster "$CLUSTER" \
     --task-definition reo-api \
     --launch-type FARGATE \
     --network-configuration "awsvpcConfiguration={subnets=[$SUBNETS],securityGroups=[$SG],assignPublicIp=DISABLED}" \
     --overrides '{"containerOverrides":[{"name":"api","command":["sh","-c","cd /app/platform/database && alembic upgrade head"]}]}' \
     --region eu-west-1
   ```

   (`ecs run-task --overrides` has no `workingDirectory` field, unlike `docker-compose.yml`'s
   `working_dir:` — the `cd &&` does the same job so `alembic` finds `alembic.ini` and resolves its
   relative `script_location` correctly, exactly as the local `migrate` service does.)

3. Check it succeeded (console: **ECS** → cluster → **Tasks** → find the task → **Logs** tab; or
   `aws logs tail /ecs/reo-api --since 5m --region eu-west-1`) — look for
   `Running upgrade ... -> 0008`, the final migration.

### B10. Create your tenant and administrator (not the demo seed), as a one-off task

The deployed `ENVIRONMENT` is `prod`, and `database/seed.py` **refuses to run** there: it creates nine
accounts sharing a published password. Create your real tenant and first administrator instead:

```bash
aws ecs run-task \
  --cluster "$CLUSTER" \
  --task-definition reo-api \
  --launch-type FARGATE \
  --network-configuration "awsvpcConfiguration={subnets=[$SUBNETS],securityGroups=[$SG],assignPublicIp=DISABLED}" \
  --overrides '{"containerOverrides":[{"name":"api","command":["python","/app/platform/database/bootstrap.py","--tenant-slug","acme","--tenant-name","Acme Energy","--admin-email","you@acme.example"],"environment":[{"name":"BOOTSTRAP_ADMIN_PASSWORD","value":"<a strong password, 12+ characters>"}]}]}' \
  --region eu-west-1
```

(For anything beyond a one-off, put the password in a Secrets Manager secret and reference it with
`secrets` instead of an inline `environment` value, then change it at first login.) Then sign in,
and register your sites and assets under **Tenant Administration → Portfolio registry**. If you
only want to look around an evaluation deployment with the demo portfolio, set `ALLOW_DEMO_SEED=true`
on the task and run `seed.py` — never do that where real people or real data are involved.

### B11. Build and deploy the frontend

The dashboard is a static build (Vite bakes the API URL into the JS at build time), so it's built
locally/in CI and synced to the S3 bucket Terraform created, served through CloudFront:

```bash
API_URL=$(terraform -chdir=infrastructure/terraform output -raw api_base_url)
BUCKET=$(terraform -chdir=infrastructure/terraform output -raw frontend_bucket_name)

cd frontend
npm ci
VITE_API_BASE_URL="$API_URL" npm run build

aws s3 sync dist/ "s3://$BUCKET/" --delete --region eu-west-1

# CloudFront caches aggressively — invalidate so the new build is served immediately
DIST_ID=$(aws cloudfront list-distributions --region eu-west-1 \
  --query "DistributionList.Items[?Origins.Items[0].DomainName=='$BUCKET.s3.eu-west-1.amazonaws.com'].Id" --output text)
aws cloudfront create-invalidation --distribution-id "$DIST_ID" --paths "/*" --region eu-west-1
cd ..
```

### B12. Open the deployed platform

```bash
terraform -chdir=infrastructure/terraform output -raw frontend_url
```

1. Open that URL (`https://<something>.cloudfront.net`) in your browser.
2. Log in exactly as in A7 (`demo-utility` / any seeded email / `Password123!`) — **change this
   password or reconfigure auth before giving anyone else access; it's a local/demo default, not
   meant to survive contact with the public internet.**
3. The API itself is reachable directly at `terraform output -raw api_base_url` (interactive docs
   at `<that-url>/docs`) if you want to check it independently of the dashboard.

Sanity-check the whole thing end to end the same way you would locally (still from `platform/` —
see B6's note):

```bash
python3 tests/demo_runner.py --base-url "$(terraform -chdir=infrastructure/terraform output -raw api_base_url)"
```

### B13. (optional) Put a real domain in front of it

By default the ALB serves plain HTTP on its AWS-generated DNS name (`B0`'s `certificate_arn`
variable is empty) and CloudFront serves on its default `*.cloudfront.net` domain. For a real
production domain:

1. **Route53** (console) → **Hosted zones** → **Create hosted zone** for your domain (or use one
   you already manage elsewhere — you'll just need to add records there instead).
2. **Certificate Manager (ACM)** (console, same region as the ALB, e.g. `eu-west-1`) → **Request a
   certificate** → **Request a public certificate** → enter your API subdomain (e.g.
   `api.yourcompany.com`) → **DNS validation** → **Request**. Click into the new certificate and
   **Create records in Route 53** to validate it (a few minutes to propagate).
3. Re-apply Terraform with the cert ARN (from `platform/`, per B6's note — or add `-chdir=infrastructure/terraform`):

   ```bash
   terraform -chdir=infrastructure/terraform apply \
     -var="openrouter_api_key=sk-or-v1-..." \
     -var="certificate_arn=arn:aws:acm:eu-west-1:...:certificate/..."
   ```

   This switches the ALB to HTTPS-only with an HTTP→HTTPS redirect (see `ecs.tf`'s listener
   resources).
4. In Route53, add an **A record (Alias)** for `api.yourcompany.com` pointing at the ALB.
5. For the dashboard on a custom domain too: request a *second* ACM certificate **in `us-east-1`**
   (CloudFront requires this specific region regardless of where everything else lives), add it and
   an alias to `frontend.tf`'s `aws_cloudfront_distribution` (`aliases` + `viewer_certificate`), and
   add a Route53 **A record (Alias)** for your chosen dashboard hostname pointing at the CloudFront
   distribution. Rebuild the frontend (B11) with the new `VITE_API_BASE_URL` if the API hostname
   changed too.

### B14. Monitoring and logs

Every service logs to CloudWatch Logs (console: **CloudWatch** → **Log groups** →
`/ecs/reo-<service>`), or from the CLI:

```bash
aws logs tail /ecs/reo-api --follow --region eu-west-1
```

**ECS** → your cluster → **Services** shows running/desired task counts and recent deployment
events; **ECS** → cluster → **Tasks** → a task → **Health and metrics** shows CPU/memory.

### B15. Tearing it down

**Do this when you're done evaluating — this deployment costs real money every hour it's up (see
B0).** From the repository root (see B6's note — this is often a fresh terminal session, so `cd`
there explicitly rather than assuming where you left off):

```bash
cd platform/infrastructure/terraform
terraform destroy -var="openrouter_api_key=sk-or-v1-..."
```

Review what it plans to delete, confirm with `yes`. RDS has `deletion_protection = true` by
default — if `destroy` stops on that, disable it first (`terraform apply
-var="deletion_protection=false"` isn't wired as a variable today; simplest is to remove
`deletion_protection = true` from `data.tf`'s `aws_db_instance.postgres` block, `terraform apply`
that one change, then `destroy`). This also deletes the RDS *final snapshot* target only if you
set `skip_final_snapshot = true` first — otherwise AWS keeps one snapshot around (small ongoing
storage cost) as a safety net; delete it manually from the **RDS** → **Snapshots** console page
once you're sure you don't need it.

If you set up the S3/DynamoDB Terraform state backend in B4 and are fully done with this project,
those two resources aren't managed by this Terraform (deliberately, so state doesn't destroy
itself) — delete them manually from the console afterward if wanted.

---

## Production hardening checklist

What the platform enforces by itself, and what is yours to do. Everything marked **enforced** is
covered by tests; the rest is operational.

### Enforced by the platform

| Control | Behaviour |
|---|---|
| **No development secrets outside local** | With `ENVIRONMENT` anything other than `local`/`development`/`dev`/`test`, the api **refuses to start** if `JWT_SECRET` is the development default (or under 32 characters), if `VAULT_MASTER_KEY` is the development default (when `SECRETS_PROVIDER=local`), or if `CORS_ALLOWED_ORIGINS` is `*`/empty. The error names each problem. (`ALLOW_INSECURE_DEFAULTS=true` overrides it with a loud warning — for a throwaway environment only.) Terraform sets all three. |
| **Accounts are checked on every request** | A token is not trusted on its own: each request re-reads the user. Deactivating a user, changing their roles or deleting their tenant takes effect on their *next request*, not when the 8-hour token expires. (`PATCH /admin/users/{id}`, Tenant Administration → Deactivate.) A tenant cannot lose its last administrator, and nobody can deactivate themselves. |
| **Login throttling** | 5 failed sign-ins per account (and 30 per client IP) per 15 minutes, then `429` with `Retry-After`. Every failed attempt is written to the tenant's audit chain (`auth.login_failed`). Settings: `LOGIN_MAX_FAILURES`, `LOGIN_IP_MAX_FAILURES`, `LOGIN_WINDOW_SECONDS`. Set `TRUST_FORWARDED_FOR=true` only behind a load balancer you control (Terraform does). |
| **Password policy** | At least `PASSWORD_MIN_LENGTH` (10) characters for any user created or reset through the API; the bootstrap CLI requires 12. |
| **Hardened responses** | `X-Content-Type-Options`, `X-Frame-Options: DENY`, `Referrer-Policy`, a locked-down `Content-Security-Policy`, `Cache-Control: no-store`, and `Strict-Transport-Security` outside local. Swagger/OpenAPI are off when `ENABLE_API_DOCS=false` (Terraform sets this). |
| **No demo data in production** | `seed.py` refuses outside local (see B10); use `database/bootstrap.py`. |
| **No synthetic telemetry in production** | `edge-simulator` and `ot-gateway-sim` refuse to start outside local unless `SIMULATORS_ENABLED=true` — they fabricate readings and acknowledge commands without controlling anything. Terraform sets it from `var.simulators_enabled` (default `true` for an evaluation deployment). **For a real site set it to `false` and remove both services** — a real OT gateway adapter is outside this repository. |
| **Bounded growth** | Redis streams are length-capped (telemetry 500k entries, others 20k). Timescale retention: telemetry 3 years, forecasts 90 days. Scenario runs and agent call logs are pruned after `OBSERVABILITY_RETENTION_DAYS` (90). The decision ledger and the hash-chained audit log are **never** pruned (their retention is a legal question — `Tenant.retention_years`). |
| **Bounded uploads** | Uploads are read in chunks and cut off at the limit (100 MB data files, 15 MB documents) instead of being buffered whole first. |
| **Readiness and self-healing** | `GET /ready` checks the database and Redis (503 if either is down; `/health` is liveness only). Compose healthchecks restart a hung api or a worker whose loop stopped beating (`reo:heartbeat:*` keys); every service has `restart: unless-stopped`. Redis persists with AOF so an unclean restart doesn't drop unprocessed events. |
| **Least privilege in containers** | All Python service images run as an unprivileged user (uid 10001), not root. |
| **Every tenant is planned for** | The optimizer runs a cycle for **every** tenant whose optimizer is started, not just the first. |

### Yours to do

1. **Secrets** — generate and store: `JWT_SECRET` (`openssl rand -base64 48`), `VAULT_MASTER_KEY` (a
   Fernet key: `python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"`)
   or use `SECRETS_PROVIDER=aws`. Rotating `JWT_SECRET` signs everyone out (fine). Rotating
   `VAULT_MASTER_KEY` makes already-stored connector credentials undecryptable — re-enter them in
   Connector Studio afterwards.
2. **Change the compose defaults** if you run compose anywhere reachable: the Postgres (`reo/reo`),
   source-db, SeaweedFS (`reo-minio`) and Keycloak (`admin/admin`) credentials in
   `infrastructure/docker-compose.yml` are for a laptop. The compose file is a **local/evaluation**
   deployment (the dashboard runs the Vite dev server, Keycloak runs `start-dev`); production is the
   Terraform stack (static frontend on CloudFront, RDS, ElastiCache, Secrets Manager, Keycloak/your IdP).
3. **TLS** — terminate it in front of the api (ALB + ACM certificate: B13). The api sends HSTS but does
   not serve TLS itself.
4. **Backups** — see below. Nothing backs the database up for you.
5. **Monitoring** — alert on `/ready` returning 503, on container restarts, on the CloudWatch log groups
   (B14), and on `reo:heartbeat:*` keys vanishing. There is no built-in metrics endpoint.
6. **Multi-replica api** — SSO's CSRF `state` is held in process memory, so run **one** api replica
   until it is moved to Redis (documented in `SIMPLIFICATIONS.md`); the login throttle and heartbeats
   already use Redis.
7. **IdP / MFA** — local passwords are bcrypt-hashed but there is no MFA. For anything beyond a pilot,
   federate with your IdP (Configuration Studio → Identity Provider) and enforce MFA there.

### Backup and restore

Docker Compose (the stack's data lives in named volumes: `reo-postgres-data`, `reo-objectstore-data`,
`reo-source-db-data`, `reo-redis-data`):

```bash
# backup the platform database (consistent, online)
docker compose exec -T postgres pg_dump -U reo -Fc reo > reo-$(date +%F).dump

# restore into an empty database (stop writers first)
docker compose stop api optimizer-worker agent-worker export-worker edge-simulator ot-gateway-sim
docker compose exec -T postgres dropdb -U reo reo && docker compose exec -T postgres createdb -U reo reo
docker compose exec -T postgres psql -U reo -d reo -c "CREATE EXTENSION IF NOT EXISTS timescaledb"
docker compose exec -T postgres psql -U reo -d reo -c "SELECT timescaledb_pre_restore()"
docker compose exec -T postgres pg_restore -U reo -d reo --no-owner < reo-2026-10-04.dump
docker compose exec -T postgres psql -U reo -d reo -c "SELECT timescaledb_post_restore()"
docker compose up -d
```

Exported evidence packs and uploaded files live in the object store (`reo-objectstore-data`); back the
volume up with your normal volume snapshots. On AWS, RDS automated backups and S3 versioning/object
lock (already in the Terraform) are the equivalent — set the RDS retention period to your RPO and
**test a restore** before relying on it. After any restore, check the audit chain
(`GET /audit/events` → `chain_valid`).

### Upgrading

`git pull`, then `docker compose up -d --build` — the `migrate` service runs first and applies new
migrations before the api starts (it has its own image: always rebuild it with the rest). Roll back by
restoring the pre-upgrade backup; migrations are forward-only in practice.

## Part C — Google Cloud Platform (GCP) Deployment

This deployment runs on **Google Cloud Platform (GCP)** using:
- **Container Service**: **Google Cloud Run** (primary serverless container platform) and accommodates **GKE Autopilot** (managed Kubernetes).
- **Database Service**: **Cloud SQL for PostgreSQL 16** (private IP, automated backups, regional high availability).
- **Event Bus / Cache**: **Google Cloud Memorystore for Redis** (Redis 7).
- **Container Registry**: **Google Cloud Artifact Registry** (`asia-south1-docker.pkg.dev/...`).
- **Secrets Management**: **Google Cloud Secret Manager**.
- **Object Storage**: **Google Cloud Storage (GCS)**.
- **Default Region**: `asia-south1` (Mumbai, India).

Infrastructure as Code is provided in [`infrastructure/terraform_gcp/`](file:///Users/akash/Desktop/Projects/Google_Buildathon/platform/infrastructure/terraform_gcp), and Kubernetes manifests are provided in [`infrastructure/k8s/`](file:///Users/akash/Desktop/Projects/Google_Buildathon/platform/infrastructure/k8s).

---

### C1. Prerequisites

1. Install Google Cloud SDK (`gcloud` CLI) and Terraform (`>= 1.5.0`):
   ```bash
   gcloud components install kubectl
   ```
2. Log in and configure your GCP project:
   ```bash
   gcloud auth login
   gcloud auth application-default login
   export GCP_PROJECT_ID="your-gcp-project-id"
   gcloud config set project "$GCP_PROJECT_ID"
   ```
3. Enable required Google Cloud APIs:
   ```bash
   gcloud services enable \
     compute.googleapis.com \
     servicenetworking.googleapis.com \
     vpcaccess.googleapis.com \
     sqladmin.googleapis.com \
     redis.googleapis.com \
     artifactregistry.googleapis.com \
     secretmanager.googleapis.com \
     run.googleapis.com \
     container.googleapis.com
   ```

---

### C2. Provision Infrastructure with Terraform

The Terraform module in `platform/infrastructure/terraform_gcp/` creates the VPC, Cloud SQL PostgreSQL 16, Memorystore Redis, Serverless VPC Access Connector, Secret Manager secrets, and Cloud Run services.

```bash
cd platform/infrastructure/terraform_gcp
terraform init
terraform plan -var="project_id=$GCP_PROJECT_ID" -var="region=asia-south1"
terraform apply -auto-approve -var="project_id=$GCP_PROJECT_ID" -var="region=asia-south1"
```

Once applied, note the outputs (`api_url`, `web_url`, `cloudsql_connection_name`, `artifact_registry_repository`).

---

### C3. Build, Migrate, and Deploy (Automated Script)

Run the automated deployment script from `platform/infrastructure/`:

```bash
cd platform/infrastructure
export GCP_PROJECT_ID="your-gcp-project-id"
export GCP_REGION="asia-south1"

# Run full deployment (builds images, pushes to Artifact Registry, runs DB migrations, updates Cloud Run)
./deploy_gcp.sh all
```

Or execute individual stages:
- `./deploy_gcp.sh build-push`: Build and push all 7 Docker images to Artifact Registry.
- `./deploy_gcp.sh migrate`: Run database migrations via a one-off Cloud Run job against Cloud SQL.
- `./deploy_gcp.sh deploy-run`: Update Cloud Run services with newly pushed images.

---

### C4. Deploying to GKE Autopilot (Alternative)

If you prefer running on Kubernetes instead of Cloud Run, the Terraform module provisions a GKE Autopilot cluster (`reo-autopilot-cluster`), and manifests are located in `infrastructure/k8s/`:

```bash
cd platform/infrastructure
# Deploy to GKE Autopilot
./deploy_gcp.sh deploy-k8s
```

Or apply manually:
```bash
gcloud container clusters get-credentials reo-autopilot-cluster --region=asia-south1
sed "s/PROJECT_ID/$GCP_PROJECT_ID/g" k8s/namespace.yaml | kubectl apply -f -
sed "s/PROJECT_ID/$GCP_PROJECT_ID/g" k8s/configmap.yaml | kubectl apply -f -
sed "s/PROJECT_ID/$GCP_PROJECT_ID/g" k8s/api.yaml | kubectl apply -f -
sed "s/PROJECT_ID/$GCP_PROJECT_ID/g" k8s/web.yaml | kubectl apply -f -
sed "s/PROJECT_ID/$GCP_PROJECT_ID/g" k8s/ot-gateway-sim.yaml | kubectl apply -f -
sed "s/PROJECT_ID/$GCP_PROJECT_ID/g" k8s/workers.yaml | kubectl apply -f -
```

---

### C5. Database Seeding & Verification

To seed the reference demo portfolio into your Cloud SQL database:

```bash
gcloud run jobs deploy reo-seed \
  --image="${GCP_REGION}-docker.pkg.dev/${GCP_PROJECT_ID}/reo-services/api:latest" \
  --region="${GCP_REGION}" \
  --command="python" \
  --args="/app/platform/database/seed.py" \
  --set-secrets="DATABASE_URL=reo-database-url:latest,ASYNC_DATABASE_URL=reo-async-database-url:latest" \
  --vpc-connector="reo-connector" \
  --service-account="reo-workload-sa@${GCP_PROJECT_ID}.iam.gserviceaccount.com"

gcloud run jobs execute reo-seed --region="${GCP_REGION}" --wait
```

Then visit the `web_url` output from Cloud Run (or the GKE Ingress) in your browser. Demo login:
- **Tenant slug**: `demo-utility`
- **Email**: `tenant.admin@demo-utility.test`
- **Password**: `Password123!`
