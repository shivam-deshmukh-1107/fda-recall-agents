"""Render REPORT.md for one pipeline run, purely from what the agents wrote to Postgres.

Usage: python report.py [RUN_ID]   (default: latest succeeded run)
"""
import sys
from pathlib import Path

from psycopg.rows import dict_row

from agents.analyst import FINDINGS
from agents.classifier import CATEGORIES
from db import connect

OUT = Path(__file__).parent / "REPORT.md"

LIMITATIONS = """\
- **Unit of count.** openFDA has one record per recalled *product*; one recall event can cover many
  products. Findings count products; the reviewer re-checks every finding by event and adjusts it if that changes the answer.
- **Labels come from an LLM.** Categories are assigned by Gemini from the short FDA reason text. The
  reviewer's blind audit by a second model gives the per-category agreement shown above; counts for
  categories with lower agreement are approximate.
- **Report date, not event date.** Years are the date FDA published the record (`report_date`), which
  can trail the start of the recall by weeks or months.
- **Coverage.** openFDA enforcement reports cover recalls FDA classified; they are not a complete
  census of every quality problem, and the data is published "as is" (see openFDA disclaimer).
- **Two-year windows.** The trend compares 2020-21 with 2024-25 to damp single-year noise; it is a
  shift in *mix* (shares), not a statement about the absolute number of quality failures."""


def table(rows: list[dict], cols: list[str], limit: int | None = None) -> str:
    rows = rows[:limit] if limit else rows
    out = ["| " + " | ".join(cols) + " |", "|" + "---|" * len(cols)]
    for r in rows:
        out.append("| " + " | ".join("" if r.get(c) is None else str(r.get(c)) for c in cols) + " |")
    return "\n".join(out)


def pretty(rows: list[dict]) -> list[dict]:
    return [{**r, "category": CATEGORIES.get(r.get("category"), (r.get("category"),))[0]} for r in rows]


