"""Export one pipeline run's findings, evidence and attributions as JSON files for the review UI.

Reuses the analyst's and reviewer's own SQL, so the UI shows exactly what the agents computed.
Each file is {"rows": [...], "meta": [...]}; meta carries this script and its input, for provenance.

Usage: python export_review.py [RUN_ID]   (default: latest succeeded run) -> review_data/*.json
"""
import json
import subprocess
import sys
from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path
from urllib.parse import quote

from psycopg.rows import dict_row

from agents.analyst import FINDINGS
from agents.classifier import CATEGORIES
from agents.reviewer import EVENT_SQL
from db import connect

HERE = Path(__file__).parent
OUT = HERE / "review_data"
REPO = "https://github.com/shivam-deshmukh-1107/fda-recall-agents"
OPENFDA = "https://api.fda.gov/drug/enforcement.json"
DOCS_API = "https://open.fda.gov/apis/drug/enforcement/"
DOCS_CLASSES = "https://www.fda.gov/safety/industry-guidance-recalls/recalls-background-and-definitions"

EVIDENCE_SQL = """\
WITH cat AS (SELECT count(*) AS n FROM classified.recalls_labelled WHERE category = %(cat)s)
SELECT event_id, min(recalling_firm) AS firm, count(*) AS products,
       round(100.0 * count(*) / (SELECT n FROM cat), 1) AS share_of_category_pct,
       min(report_year) AS report_year, string_agg(DISTINCT classification, ', ') AS classification,
       min(recall_number) AS example_recall, min(reason_for_recall) AS reason
FROM classified.recalls_labelled
WHERE category = %(cat)s AND (%(class_i)s = false OR classification = 'Class I')
GROUP BY event_id
ORDER BY products DESC, event_id
LIMIT 8"""


def plain(v):
    if isinstance(v, Decimal):
        return float(v)
    if isinstance(v, (date, datetime)):
        return v.isoformat()
    return v


def rows_of(cur, sql, params=None) -> list[dict]:
    return [{k: plain(v) for k, v in r.items()} for r in cur.execute(sql, params).fetchall()]


def pretty(cat: str) -> str:
    return CATEGORIES[cat][0]


def code_link(path: str, commit: str) -> str:
    return f"{REPO}/blob/{commit}/{path}"


