"""Render REPORT.md for one pipeline run, purely from what the agents wrote to Postgres for that run.

Usage: python -m reporting.report [RUN_ID]   (default: latest succeeded run)
"""
import sys
from pathlib import Path

from psycopg.rows import dict_row

from agents.analyst import FINDINGS
from agents.classifier import CATEGORIES
from agents.reviewer import cohen_kappa, wilson
from core.db import ROOT, connect, latest_succeeded_run

OUT = ROOT / "REPORT.md"

LIMITATIONS = """\
- **Unit of count.** openFDA has one record per recalled *product*, and one recall event can cover up to
  ~200 products. Findings count recall *events*, so a single large recall weighs the same as a small one.
  Each event gets the category most of its products carry (about 1% of events mix categories; the
  reviewer re-checks every finding counting those events under each category). Product-level numbers are
  shown in the review UI for context; they are dominated by a few large compounding-pharmacy recalls.
- **Labels come from an LLM.** Categories are assigned by Gemini from the short FDA reason text. The
  reviewer's blind audit by a second model gives per-category agreement with 95% intervals above;
  the auditor is also an LLM, so agreement measures consistency between two models, not ground truth.
- **Report date, not event date.** Years are the date FDA published the record (`report_date`), which
  can trail the start of the recall by weeks or months.
- **Coverage.** openFDA enforcement reports cover recalls FDA classified; they are not a complete
  census of every quality problem, and the data is published "as is" (see openFDA disclaimer).
- **No significance test on the trend.** Finding 3 compares two-year shares (2020-21 vs 2024-25) to damp
  single-year noise, but shifts of a few points between windows of ~400-700 events can be noise.
  It is a shift in *mix* (shares), not a statement about the absolute number of quality failures."""


def table(rows: list[dict], cols: list[str], limit: int | None = None) -> str:
    """Render rows as a Markdown table (optionally only the first `limit` rows)."""
    rows = rows[:limit] if limit else rows
    out = ["| " + " | ".join(cols) + " |", "|" + "---|" * len(cols)]
    for r in rows:
        out.append("| " + " | ".join("" if r.get(c) is None else str(r.get(c)) for c in cols) + " |")
    return "\n".join(out)


def pretty(rows: list[dict]) -> list[dict]:
    """Replace category codes with their readable labels."""
    return [{**r, "category": CATEGORIES.get(r.get("category"), (r.get("category"),))[0]} for r in rows]


def result_columns(finding: dict) -> list[str]:
    """Column order for a finding's result table: category, then the headline column, then the rest.

    Needed because jsonb does not keep key order.
    """
    headline = FINDINGS[finding["topic"]].column
    return ["category"] + sorted(set(finding["result"][0]) - {"category"}, key=lambda k: k != headline)


