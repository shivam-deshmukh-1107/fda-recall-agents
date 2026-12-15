"""Export one pipeline run's findings, evidence and attributions as JSON files for the review UI.

Reuses the analyst's and reviewer's own SQL, so the UI shows exactly what the agents computed.
Each file is {"rows": [...], "meta": [...]}; meta carries this script and its input, for provenance.

Usage: python -m reporting.review_data [RUN_ID]   (default: latest succeeded run) -> review_data/*.json
"""
import json
import subprocess
import sys
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from urllib.parse import quote

from psycopg.rows import dict_row

from agents.analyst import FINDINGS, sql_for
from agents.classifier import CATEGORIES
from agents.reviewer import ALT_SQL, PRODUCT_SQL, cohen_kappa, wilson
from core.db import ROOT, connect, latest_succeeded_run

OUT = ROOT / "review_data"
REPO = "https://github.com/shivam-deshmukh-1107/fda-recall-agents"
OPENFDA = "https://api.fda.gov/drug/enforcement.json"
DOCS_API = "https://open.fda.gov/apis/drug/enforcement/"
DOCS_CLASSES = "https://www.fda.gov/safety/industry-guidance-recalls/recalls-background-and-definitions"

EVIDENCE_SQL = """\
SELECT e.event_id, e.recalling_firm AS firm, e.products, e.report_year, e.classification, e.categories_in_event,
       min(r.recall_number) AS example_recall, min(r.reason_for_recall) AS reason
FROM classified.events_labelled e
JOIN classified.recalls_labelled r USING (pipeline_run_id, event_id)
WHERE e.pipeline_run_id = %(run)s AND e.category = %(cat)s
  AND (%(class_i)s = false OR e.classification = 'Class I')
GROUP BY e.event_id, e.recalling_firm, e.products, e.report_year, e.classification, e.categories_in_event
ORDER BY e.products DESC, e.event_id
LIMIT 8"""


def plain(v):
    """Make a database value JSON-friendly (Decimal -> float, dates -> ISO text)."""
    if isinstance(v, Decimal):
        return float(v)
    if isinstance(v, (date, datetime)):
        return v.isoformat()
    return v


def rows_of(cur, sql, params=None) -> list[dict]:
    """Run a query and return its rows as plain dicts."""
    return [{k: plain(v) for k, v in r.items()} for r in cur.execute(sql, params).fetchall()]


def pretty(cat: str) -> str:
    """Readable label for a category code."""
    return CATEGORIES[cat][0]


def code_link(path: str, commit: str) -> str:
    """GitHub link to a file at the exact commit that produced the data."""
    return f"{REPO}/blob/{commit}/{path}"