def render(run_id: int) -> str:
    with connect() as conn:
        q = conn.cursor(row_factory=dict_row)
        run = q.execute("SELECT * FROM ops.pipeline_runs WHERE id = %s", (run_id,)).fetchone()
        if run is None:
            raise SystemExit(f"no pipeline run {run_id}")
        steps = q.execute(
            """SELECT agent, attempt, status, rows_written, round(extract(epoch FROM finished_at - started_at)) AS seconds
               FROM ops.agent_runs WHERE pipeline_run_id = %s ORDER BY id""", (run_id,)).fetchall()
        counts = q.execute(
            """SELECT (SELECT count(*) FROM raw.drug_enforcement) AS raw,
                      (SELECT count(*) FROM clean.recalls) AS clean,
                      (SELECT count(*) FROM clean.rejected_recalls) AS rejected,
                      (SELECT count(DISTINCT event_id) FROM clean.recalls) AS events,
                      (SELECT count(DISTINCT reason_hash) FROM clean.recalls) AS distinct_reasons,
                      (SELECT count(*) FROM classified.reason_labels) AS labelled,
                      (SELECT string_agg(DISTINCT model, ', ') FROM classified.reason_labels) AS model""").fetchone()
        rejects = q.execute(
            "SELECT reject_reason, count(*) AS records FROM clean.rejected_recalls GROUP BY 1 ORDER BY 2 DESC").fetchall()
        per_year = q.execute(
            """SELECT report_year AS year, count(*) AS recalls,
                      count(*) FILTER (WHERE classification = 'Class I') AS class_i,
                      round(100.0 * count(*) FILTER (WHERE classification = 'Class I') / count(*), 1) AS class_i_pct
               FROM clean.recalls GROUP BY 1 ORDER BY 1""").fetchall()
        cats = q.execute(
            """SELECT v.category, count(*) AS recalls,
                      round(100.0 * count(*) / sum(count(*)) OVER (), 1) AS pct,
                      round(100.0 * avg((v.classification = 'Class I')::int), 1) AS class_i_pct,
                      a.agreement, a.audited
               FROM classified.recalls_labelled v
               LEFT JOIN (SELECT assigned, round(100.0 * avg(agrees::int)) AS agreement, count(*) AS audited
                          FROM review.label_audits WHERE pipeline_run_id = %s GROUP BY 1) a ON a.assigned = v.category
               GROUP BY v.category, a.agreement, a.audited ORDER BY recalls DESC""", (run_id,)).fetchall()
        mix_rows = q.execute(
            """SELECT category, report_year, round(100.0 * count(*) / sum(count(*)) OVER (PARTITION BY report_year), 1) AS pct
               FROM classified.recalls_labelled GROUP BY 1, 2""").fetchall()
        findings = q.execute(
            """SELECT f.*, r.verdict, r.reason AS review_reason, r.adjusted_value
               FROM analysis.findings f LEFT JOIN review.finding_reviews r ON r.finding_id = f.id
               WHERE f.pipeline_run_id = %s ORDER BY f.finding_no""", (run_id,)).fetchall()
        audit = q.execute(
            """SELECT count(*) AS n, round(100.0 * avg(agrees::int), 1) AS pct, max(model) AS model
               FROM review.label_audits WHERE pipeline_run_id = %s""", (run_id,)).fetchone()
        disagreements = q.execute(
            """SELECT left(l.reason_text, 110) AS reason_text, a.assigned, a.judged, a.judge_note
               FROM review.label_audits a JOIN classified.reason_labels l USING (reason_hash)
               WHERE a.pipeline_run_id = %s AND NOT a.agrees ORDER BY a.assigned LIMIT 12""", (run_id,)).fetchall()

    years = sorted({r["report_year"] for r in mix_rows})
    mix = {}
    for r in mix_rows:
        mix.setdefault(r["category"], {"category": r["category"]})[str(r["report_year"])] = r["pct"]
    mix_table = pretty(sorted(mix.values(), key=lambda m: -(m.get(str(years[0])) or 0)))

    L = [f"# Why US drugs are recalled, which reasons are most serious, and how that changed (2020-2025)", ""]
    L += [f"Pipeline run **{run_id}** ({run['status']}, finished {str(run['finished_at'] or 'n/a')[:16]} UTC). "
          f"Source: openFDA drug enforcement API. Generated by `report.py` from Postgres; every number "
          f"below comes from a stored query.", ""]
    L += ["## Answer in brief", ""]
    for f in findings:
        L.append(f"{f['finding_no']}. **{f['title']}** - {f['summary']}  ")
        L.append(f"   *Reviewer: {f['verdict']}.* {f['review_reason']}")
    L += [""]

    L += ["## Data", "",
          f"- Raw records collected (report_date 2020-2025): **{counts['raw']:,}**",
          f"- Clean, analysis-ready recalls: **{counts['clean']:,}** in **{counts['events']:,}** recall events",
          f"- Rejected by the cleaner: **{counts['rejected']:,}**"
          + ("".join(f"; {r['reject_reason']}: {r['records']}" for r in rejects) if rejects else ""),
          f"- Distinct reason texts: **{counts['distinct_reasons']:,}**, labelled: **{counts['labelled']:,}** "
          f"(model: {counts['model']})", "",
          table(per_year, ["year", "recalls", "class_i", "class_i_pct"]), ""]

    L += ["## Root-cause categories", "",
          "Designed for this question: each is a distinct, actionable failure type that can be told apart from "
          "the FDA reason text. A specific defect beats a generic \"CGMP deviations\" mention.", "",
          "| category | definition |", "|---|---|"]
    L += [f"| {label} | {definition} |" for label, definition in CATEGORIES.values()]
    L += ["", "Volume, severity and label reliability per category (agreement = share of audited labels an "
          "independent model assigned the same category, blind):", "",
          table(pretty(cats), ["category", "recalls", "pct", "class_i_pct", "agreement", "audited"]), ""]

    L += ["## Findings", ""]
    for f in findings:
        L += [f"### Finding {f['finding_no']}: {f['title']}", "",
              f"**Number:** {f['headline_value']} ({f['headline_unit']}) - {CATEGORIES[f['headline_label']][0]}", "",
              f"{f['summary']}", "",
              f"**Review: {f['verdict']}.** {f['review_reason']}"
              + (f" Adjusted value: **{f['adjusted_value']}**." if f["adjusted_value"] is not None else ""), "",
              "Query:", "", "```sql", f["query"], "```", "",
              # jsonb does not keep key order: put category first, then the headline column
              table(pretty(f["result"]), ["category"] + sorted(set(f["result"][0]) - {"category"},
                                                               key=lambda k: k != FINDINGS[f["topic"]][3]), limit=10), ""]

    L += ["## Recall mix by year (% of that year's recalls)", "",
          table(mix_table, ["category"] + [str(y) for y in years]), ""]

    L += ["## Label audit", "",
          f"{audit['n']} labels re-classified blind by `{audit['model']}`; agreement **{audit['pct']}%**. "
          "Sample: per category, the 4 most-used reason texts plus 4 pseudo-random ones.", ""]
    if disagreements:
        L += ["Disagreements (first 12):", "", table(disagreements, ["reason_text", "assigned", "judged", "judge_note"]), ""]

    L += ["## Limitations", "", LIMITATIONS, ""]
    L += ["## Run log", "", table(steps, ["agent", "attempt", "status", "rows_written", "seconds"]), ""]
    return "\n".join(L)


def write(run_id: int) -> Path:
    OUT.write_text(render(run_id), encoding="utf-8")
    return OUT


if __name__ == "__main__":
    if len(sys.argv) > 1:
        rid = int(sys.argv[1])
    else:
        with connect() as c:
            row = c.execute("SELECT max(id) FROM ops.pipeline_runs WHERE status = 'succeeded'").fetchone()
        if not row or row[0] is None:
            raise SystemExit("no succeeded run yet")
        rid = row[0]
    print(f"wrote {write(rid)}")