def render(run_id: int) -> str:
    """Build the full REPORT.md text for one run, from that run's rows only."""
    with connect() as conn:
        q = conn.cursor(row_factory=dict_row)
        run = q.execute("SELECT * FROM ops.pipeline_runs WHERE id = %s", (run_id,)).fetchone()
        if run is None:
            raise SystemExit(f"no pipeline run {run_id}")
        p = {"run": run_id}
        steps = q.execute(
            """SELECT agent, attempt, status, rows_written,
                      round(extract(epoch FROM finished_at - started_at)) AS seconds
               FROM ops.agent_runs WHERE pipeline_run_id = %(run)s ORDER BY id""", p).fetchall()
        counts = q.execute(
            """SELECT (SELECT count(*) FROM raw.drug_enforcement WHERE pipeline_run_id = %(run)s) AS raw,
                      (SELECT count(*) FROM clean.recalls WHERE pipeline_run_id = %(run)s) AS clean,
                      (SELECT count(*) FROM clean.rejected_recalls WHERE pipeline_run_id = %(run)s) AS rejected,
                      (SELECT count(*) FROM classified.events_labelled WHERE pipeline_run_id = %(run)s) AS events,
                      (SELECT count(*) FILTER (WHERE categories_in_event > 1) FROM classified.events_labelled
                        WHERE pipeline_run_id = %(run)s) AS mixed_events,
                      (SELECT count(DISTINCT reason_hash) FROM clean.recalls
                        WHERE pipeline_run_id = %(run)s) AS distinct_reasons,
                      (SELECT count(*) FROM classified.reason_labels WHERE pipeline_run_id = %(run)s) AS labelled,
                      (SELECT count(*) FROM classified.reason_labels
                        WHERE pipeline_run_id = %(run)s AND reused_from_run IS NOT NULL) AS reused,
                      (SELECT string_agg(DISTINCT model, ', ') FROM classified.reason_labels
                        WHERE pipeline_run_id = %(run)s) AS model""", p).fetchone()
        rejects = q.execute(
            """SELECT reject_reason, count(*) AS records FROM clean.rejected_recalls
               WHERE pipeline_run_id = %(run)s GROUP BY 1 ORDER BY 2 DESC""", p).fetchall()
        per_year = q.execute(
            """SELECT report_year AS year, count(*) AS events, sum(products) AS products,
                      count(*) FILTER (WHERE classification = 'Class I') AS class_i_events,
                      round(100.0 * count(*) FILTER (WHERE classification = 'Class I') / count(*), 1) AS class_i_pct
               FROM classified.events_labelled WHERE pipeline_run_id = %(run)s GROUP BY 1 ORDER BY 1""", p).fetchall()
        cats = q.execute(
            """SELECT e.category, count(*) AS events, sum(e.products) AS products,
                      round(100.0 * count(*) / sum(count(*)) OVER (), 1) AS pct_of_events,
                      round(100.0 * avg((e.classification = 'Class I')::int), 1) AS class_i_pct
               FROM classified.events_labelled e WHERE e.pipeline_run_id = %(run)s
               GROUP BY e.category ORDER BY events DESC""", p).fetchall()
        agreement = {r["assigned"]: r for r in q.execute(
            """SELECT assigned, count(*) FILTER (WHERE agrees) AS agreed, count(*) AS audited
               FROM review.label_audits WHERE pipeline_run_id = %(run)s GROUP BY 1""", p)}
        mix_rows = q.execute(
            """SELECT category, report_year,
                      round(100.0 * count(*) / sum(count(*)) OVER (PARTITION BY report_year), 1) AS pct
               FROM classified.events_labelled WHERE pipeline_run_id = %(run)s GROUP BY 1, 2""", p).fetchall()
        findings = q.execute(
            """SELECT f.*, r.verdict, r.reason AS review_reason, r.adjusted_value, r.checks
               FROM analysis.findings f LEFT JOIN review.finding_reviews r ON r.finding_id = f.id
               WHERE f.pipeline_run_id = %(run)s ORDER BY f.finding_no""", p).fetchall()
        pairs = [(a, j) for a, j in conn.execute(
            "SELECT assigned, judged FROM review.label_audits WHERE pipeline_run_id = %(run)s", p)]
        audit_model = conn.execute("SELECT max(model) FROM review.label_audits WHERE pipeline_run_id = %(run)s",
                                   p).fetchone()[0]
        disagreements = q.execute(
            """SELECT left(l.reason_text, 110) AS reason_text, a.assigned, a.judged, a.events_using, a.judge_note
               FROM review.label_audits a JOIN classified.reason_labels l USING (pipeline_run_id, reason_hash)
               WHERE a.pipeline_run_id = %(run)s AND NOT a.agrees
               ORDER BY a.events_using DESC LIMIT 15""", p).fetchall()

    for c in cats:
        a = agreement.get(c["category"])
        if a:
            low, high = wilson(a["agreed"], a["audited"])
            c["agreement"] = f"{a['agreed']}/{a['audited']} ({100 * a['agreed'] / a['audited']:.0f}%)"
            c["ci95"] = f"{100 * low:.0f}-{100 * high:.0f}%"
    for d in disagreements:
        d["assigned"], d["judged"] = CATEGORIES[d["assigned"]][0], CATEGORIES[d["judged"]][0]

    years = sorted({r["report_year"] for r in mix_rows})
    mix = {}
    for r in mix_rows:
        mix.setdefault(r["category"], {"category": r["category"]})[str(r["report_year"])] = r["pct"]
    mix_table = pretty(sorted(mix.values(), key=lambda m: -(m.get(str(years[0])) or 0)))
    agreed_all = sum(a == j for a, j in pairs)
    low_all, high_all = wilson(agreed_all, len(pairs))
    kappa = cohen_kappa(pairs)

    L = ["# Why US drugs are recalled, which reasons are most serious, and how that changed (2020-2025)", ""]
    L += [f"Pipeline run **{run_id}** ({run['status']}, finished {str(run['finished_at'] or 'n/a')[:16]} UTC). "
          f"Source: openFDA drug enforcement API. Generated by `reporting/report.py` from this run's snapshot "
          f"in Postgres; every number below comes from a stored query. Unit of count: the recall **event**.", ""]
    L += ["## Answer in brief", ""]
    for f in findings:
        L.append(f"{f['finding_no']}. **{f['title']}** - {f['summary']}  ")
        L.append(f"   *Reviewer: {f['verdict']}.* {f['review_reason']}")
    L += [""]

    L += ["## Data", "",
          f"- Raw records collected (report_date 2020-2025): **{counts['raw']:,}**",
          f"- Clean, analysis-ready recalled products: **{counts['clean']:,}** "
          f"in **{counts['events']:,}** recall events "
          f"({counts['mixed_events']} events mix more than one category)",
          f"- Rejected by the cleaner: **{counts['rejected']:,}**"
          + ("".join(f"; {r['reject_reason']}: {r['records']}" for r in rejects) if rejects else ""),
          f"- Distinct reason texts: **{counts['distinct_reasons']:,}**, labelled: **{counts['labelled']:,}** "
          f"(model: {counts['model']}; {counts['reused']:,} labels reused from earlier runs)", "",
          table(per_year, ["year", "events", "products", "class_i_events", "class_i_pct"]), ""]

    L += ["## Root-cause categories", "",
          "Designed for this question: each is a distinct, actionable failure type that can be told apart from "
          "the FDA reason text. A specific defect beats a generic \"CGMP deviations\" mention.", "",
          "| category | definition |", "|---|---|"]
    L += [f"| {label} | {definition} |" for label, definition in CATEGORIES.values()]
    L += ["", "Volume, severity and label reliability per category (agreement = audited labels that an independent "
          "model, not shown the original label, put in the same category; 95% Wilson interval):", "",
          table(pretty(cats), ["category", "events", "products", "pct_of_events", "class_i_pct", "agreement", "ci95"]),
          ""]

    L += ["## Findings", ""]
    for f in findings:
        checks = f["checks"] or {}
        L += [f"### Finding {f['finding_no']}: {f['title']}", "",
              f"**Number:** {f['headline_value']} ({f['headline_unit']}) - {CATEGORIES[f['headline_label']][0]}", "",
              f"{f['summary']}", "",
              f"**Review: {f['verdict']}.** {f['review_reason']}"
              + (f" Adjusted value: **{f['adjusted_value']}**." if f["adjusted_value"] is not None else ""), "",
              f"Same metric counted per product instead of per event (context only): "
              f"{checks.get('product_level_value', 'n/a')}.", "",
              "Query:", "", "```sql", f["query"], "```", "",
              table(pretty(f["result"]), result_columns(f), limit=10), ""]

    L += ["## Recall mix by year (% of that year's recall events)", "",
          table(mix_table, ["category"] + [str(y) for y in years]), ""]

    L += ["## How good are the LLM's categories?", "",
          f"{len(pairs)} labels were re-classified blind by `{audit_model}` (a different model from the classifier). "
          f"Per category, up to 20 reason texts were drawn with probability proportional to the number of recall "
          f"events using them, so the audit weighs labels by how much they move the findings.", "",
          f"- Agreement: **{agreed_all}/{len(pairs)} ({100 * agreed_all / max(len(pairs), 1):.1f}%)**, "
          f"95% interval {100 * low_all:.0f}-{100 * high_all:.0f}%",
          f"- Cohen's kappa (agreement beyond chance): **{kappa:.2f}**" if kappa is not None
          else "- Cohen's kappa: n/a",
          "- Per-category agreement is in the table above; findings whose category's interval reaches below 60% "
          "are marked ADJUSTED by the reviewer.", ""]
    if disagreements:
        L += ["Disagreements, most-used texts first:", "",
              table(disagreements, ["reason_text", "assigned", "judged", "events_using", "judge_note"]), ""]

    L += ["## Limitations", "", LIMITATIONS, ""]
    L += ["## Run log", "", table(steps, ["agent", "attempt", "status", "rows_written", "seconds"]), ""]
    return "\n".join(L)


def write(run_id: int) -> Path:
    """Write REPORT.md for one run and return its path."""
    OUT.write_text(render(run_id), encoding="utf-8")
    return OUT


if __name__ == "__main__":
    rid = int(sys.argv[1]) if len(sys.argv) > 1 else latest_succeeded_run()
    print(f"wrote {write(rid)}")