def collect(run_id: int) -> dict:
    """All review datasets for one run's snapshot, as lists of plain dicts. Used by the export and review_app.py."""
    git = subprocess.run(["git", "rev-parse", "HEAD"], cwd=ROOT, capture_output=True, text=True)
    commit = git.stdout.strip() or "main"  # links to code point at the exact commit that produced the data
    p = {"run": run_id}
    with connect() as conn:
        cur = conn.cursor(row_factory=dict_row)
        findings = rows_of(cur, """
            SELECT f.finding_no, f.topic, f.title, f.headline_label, f.headline_value, f.headline_unit, f.summary,
                   f.query, r.verdict, r.reason AS review_reason, r.reproduced_value, r.adjusted_value,
                   (r.checks ->> 'alt_value')::numeric AS alt_value,
                   (r.checks ->> 'product_level_value')::numeric AS product_value,
                   (r.checks ->> 'labels_agreed')::int AS labels_agreed,
                   (r.checks ->> 'labels_audited')::int AS labels_audited
            FROM analysis.findings f JOIN review.finding_reviews r ON r.finding_id = f.id
            WHERE f.pipeline_run_id = %(run)s ORDER BY f.finding_no""", p)
        if len(findings) != 3:
            raise SystemExit(f"run {run_id} has {len(findings)} reviewed findings, expected 3")
        meta = rows_of(cur, """
            SELECT (SELECT count(*) FROM classified.recalls_labelled WHERE pipeline_run_id = %(run)s) AS recalls,
                   (SELECT count(*) FROM classified.events_labelled WHERE pipeline_run_id = %(run)s) AS events,
                   (SELECT count(*) FILTER (WHERE categories_in_event > 1) FROM classified.events_labelled
                     WHERE pipeline_run_id = %(run)s) AS mixed_events,
                   (SELECT max(fetched_at) FROM raw.drug_enforcement WHERE pipeline_run_id = %(run)s) AS fetched_at,
                   (SELECT max(model) FROM classified.reason_labels WHERE pipeline_run_id = %(run)s) AS label_model,
                   (SELECT count(*) FILTER (WHERE reused_from_run IS NOT NULL) FROM classified.reason_labels
                     WHERE pipeline_run_id = %(run)s) AS labels_reused,
                   (SELECT max(model) FROM review.label_audits WHERE pipeline_run_id = %(run)s) AS review_model,
                   (SELECT finished_at FROM ops.pipeline_runs WHERE id = %(run)s) AS finished_at""", p)[0]

        # One row per category: every metric the findings, the robustness recount and the product context use.
        cats = {c: {"category": pretty(c), "code": c} for c in CATEGORIES}
        for spec in FINDINGS.values():
            for r in rows_of(cur, sql_for(spec.sql, run_id)):
                cats[r.pop("category")].update(r)
        # The reviewer's robustness recount and the product-level context, per category.
        for topic, alt_col, prod_col in (("top_cause", "alt_pct_of_events", "product_pct"),
                                         ("severity", "alt_class_i_pct", "product_class_i_pct"),
                                         ("trend", "alt_change_pp", "product_change_pp")):
            for r in rows_of(cur, sql_for(ALT_SQL[topic], run_id)):
                cats[r["category"]][alt_col] = r["value"]
            for r in rows_of(cur, sql_for(PRODUCT_SQL[topic], run_id)):
                cats[r["category"]][prod_col] = r["value"]
        for r in rows_of(cur, """SELECT assigned AS category, count(*) FILTER (WHERE agrees) AS labels_agreed,
                                        count(*) AS labels_audited
                                 FROM review.label_audits WHERE pipeline_run_id = %(run)s GROUP BY 1""", p):
            low, high = wilson(r["labels_agreed"], r["labels_audited"])
            pct = round(100 * r["labels_agreed"] / r["labels_audited"])
            cats[r.pop("category")].update(r, label_agreement_pct=pct,
                                           ci95_low_pct=round(100 * low), ci95_high_pct=round(100 * high))
        categories = sorted((c for c in cats.values() if c.get("events")), key=lambda c: -c["events"])

        evidence = []
        for f in findings:
            params = {**p, "cat": f["headline_label"], "class_i": f["topic"] == "severity"}
            for r in rows_of(cur, EVIDENCE_SQL, params):
                evidence.append({
                    "finding_no": f["finding_no"], **r,
                    "event_url": f"{OPENFDA}?search=event_id:{quote(r['event_id'])}&limit=100",
                    "recall_url": f"{OPENFDA}?search=recall_number:%22{quote(r['example_recall'])}%22",
                })

        audits = rows_of(cur, """
            SELECT l.reason_text, a.assigned, a.judged, a.agrees, a.judge_note, a.events_using
            FROM review.label_audits a
            JOIN classified.reason_labels l USING (pipeline_run_id, reason_hash)
            WHERE a.pipeline_run_id = %(run)s ORDER BY a.agrees, a.events_using DESC, a.assigned""", p)
        kappa = cohen_kappa([(a["assigned"], a["judged"]) for a in audits])
        agreed = sum(a["agrees"] for a in audits)
        low, high = wilson(agreed, len(audits))
        meta.update(labels_audited=len(audits), labels_agreed=agreed,
                    kappa=None if kappa is None else round(kappa, 3),
                    ci95_low_pct=round(100 * low), ci95_high_pct=round(100 * high))
        for a in audits:
            a["assigned"], a["judged"] = pretty(a["assigned"]), pretty(a["judged"])

        yearly = rows_of(cur, """
            SELECT report_year AS year, count(*) AS events, sum(products) AS products,
                   count(*) FILTER (WHERE classification = 'Class I') AS class_i_events,
                   round(100.0 * count(*) FILTER (WHERE classification = 'Class I') / count(*), 1) AS class_i_pct
            FROM classified.events_labelled WHERE pipeline_run_id = %(run)s GROUP BY 1 ORDER BY 1""", p)
        runlog = rows_of(cur, """
            SELECT agent, attempt, status, rows_written,
                   round(extract(epoch FROM finished_at - started_at)) AS seconds
            FROM ops.agent_runs WHERE pipeline_run_id = %(run)s ORDER BY id""", p)

    for f in findings:
        f["category"] = pretty(f.pop("headline_label"))
        low, high = wilson(f["labels_agreed"] or 0, f["labels_audited"] or 0)
        f["ci95_low_pct"], f["ci95_high_pct"] = round(100 * low), round(100 * high)

    attributions = [row for f in findings for row in supporting_sources(f, meta, run_id, commit)]

    return {"meta": {**meta, "run_id": run_id, "commit": commit}, "findings": findings, "categories": categories,
            "evidence": evidence, "attributions": attributions, "label_audits": audits, "yearly": yearly,
            "run_log": runlog}


