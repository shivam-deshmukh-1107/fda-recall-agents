# FDA Drug Recall Analysis (multi-agent)

**Question:** *Why are drugs recalled in the US, which reasons lead to the most serious recalls, and how has that changed over time?*

Five agents (COLLECTOR, CLEANER, CLASSIFIER, ANALYST, REVIEWER) run in a fixed order under a
Google ADK `SequentialAgent`. They hand work to each other **only through PostgreSQL**: each agent
reads its input tables and writes its output tables. Gemini (Vertex AI) labels recall reasons and
audits those labels.

- Results: [REPORT.md](REPORT.md) (generated from the database after each successful run)
- Review UI: `streamlit run review_app.py` (each finding with its verdict, chart, evidence and sources)
- Design, diagram, retry and recovery: [ARCHITECTURE.md](ARCHITECTURE.md)

## Agents

| Agent | Reads | Writes | What it does |
|---|---|---|---|
| collector | openFDA `drug/enforcement.json` | `raw.drug_enforcement` | Pulls every record with `report_date` 2020-2025, one query per year, paged 1,000 at a time, stored as received (JSONB). |
| cleaner | `raw.*` | `clean.recalls`, `clean.rejected_recalls` | Types and normalizes fields, rejects rows that can't answer the question, and records why. Rules and reasons are at the top of `agents/cleaner.py`. |
| classifier | `clean.recalls` | `classified.reason_labels` | Gemini assigns each *distinct* reason text one of 10 root-cause categories (enum-constrained JSON, temperature 0). |
| analyst | `classified.recalls_labelled` | `analysis.findings` | Three findings, each with a number, the exact SQL, the result rows and a plain-English summary. |
| reviewer | `classified.*`, `analysis.*` | `review.label_audits`, `review.finding_reviews` | Blind re-labelling of a sample by a second model; re-runs each finding's SQL; re-checks it by recall event; marks it CONFIRMED / ADJUSTED / REJECTED with a reason. |

Root-cause categories: sterility/microbial, chemical impurity/contamination, potency/dissolution,
other out-of-spec/stability, foreign matter/particulates, CGMP/process & storage, labeling/mix-up,
packaging/container/device, unapproved/undeclared ingredient, other. Definitions are in
`agents/classifier.py`.

## Setup

Needs Docker, Python 3.11+, and a Google Cloud project with Vertex AI enabled.

```powershell
docker compose up -d                       # Postgres 16; loads schema.sql on first boot
copy .env.example .env                     # then set GOOGLE_CLOUD_PROJECT
gcloud auth application-default login      # Vertex AI credentials
pip install -r requirements.txt
```

## Run

```powershell
python orchestrator.py                     # full run; writes REPORT.md on success
python orchestrator.py --resume 3          # continue failed run 3; finished agents are skipped
python report.py                           # re-render REPORT.md for the latest succeeded run
python -m unittest -v                      # unit tests (no DB or LLM needed)
streamlit run review_app.py                # review UI at http://localhost:8501
python export_review.py                    # same review data as JSON files in review_data/
```

The review UI reads Postgres live. For each finding it shows the headline number, the reviewer's
verdict and reason, the event-level recount, label-audit agreement, a chart comparing product and
event counts per root cause, the largest recall events behind it (linked to openFDA), the exact SQL,
and a "This finding is supported by" list: the table, query, review checks, classifier, openFDA
source and documentation it rests on, with links to the code at the commit that produced it.

Logs go to the console and `logs/pipeline.log`. Run status is in the database:

```sql
SELECT * FROM ops.pipeline_runs ORDER BY id DESC;
SELECT agent, attempt, status, rows_written, error FROM ops.agent_runs WHERE pipeline_run_id = 1 ORDER BY id;
```

To re-label everything (for example after changing the categories), clear the labels first:
`TRUNCATE classified.reason_labels CASCADE;`

## Layout

```
orchestrator.py     ADK SequentialAgent + Runner, run status, --resume
agents/base.py      PipelineStep: ADK BaseAgent wrapper (attempts, retries, skip-on-resume)
agents/*.py         one module per agent, each exposing run(pipeline_run_id) -> rows_written
llm.py              Gemini on Vertex AI, structured JSON, retries
db.py, schema.sql   connection + one Postgres schema per stage (raw, clean, classified, analysis, review, ops)
report.py           REPORT.md from the database
review_app.py       Streamlit review UI (findings, evidence, attributions)
export_review.py    review data per run (used by the UI; also exports JSON)
tests/              unit tests for cleaning rules and reviewer verdict logic
```

## Configuration (`.env`)

| Variable | Default | Purpose |
|---|---|---|
| `GOOGLE_CLOUD_PROJECT` | - | GCP project for Vertex AI |
| `GOOGLE_CLOUD_LOCATION` | `global` | Vertex AI location |
| `GEMINI_MODEL` | `gemini-3.5-flash` | Classifier model |
| `REVIEW_MODEL` | `gemini-3.1-pro-preview` | Reviewer's independent audit model |
| `DATABASE_URL` | `postgresql://fda:fda@localhost:5432/fda_recalls` | Postgres |
