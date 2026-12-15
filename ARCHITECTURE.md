# Architecture

## Diagram

```mermaid
flowchart TB
    subgraph ADK["Google ADK runtime (orchestrator.py)"]
        direction LR
        RUN["Runner + InMemorySessionService<br/>session state: pipeline_run_id only"]
        SEQ["SequentialAgent 'pipeline'<br/>(deterministic order, stops on failure)"]
        RUN --> SEQ
        SEQ --> C1["PipelineStep<br/>COLLECTOR"] --> C2["PipelineStep<br/>CLEANER"] --> C3["PipelineStep<br/>CLASSIFIER"] --> C4["PipelineStep<br/>ANALYST"] --> C5["PipelineStep<br/>REVIEWER"]
    end

    API[("openFDA<br/>drug/enforcement.json")]
    GEM1["Gemini on Vertex AI<br/>GEMINI_MODEL (classify)"]
    GEM2["Gemini on Vertex AI<br/>REVIEW_MODEL (blind audit)"]

    subgraph PG["PostgreSQL (the only hand-off channel)"]
        direction LR
        RAW[("raw.drug_enforcement<br/>JSONB as received")]
        CLEAN[("clean.recalls<br/>clean.rejected_recalls")]
        CLS[("classified.reason_labels<br/>views: recalls_labelled, events_labelled")]
        AN[("analysis.findings<br/>number + SQL + summary")]
        RV[("review.label_audits<br/>review.finding_reviews")]
        OPS[("ops.pipeline_runs<br/>ops.agent_runs<br/>ops.collector_progress")]
    end

    API -- "HTTP, paged, retried" --> C1
    C1 -- write --> RAW
    RAW -- read --> C2 -- write --> CLEAN
    CLEAN -- read --> C3 -- write --> CLS
    C3 <-- "structured JSON, retried" --> GEM1
    CLS -- read --> C4 -- write --> AN
    AN -- read --> C5
    CLS -- read --> C5
    C5 <-- "structured JSON, retried" --> GEM2
    C5 -- write --> RV
    ADK -. "status of every run / attempt" .-> OPS
    RV --> REP["reporting/report.py -> REPORT.md<br/>review_app.py (Streamlit)"]
    AN --> REP
```

## Components

| Piece | File | Role |
|---|---|---|
| Orchestrator | `orchestrator.py` | Creates or resumes a run in `ops.pipeline_runs`, builds the ADK `SequentialAgent`, runs it with an ADK `Runner`, marks the run succeeded/failed, writes the report. |
| Step wrapper | `agents/base.py` | `PipelineStep(BaseAgent)`: turns each agent's `run(pipeline_run_id)` into an ADK agent; records each attempt in `ops.agent_runs`; retries; skips steps already done on resume. |
| Agents | `agents/*.py` | One module each, one public function `run(pipeline_run_id) -> rows_written`. They import nothing from each other except constants (category list, query catalogue). |
| LLM client | `core/llm.py` | `generate_json(prompt, schema)`: Gemini via Vertex AI, temperature 0, response forced to a pydantic schema, retried with backoff. |
| Database | `core/db.py`, `schema.sql` | Connection helper; one Postgres schema per stage. |
| Report and review UI | `reporting/report.py`, `reporting/review_data.py`, `review_app.py` | Render `REPORT.md` and the Streamlit review UI from one run's rows only. |

## Hand-off contract

Agents never pass data to each other in memory. The only thing that flows through ADK is the
`pipeline_run_id` in session state, which is control metadata. Each agent:

1. opens its own connection,
2. reads its input tables,
3. writes its output tables,
4. returns a row count for the run log.

Data is labelled by stage with Postgres schemas, so it is always clear which agent owns a row:

| Schema | Owner | Contents |
|---|---|---|
| `raw` | COLLECTOR | API records exactly as received (`payload JSONB`) |
| `clean` | CLEANER | Typed, normalized rows; rejected rows with the reason |
| `classified` | CLASSIFIER | One root-cause label per distinct reason text |
| `analysis` | ANALYST | 3 findings: headline number, exact SQL, result rows, summary |
| `review` | REVIEWER | Blind label audit; verdict and reason per finding |
| `ops` | Orchestrator | Run / attempt status, collector checkpoints (no business data) |

Every business table is keyed by `pipeline_run_id`: each run writes its own complete snapshot and never
touches another run's rows, so reruns are safe and any run's findings can be re-checked later.

## Retry, logging and recovery

| Layer | Mechanism |
|---|---|
| HTTP (openFDA) | `tenacity`: up to 6 tries, exponential backoff 2-60 s, only on 429 / 5xx / network errors. Requests throttled to ~200/min (limit is 240). |
| LLM (Vertex AI) | `tenacity`: up to 5 tries, backoff 2-60 s, on any error including unparseable output. |
| Agent step | `PipelineStep` retries the whole agent once more after 10 s; every attempt is a row in `ops.agent_runs` with its error text. |
| Run | A failed run is marked `failed`. `python orchestrator.py --resume <id>` skips agents that already succeeded in that run. |
| Partial work | Collector checkpoints each finished year (`ops.collector_progress`) and upserts by (run, `recall_number`). Cleaner replaces only its run's slice, and analyst writes, in one transaction each, so all or nothing. Classifier commits each batch and only sends unlabelled reasons, so a crash loses at most in-flight batches. Reviewer upserts and skips already-audited labels. |
| Logging | Python `logging` to console and `logs/pipeline.log`: per-page / per-batch progress, retries (with wait), failures with stack traces. |

## Why these choices

- **ADK `SequentialAgent` with custom `BaseAgent` steps** gives deterministic order and stop-on-failure
  without an LLM deciding control flow. The LLM is used only where judgment is needed (labelling,
  auditing), never for routing or arithmetic.
- **Count recall events, not products.** One event can cover ~200 products; counting products let a few
  large recalls dominate. Each event takes the category most of its products carry; the reviewer tests that
  choice by counting mixed events under every category they touch.
- **Classify distinct texts, not recalls.** ~6k recalls share far fewer distinct reasons; identical text
  always gets an identical label, and cost drops.
- **SQL-first findings.** Every number is the first row of a stored query, so the reviewer can re-run
  it and the report can show it.
- **A different model audits the labels**, blind to the original label, so the agreement rate is a real
  second opinion, not self-consistency.