def supporting_sources(f: dict, meta: dict, run_id: int, commit: str) -> list[dict]:
    """The "This finding is supported by ..." list for one finding: data, query, checks, source, docs."""
    rows = []

    def add(kind: str, name: str, detail: str, link: str) -> None:
        rows.append({"finding_no": f["finding_no"], "kind": kind, "name": name, "detail": detail, "link": link})

    adjusted = f"; adjusted value {f['adjusted_value']}" if f["adjusted_value"] is not None else ""
    add("Data", f"classified.events_labelled, run {run_id} snapshot (PostgreSQL)",
        f"{meta['events']:,} recall events covering {meta['recalls']:,} recalled products, report dates 2020-2025",
        code_link("schema.sql", commit))
    add("Query", f"Analyst query for finding {f['finding_no']} (analysis.findings.query)",
        f"Headline {f['headline_value']} ({f['headline_unit']}); reviewer re-ran it and got {f['reproduced_value']}",
        code_link("agents/analyst.py", commit))
    add("Review check", "Robustness recount: each event under every category its products carry",
        f"Value {f['alt_value']}{adjusted}", code_link("agents/reviewer.py", commit))
    add("Review check", f"Blind label audit by {meta['review_model']}",
        f"{f['labels_agreed']} of {f['labels_audited']} sampled {f['category']} labels agreed "
        f"(95% CI {f['ci95_low_pct']}-{f['ci95_high_pct']}%)",
        code_link("agents/reviewer.py", commit))
    add("Context", "Same metric counted per recalled product",
        f"{f['product_value']} (not used for the finding: skewed by large multi-product recalls)",
        code_link("agents/reviewer.py", commit))
    class_i_only = " (Class I only)" if f["topic"] == "severity" else ""
    add("Evidence", f"Largest recall events in {f['category']}{class_i_only}",
        "Listed below with links to each event's records in openFDA", "")
    add("Classification", f"Root-cause labels by {meta['label_model']}",
        "Category definitions and prompt", code_link("agents/classifier.py", commit))
    add("Source", "openFDA Drug Enforcement API",
        f"report_date 2020-01-01 to 2025-12-31, retrieved {str(meta['fetched_at'])[:10]}",
        f"{OPENFDA}?search=report_date:[20200101+TO+20251231]&limit=1")
    add("Docs", "openFDA drug enforcement API documentation",
        "Field definitions, including classification and event_id", DOCS_API)
    if f["topic"] == "severity":
        add("Docs", "FDA: Recalls background and definitions", "What Class I, II and III mean", DOCS_CLASSES)
    return rows


def export(run_id: int) -> list[Path]:
    """Write the review data for one run to review_data/*.json; returns the files written."""
    data = collect(run_id)
    meta = data.pop("meta")
    provenance = [
        {"label": "reporting/review_data.py", "value": Path(__file__).read_text(encoding="utf-8"),
         "type": "code", "lang": "python"},
        {"label": "Input", "value": f"PostgreSQL, pipeline run {run_id} "
                                    f"(finished {str(meta['finished_at'])[:16]} UTC), code {meta['commit'][:7]}"},
    ]
    OUT.mkdir(exist_ok=True)
    written = []
    for name, rows in data.items():
        path = OUT / f"{name}.json"
        path.write_text(json.dumps({"rows": rows, "meta": provenance}, default=plain, indent=1), encoding="utf-8")
        written.append(path)
    return written


if __name__ == "__main__":
    rid = int(sys.argv[1]) if len(sys.argv) > 1 else latest_succeeded_run()
    for path in export(rid):
        print(path.relative_to(ROOT), path.stat().st_size, "bytes")
    print("exported at", datetime.now(UTC).isoformat(timespec="seconds"))
