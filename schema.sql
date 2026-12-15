-- One Postgres schema per pipeline stage, so each agent's output is clearly labelled:
--   raw        COLLECTOR  openFDA records exactly as received
--   clean      CLEANER    typed, normalized, analysis-ready rows (+ rejected rows and why)
--   classified CLASSIFIER LLM root-cause label per distinct reason text
--   analysis   ANALYST    the three findings
--   review     REVIEWER   label audit + verdict per finding
--   ops        ORCHESTRATOR run bookkeeping (not business data)
-- Agents hand work to each other only through these tables. Safe to re-run.

CREATE SCHEMA IF NOT EXISTS raw;
CREATE SCHEMA IF NOT EXISTS clean;
CREATE SCHEMA IF NOT EXISTS classified;
CREATE SCHEMA IF NOT EXISTS analysis;
CREATE SCHEMA IF NOT EXISTS review;
CREATE SCHEMA IF NOT EXISTS ops;

-- ---------------------------------------------------------------- ops
CREATE TABLE IF NOT EXISTS ops.pipeline_runs (
    id          BIGSERIAL PRIMARY KEY,
    status      TEXT NOT NULL DEFAULT 'running' CHECK (status IN ('running', 'succeeded', 'failed')),
    started_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    finished_at TIMESTAMPTZ
);

-- One row per attempt; a resumed run skips agents that already have a 'succeeded' row.
CREATE TABLE IF NOT EXISTS ops.agent_runs (
    id              BIGSERIAL PRIMARY KEY,
    pipeline_run_id BIGINT NOT NULL REFERENCES ops.pipeline_runs(id),
    agent           TEXT NOT NULL CHECK (agent IN ('collector', 'cleaner', 'classifier', 'analyst', 'reviewer')),
    attempt         INTEGER NOT NULL DEFAULT 1,
    status          TEXT NOT NULL DEFAULT 'running' CHECK (status IN ('running', 'succeeded', 'failed')),
    rows_written    INTEGER,
    error           TEXT,
    started_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    finished_at     TIMESTAMPTZ
);
CREATE INDEX IF NOT EXISTS idx_agent_runs_pipeline ON ops.agent_runs(pipeline_run_id);

-- Collector checkpoint: years fully fetched in a run are skipped when that run is resumed.
CREATE TABLE IF NOT EXISTS ops.collector_progress (
    pipeline_run_id BIGINT NOT NULL REFERENCES ops.pipeline_runs(id),
    report_year     INTEGER NOT NULL,
    api_total       INTEGER NOT NULL,
    fetched         INTEGER NOT NULL,
    completed_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (pipeline_run_id, report_year)
);