def collect(run_id: int) -> dict:
    """All review datasets for one run, as lists of plain dicts. Used by the export and by review_app.py."""
    commit =subprocess.run(["git", "rev-parse", "HEAD"], cwd=HERE, capture_output=True, text=True).stdout.strip() or "main"
    with connect() as conn:
        cur = conn.cursor(row_factory=dict_row)
        findings = rows_of(cur, """
            SELECT f.finding_no, f.topic, f.title, f.headline_label, f.headline_value, f.headline_unit, f.summary,
                   f.query, r.verdict, r.reason AS review_reason, r.reproduced_value, r.adjusted_value,
                   (r.checks ->> 'event_level_value')::numeric AS event_value,
                   round(100 * (r.checks ->> 'label_agreement')::numeric) AS label_agreement_pct,
                   (r.checks ->> 'labels_audited')::int AS labels_audited
            FROM analysis.findings f JOIN review.finding_reviews r ON r.finding_id = f.id
            WHERE f.pipeline_run_id = %s ORDER BY f.finding_no""", (run_id,))
        if len(findings) != 3:
            raise SystemExit(f"run {run_id} has {len(findings)} reviewed findings, expected 3")
        meta = rows_of(cur, """
            SELECT (SELECT count(*) FROM classified.recalls_labelled) AS recalls,
                   (SELECT count(DISTINCT event_id) FROM classified.recalls_labelled) AS events,
                   (SELECT max(fetched_at) FROM raw.drug_enforcement) AS fetched_at,
                   (SELECT max(model) FROM classified.reason_labels) AS label_model,
                   (SELECT max(model) FROM review.label_audits WHERE pipeline_run_id = %s) AS review_model,
                   (SELECT finished_at FROM ops.pipeline_runs WHERE id = %s) AS finished_at""",
                       (run_id, run_id))[0]

        # One row per category: every metric the three findings and the reviewer's recounts use.
        cats = {c: {"category": pretty(c), "code": c} for c in CATEGORIES}
        for topic, (_, _, sql, _, _) in FINDINGS.items():
            for r in rows_of(cur, sql):
                cats[r.pop("category")].update(r)
        for topic, col in (("top_cause", "pct_of_events"), ("severity", "class_i_pct_events"), ("trend", "change_pp_events")):
            for r in rows_of(cur, EVENT_SQL[topic]):
                cats[r["category"]][col] = r["value"]
        for r in rows_of(cur, "SELECT category, count(DISTINCT event_id) AS events FROM classified.recalls_labelled GROUP BY 1"):
            cats[r["category"]]["events"] = r["events"]
        for r in rows_of(cur, """SELECT assigned AS category, round(100.0 * avg(agrees::int)) AS label_agreement_pct,
                                        count(*) AS labels_audited
                                 FROM review.label_audits WHERE pipeline_run_id = %s GROUP BY 1""", (run_id,)):
            cats[r.pop("category")].update(r)
        categories = sorted((c for c in cats.values() if c.get("recalls")), key=lambda c: -c["recalls"])

        evidence = []
        for f in findings:
            for r in rows_of(cur, EVIDENCE_SQL, {"cat": f["headline_label"], "class_i": f["topic"] == "severity"}):
                evidence.append({
                    "finding_no": f["finding_no"], **r,
                    "event_url": f"{OPENFDA}?search=event_id:{quote(r['event_id'])}&limit=100",
                    "recall_url": f"{OPENFDA}?search=recall_number:%22{quote(r['example_recall'])}%22",
                })

        audits = rows_of(cur, """
            SELECT l.reason_text, a.assigned, a.judged, a.agrees, a.judge_note, u.recalls AS recalls_using_text
            FROM review.label_audits a
            JOIN classified.reason_labels l USING (reason_hash)
            JOIN (SELECT reason_hash, count(*) AS recalls FROM clean.recalls GROUP BY 1) u USING (reason_hash)
            WHERE a.pipeline_run_id = %s ORDER BY a.agrees, a.assigned, u.recalls DESC""", (run_id,))
        for a in audits:
            a["assigned"], a["judged"] = pretty(a["assigned"]), pretty(a["judged"])

        yearly = rows_of(cur, """
            SELECT report_year AS year, count(*) AS recalls, count(DISTINCT event_id) AS events,
                   count(*) FILTER (WHERE classification = 'Class I') AS class_i,
                   round(100.0 * count(*) FILTER (WHERE classification = 'Class I') / count(*), 1) AS class_i_pct
            FROM classified.recalls_labelled GROUP BY 1 ORDER BY 1""")
        runlog = rows_of(cur, """
            SELECT agent, attempt, status, rows_written,
                   round(extract(epoch FROM finished_at - started_at)) AS seconds
            FROM ops.agent_runs WHERE pipeline_run_id = %s ORDER BY id""", (run_id,))

    for f in findings:
        f["category"] = pretty(f.pop("headline_label"))

    # "This finding is supported by ..." - one row per source behind each finding.
    attributions = []
    for f in findings:
        n = f["finding_no"]
        add = lambda kind, name, detail, link: attributions.append(
            {"finding_no": n, "kind": kind, "name": name, "detail": detail, "link": link})
        add("Data", "classified.recalls_labelled (PostgreSQL)",
            f"{meta['recalls']:,} recalls in {meta['events']:,} recall events, report dates 2020-2025",
            code_link("schema.sql", commit))
        add("Query", f"Analyst query for finding {n} (analysis.findings.query)",
            f"Headline {f['headline_value']} ({f['headline_unit']}); reviewer re-ran it and got {f['reproduced_value']}",
            code_link("agents/analyst.py", commit))
        add("Review check", "Recount by recall event instead of product",
            f"Event-level value {f['event_value']}" + (f"; adjusted value {f['adjusted_value']}" if f["adjusted_value"] is not None else ""),
            code_link("agents/reviewer.py", commit))
        add("Review check", f"Blind label audit by {meta['review_model']}",
            f"{f['label_agreement_pct']:.0f}% of {f['labels_audited']} sampled {f['category']} labels agreed",
            code_link("agents/reviewer.py", commit))
        add("Evidence", f"Largest recall events in {f['category']}" + (" (Class I only)" if f["topic"] == "severity" else ""),
            "Listed below with links to each event's records in openFDA", "")
        add("Classification", f"Root-cause labels by {meta['label_model']}",
            "Category definitions and prompt", code_link("agents/classifier.py", commit))
        add("Source", "openFDA Drug Enforcement API",
            f"report_date 2020-01-01 to 2025-12-31, retrieved {meta['fetched_at'][:10]}",
            f"{OPENFDA}?search=report_date:[20200101+TO+20251231]&limit=1")
        add("Docs", "openFDA drug enforcement API documentation", "Field definitions, including classification and event_id", DOCS_API)
        if f["topic"] == "severity":
            add("Docs", "FDA: Recalls background and definitions", "What Class I, II and III mean", DOCS_CLASSES)

    return {"meta": {**meta, "run_id": run_id, "commit": commit}, "findings": findings, "categories": categories,
            "evidence": evidence, "attributions": attributions, "label_audits": audits, "yearly": yearly,
            "run_log": runlog}


def export(run_id: int) -> list[Path]:
    data = collect(run_id)
    meta = data.pop("meta")
    provenance = [
        {"label": "export_review.py", "value": Path(__file__).read_text(encoding="utf-8"), "type": "code", "lang": "python"},
        {"label": "Input", "value": f"PostgreSQL, pipeline run {run_id} (finished {str(meta['finished_at'])[:16]} UTC), code {meta['commit'][:7]}"},
    ]
    OUT.mkdir(exist_ok=True)
    written = []
    for name, rows in data.items():
        path = OUT / f"{name}.json"
        path.write_text(json.dumps({"rows": rows, "meta": provenance}, default=plain, indent=1), encoding="utf-8")
        written.append(path)
    return written


if __name__ == "__main__":
    if len(sys.argv) > 1:
        rid = int(sys.argv[1])
    else:
        with connect() as c:
            rid = c.execute("SELECT max(id) FROM ops.pipeline_runs WHERE status = 'succeeded'").fetchone()[0]
    for p in export(rid):
        print(p.relative_to(HERE), p.stat().st_size, "bytes")
    print("exported at", datetime.now(timezone.utc).isoformat(timespec="seconds"))
