# FDA Drug Recall Analysis (multi-agent)

**Question:** *Why are drugs recalled in the US, which reasons lead to the most serious recalls, and how has that changed over time?*

Five agents (COLLECTOR, CLEANER, CLASSIFIER, ANALYST, REVIEWER) run in a fixed order under a Google ADK
`SequentialAgent`. They hand work to each other **only through PostgreSQL**: each agent reads its input
tables and writes its output tables. Gemini on Vertex AI labels recall reasons, and a second Gemini model
audits those labels.

- **Results:** [REPORT.md](REPORT.md), regenerated after every successful run
- **Review UI:** a Streamlit app showing each finding with its evidence and sources
- **Architecture, retries and recovery:** [ARCHITECTURE.md](ARCHITECTURE.md)

---

## 1. Prerequisites

| You need | Why | Check it with |
|---|---|---|
| [Python](https://www.python.org/downloads/) 3.11 or newer (tested on 3.13 and 3.14) | runs the pipeline | `python --version` |
| [Docker Desktop](https://www.docker.com/products/docker-desktop/) (running) | local PostgreSQL | `docker info` |
| [Git](https://git-scm.com/downloads) | to get the code | `git --version` |
| [Google Cloud CLI](https://cloud.google.com/sdk/docs/install) | signs you in to Vertex AI | `gcloud --version` |
| A Google Cloud project with **billing enabled** | Gemini runs on Vertex AI | [console.cloud.google.com](https://console.cloud.google.com/) |

The openFDA API needs no key.

## 2. Get the code

```bash
git clone https://github.com/shivam-deshmukh-1107/fda-recall-agents.git
cd fda-recall-agents
```

## 3. Create a virtual environment and install

**Windows (PowerShell)**

```powershell
python -m venv .venv
.venv\Scripts\Activate.ps1
pip install -r requirements.txt
```

If PowerShell refuses to run the activation script, run
`Set-ExecutionPolicy -Scope CurrentUser RemoteSigned` once, then activate again.

**macOS / Linux**

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

Every command below assumes the virtual environment is active (your prompt starts with `(.venv)`).

## 4. Set up Google Cloud (Vertex AI)

Replace `YOUR_PROJECT_ID` with your project's ID:

```bash
gcloud auth login
gcloud config set project YOUR_PROJECT_ID
gcloud services enable aiplatform.googleapis.com
gcloud auth application-default login
```

The last command opens a browser and saves credentials that the Python code picks up automatically.
No API key goes into the code.

## 5. Configure the project

Copy the template:

```powershell
copy .env.example .env          # Windows
```

```bash
cp .env.example .env            # macOS / Linux
```

Open `.env` and set `GOOGLE_CLOUD_PROJECT` to your project ID. The other values work as they are:

| Variable | Default | Purpose |
|---|---|---|
| `GOOGLE_CLOUD_PROJECT` | *(required)* | your Google Cloud project |
| `GOOGLE_CLOUD_LOCATION` | `global` | Vertex AI location |
| `GEMINI_MODEL` | `gemini-3.5-flash` | classifier model |
| `REVIEW_MODEL` | `gemini-3.1-pro-preview` | reviewer's independent audit model (deliberately a different model) |
| `DATABASE_URL` | `postgresql://fda:fda@localhost:5432/fda_recalls` | PostgreSQL connection |

`.env` is git-ignored, so your settings stay on your machine.

Check that Gemini answers with your settings (it should print a short reply):

```bash
python -c "from core import llm; print(llm.client().models.generate_content(model=llm.MODEL, contents='Say ok').text)"
```

If it prints a `404 NOT_FOUND` error, see [Troubleshooting](#9-troubleshooting).

## 6. Start PostgreSQL

```bash
docker compose up -d
```

This starts PostgreSQL 16 on port 5432 and creates all tables from `schema.sql` on first start.
Check that the six stage schemas exist:

```bash
docker compose exec db psql -U fda -d fda_recalls -c "\dn"
```

You should see `analysis`, `classified`, `clean`, `ops`, `raw` and `review`.

## 7. Run the pipeline

```bash
python orchestrator.py
```

A first run takes about 6-8 minutes:

| Step | Time | What happens |
|---|---|---|
| collector | ~10 s | downloads ~6,000 recall records (2020-2025) from openFDA |
| cleaner | ~1 s | builds clean, typed rows |
| classifier | ~4 min | Gemini labels ~1,400 distinct recall reasons |
| analyst | ~10 s | computes the three findings |
| reviewer | ~1.5 min | audits 180 labels with the second model and reviews each finding |

Progress is printed to the console and saved in `logs/pipeline.log`. When the run finishes,
**`REPORT.md`** holds the answer. Later runs reuse unchanged labels, so they take about 2 minutes.

Gemini usage per first run is roughly 36 classifier calls and 9 audit calls. Vertex AI bills your project.

## 8. Review the results

**Markdown report:** open `REPORT.md`. To rebuild it for the latest run:

```bash
python -m reporting.report
```

**Review UI (Streamlit):**

```bash
streamlit run review_app.py
```

Then open <http://localhost:8501>. Each finding has its own tab, showing:

- the headline number and the reviewer's verdict (CONFIRMED / ADJUSTED / REJECTED) with its reason
- the robustness recount and the label-audit agreement with its 95% interval
- a chart per root cause, counted by recall event (the finding) and by product (context)
- the largest recall events behind the finding, each linked to its records in openFDA
- the exact SQL behind the number
- a **"This finding is supported by"** list: data table, query, review checks, classifier, openFDA source and documentation, with links to the code at the commit that produced it

There are also *Label audit* and *Data & pipeline* tabs. The sidebar switches between runs.

**JSON export** of the same review data, into `review_data/`:

```bash
python -m reporting.review_data
```

## 9. Troubleshooting

| Problem | Fix |
|---|---|
| `404 NOT_FOUND ... Publisher model ... not found` | That model isn't available to your project in that location. Set `GEMINI_MODEL` / `REVIEW_MODEL` in `.env` to models your project can use, or try `GOOGLE_CLOUD_LOCATION=us-central1`. |
| `403 PERMISSION_DENIED` from Vertex AI | Enable the API (`gcloud services enable aiplatform.googleapis.com`), check billing is on, and rerun `gcloud auth application-default login`. |
| `429 RESOURCE_EXHAUSTED` | Quota limit. The code retries with backoff automatically; if the run still fails, resume it (below). |
| `connection refused` on port 5432 | Docker isn't running, or the container isn't up: start Docker Desktop, then `docker compose up -d`. |
| Port 5432 already in use | Another PostgreSQL is running. In `docker-compose.yml` change `"5432:5432"` to `"5433:5432"` and use port `5433` in `DATABASE_URL`. |
| `KeyError: 'DATABASE_URL'` | `.env` is missing or not in the project folder: repeat step 5. |
| Errors about missing tables or columns after pulling new code | The schema has no migrations. Rebuild the database: `docker compose down -v`, then `docker compose up -d`. This deletes all stored runs. |

## 10. When a run fails

Every run and every agent attempt is recorded in the database. Each agent retries once on its own.
If a run still fails, fix the cause and resume it. Agents that already succeeded in that run are skipped:

```bash
python orchestrator.py --resume 3      # 3 = the failed run's id, shown in the console and the log
```

Rerunning is safe. Each agent only writes its own run's rows: the collector skips years it already
fetched, the classifier only labels what is still unlabelled, and the cleaner and analyst replace
their run's output in a single transaction. To see run status:

```bash
docker compose exec db psql -U fda -d fda_recalls -c "SELECT * FROM ops.pipeline_runs ORDER BY id DESC"
docker compose exec db psql -U fda -d fda_recalls -c "SELECT pipeline_run_id, agent, attempt, status, rows_written, error FROM ops.agent_runs ORDER BY id"
```

## 11. Tests

```bash
python -m unittest -v
```

These cover the cleaning rules, the reviewer's verdict logic, the confidence interval and Cohen's kappa.
They need no database or LLM.

---

## How it works

### Agents

| Agent | Reads | Writes | What it does |
|---|---|---|---|
| collector | openFDA `drug/enforcement.json` | `raw.drug_enforcement` | Pulls every record with `report_date` 2020-2025, one query per year, 1,000 per page, stored as received (JSONB). Retries rate-limit and server errors; stays under 240 requests/minute. |
| cleaner | `raw.drug_enforcement` | `clean.recalls`, `clean.rejected_recalls` | Types and normalizes fields; rejects rows that can't answer the question and records why. The rules and reasons are at the top of `agents/cleaner.py`. |
| classifier | `clean.recalls` | `classified.reason_labels` | Gemini assigns each *distinct* reason text one of 10 root-cause categories (enum-constrained JSON, temperature 0). Labels from an earlier run are reused only if the model and `PROMPT_VERSION` match. |
| analyst | `classified.events_labelled` | `analysis.findings` | Three findings counted by **recall event**, each with a number, the exact SQL, the result rows and a plain-English summary. |
| reviewer | `classified.*`, `analysis.findings` | `review.label_audits`, `review.finding_reviews` | Re-labels ~20 texts per category blind with a second model (agreement with 95% intervals, Cohen's kappa); re-runs each finding's SQL; re-counts it a second way; marks it CONFIRMED / ADJUSTED / REJECTED with a reason. |

Root-cause categories: sterility/microbial, chemical impurity/contamination, potency/dissolution,
other out-of-spec/stability, foreign matter/particulates, CGMP/process & storage, labeling/mix-up,
packaging/container/device, unapproved/undeclared ingredient, other. Definitions are in `agents/classifier.py`.

### How each agent knows its input is ready

The orchestrator (an ADK `SequentialAgent`) starts an agent only after the previous one has recorded a
`succeeded` row in `ops.agent_runs` for the same run. A failure stops the sequence. Each agent also checks
that its input rows for the run exist before starting and fails with a clear message if they don't.
The only thing passed through ADK is the run id: all data moves through PostgreSQL.

### Schema

One PostgreSQL schema per stage, so it is always clear which agent owns a row. Every business table is
keyed by `pipeline_run_id`, so each run is a frozen snapshot: rerunning never changes an earlier run's data.

| Schema | Tables / views | Owner |
|---|---|---|
| `raw` | `drug_enforcement` (API record as JSONB) | collector |
| `clean` | `recalls`, `rejected_recalls` | cleaner |
| `classified` | `reason_labels`; views `recalls_labelled` (one row per product), `events_labelled` (one row per recall event) | classifier |
| `analysis` | `findings` (number, SQL, result rows, summary) | analyst |
| `review` | `label_audits`, `finding_reviews` (verdict, reason, checks) | reviewer |
| `ops` | `pipeline_runs`, `agent_runs`, `collector_progress` | orchestrator |

Full definitions with comments: [schema.sql](schema.sql). Diagram: [ARCHITECTURE.md](ARCHITECTURE.md).

### Key design decisions

- **Count recall events, not products.** openFDA has one record per recalled product, and one event
  (one firm, one problem) can cover up to ~200 products. Counted by product, a handful of
  compounding-pharmacy recalls dominate every share: sterility looks like 31% of recalls but is 12% of
  events. Each event takes the category most of its products carry (about 1% of events mix categories)
  and the class of its most serious product. The reviewer re-counts mixed events under every category
  they touch to test that choice, and the product-level number is shown for context only.
- **Per-run snapshots.** All stages write rows keyed by run, so reruns are safe and old results stay
  reproducible. Unchanged texts reuse their earlier labels, so a rerun makes no LLM calls unless the model
  or prompt changed. After changing the categories, bump `PROMPT_VERSION` in `agents/classifier.py` to
  force fresh labels.
- **Label audit sized to be meaningful.** Up to 20 texts per category (about 180), sampled in proportion
  to how many events use each text, judged blind by a different model. A finding is ADJUSTED when the 95%
  interval of its category's agreement reaches below 60%, and REJECTED when agreement itself is below 60%.
- **SQL-first findings.** Every number is the first row of a stored query, so the reviewer can re-run it
  and the report and UI can show it. Summaries are templates filled from the query, not LLM text.
- **Deterministic orchestration.** ADK runs the agents in a fixed order. The LLM labels and audits, and
  never decides control flow or does arithmetic.

### What I decided not to build

- **No schema migrations.** The schema is created idempotently; a schema change means rebuilding the dev
  database. Versioned migrations would be needed before any shared or production use.
- **No significance test on the trend.** Finding 3 compares two-year windows to damp noise, but reports no
  p-value or interval.
- **One label per reason.** Texts naming two defects get the more serious one; a secondary label would
  capture more.
- **No scheduler, container image or authentication** for the pipeline or the review UI: it is a local,
  single-user tool.
- **No integration tests or CI.** The unit tests cover the decision logic. The full pipeline was checked
  by running it end to end, including a second run to confirm per-run isolation and label reuse.

## Project layout

Entry points sit at the top level; everything they use lives in a package.

```
orchestrator.py            entry point: runs the pipeline (ADK SequentialAgent), records run status, --resume
review_app.py              entry point: Streamlit review UI
agents/
  base.py                  PipelineStep: ADK agent wrapper (attempts, retries, skip-on-resume)
  collector.py ... reviewer.py   one module per agent, each exposing run(pipeline_run_id) -> rows_written
core/
  db.py                    PostgreSQL connection, schema setup, latest run
  llm.py                   Gemini on Vertex AI: structured JSON output with retries
reporting/
  report.py                writes REPORT.md for a run           (python -m reporting.report)
  review_data.py           review data for the UI; JSON export  (python -m reporting.review_data)
tests/test_rules.py        unit tests (cleaning rules, verdict logic, statistics)
schema.sql                 every table and view, one PostgreSQL schema per stage
docker-compose.yml         local PostgreSQL 16
pyproject.toml             lint settings (ruff)
```

To check code style: `pip install ruff`, then `ruff check .`