-- ---------------------------------------------------------------- raw (COLLECTOR)
CREATE TABLE IF NOT EXISTS raw.drug_enforcement (
    recall_number   TEXT PRIMARY KEY,
    payload         JSONB NOT NULL,           -- the API record, untouched
    query_year      INTEGER NOT NULL,         -- which yearly query returned it
    pipeline_run_id BIGINT NOT NULL REFERENCES ops.pipeline_runs(id),
    fetched_at      TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- ---------------------------------------------------------------- clean (CLEANER)
CREATE TABLE IF NOT EXISTS clean.recalls (
    recall_number          TEXT PRIMARY KEY REFERENCES raw.drug_enforcement(recall_number),
    event_id               TEXT NOT NULL,
    classification         TEXT NOT NULL CHECK (classification IN ('Class I', 'Class II', 'Class III')),
    severity_rank          SMALLINT NOT NULL CHECK (severity_rank IN (1, 2, 3)),  -- 1 = most serious
    status                 TEXT,
    report_date            DATE NOT NULL,
    report_year            INTEGER NOT NULL,
    recall_initiation_date DATE,
    recalling_firm         TEXT,
    product_description    TEXT,
    reason_for_recall      TEXT NOT NULL,     -- whitespace-normalized original text
    reason_hash            TEXT NOT NULL,     -- md5 of lower-cased reason: the classifier's unit of work
    voluntary_mandated     TEXT,
    state                  TEXT,
    country                TEXT,
    distribution_pattern   TEXT,
    pipeline_run_id        BIGINT NOT NULL REFERENCES ops.pipeline_runs(id)
);
CREATE INDEX IF NOT EXISTS idx_clean_reason_hash ON clean.recalls(reason_hash);
CREATE INDEX IF NOT EXISTS idx_clean_event ON clean.recalls(event_id);

CREATE TABLE IF NOT EXISTS clean.rejected_recalls (
    recall_number   TEXT PRIMARY KEY REFERENCES raw.drug_enforcement(recall_number),
    reject_reason   TEXT NOT NULL,
    pipeline_run_id BIGINT NOT NULL REFERENCES ops.pipeline_runs(id)
);

-- ---------------------------------------------------------------- classified (CLASSIFIER)
CREATE TABLE IF NOT EXISTS classified.reason_labels (
    reason_hash     TEXT PRIMARY KEY,
    reason_text     TEXT NOT NULL,
    category        TEXT NOT NULL CHECK (category IN (
                        'STERILITY_MICROBIAL', 'CHEMICAL_CONTAMINATION', 'POTENCY_DISSOLUTION',
                        'SPECIFICATION_STABILITY', 'FOREIGN_PARTICULATE', 'CGMP_PROCESS',
                        'LABELING_MIXUP', 'PACKAGING_CONTAINER', 'UNAPPROVED_UNDECLARED', 'OTHER')),
    confidence      REAL NOT NULL CHECK (confidence BETWEEN 0 AND 1),
    rationale       TEXT,
    model           TEXT NOT NULL,
    prompt_version  TEXT NOT NULL,
    pipeline_run_id BIGINT NOT NULL REFERENCES ops.pipeline_runs(id),
    labelled_at     TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- Read-only join used by the analyst and reviewer.
CREATE OR REPLACE VIEW classified.recalls_labelled AS
SELECT r.recall_number, r.event_id, r.classification, r.severity_rank, r.report_date,
       r.report_year, r.recalling_firm, r.reason_for_recall, l.category, l.confidence
FROM clean.recalls r
JOIN classified.reason_labels l USING (reason_hash);

-- ---------------------------------------------------------------- analysis (ANALYST)
CREATE TABLE IF NOT EXISTS analysis.findings (
    id              BIGSERIAL PRIMARY KEY,
    pipeline_run_id BIGINT NOT NULL REFERENCES ops.pipeline_runs(id),
    finding_no      SMALLINT NOT NULL CHECK (finding_no BETWEEN 1 AND 3),
    topic           TEXT NOT NULL CHECK (topic IN ('top_cause', 'severity', 'trend')),
    title           TEXT NOT NULL,
    headline_label  TEXT NOT NULL,     -- the category the headline number is about
    headline_value  NUMERIC NOT NULL,  -- the number
    headline_unit   TEXT NOT NULL,
    query           TEXT NOT NULL,     -- exact SQL behind the number (first row = headline)
    result          JSONB NOT NULL,    -- full result table of that SQL
    summary         TEXT NOT NULL,     -- plain-English summary
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (pipeline_run_id, finding_no)
);

-- ---------------------------------------------------------------- review (REVIEWER)
CREATE TABLE IF NOT EXISTS review.label_audits (
    id              BIGSERIAL PRIMARY KEY,
    pipeline_run_id BIGINT NOT NULL REFERENCES ops.pipeline_runs(id),
    reason_hash     TEXT NOT NULL REFERENCES classified.reason_labels(reason_hash),
    assigned        TEXT NOT NULL,
    judged          TEXT NOT NULL,
    agrees          BOOLEAN NOT NULL,
    judge_note      TEXT,
    model           TEXT NOT NULL,
    UNIQUE (pipeline_run_id, reason_hash)
);

CREATE TABLE IF NOT EXISTS review.finding_reviews (
    id               BIGSERIAL PRIMARY KEY,
    finding_id       BIGINT NOT NULL UNIQUE REFERENCES analysis.findings(id),
    verdict          TEXT NOT NULL CHECK (verdict IN ('CONFIRMED', 'ADJUSTED', 'REJECTED')),
    reason           TEXT NOT NULL,
    reproduced_value NUMERIC,
    adjusted_value   NUMERIC,
    checks           JSONB NOT NULL,
    created_at       TIMESTAMPTZ NOT NULL DEFAULT now()
);
