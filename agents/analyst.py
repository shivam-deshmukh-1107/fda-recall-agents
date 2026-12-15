"""ANALYST: classified.events_labelled -> analysis.findings (3 findings).

Unit of count is the recall EVENT, not the product. openFDA has one record per product, and a
single event (one firm, one problem) can cover up to ~200 products; counting products lets a
handful of large compounding-pharmacy recalls dominate every share. An event's category is the
one most of its products carry (only ~1% of events mix categories) and its class is its most
serious product's. The reviewer re-checks each finding with other counting choices.

Each finding = one SQL query (stored verbatim, with this run's id written in, so it re-runs
exactly), its full result, a headline number from the first row, and a plain-English summary
built from the same rows. Summaries are templated, not LLM-written, so every number is traceable.
"""
import logging
from decimal import Decimal
from typing import NamedTuple

from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from agents.classifier import CATEGORIES
from core.db import connect

log = logging.getLogger(__name__)

TOP_CAUSE_SQL = """\
SELECT category,
       count(*) AS events,
       sum(products) AS products,
       round(100.0 * count(*) / sum(count(*)) OVER (), 1) AS pct_of_events
FROM classified.events_labelled
WHERE pipeline_run_id = {run}
GROUP BY category
ORDER BY events DESC, category"""

SEVERITY_SQL = """\
SELECT category,
       count(*) AS events,
       count(*) FILTER (WHERE classification = 'Class I') AS class_i_events,
       round(100.0 * count(*) FILTER (WHERE classification = 'Class I') / count(*), 1) AS class_i_pct,
       round(100.0 * count(*) FILTER (WHERE classification = 'Class I')
             / (SELECT count(*) FROM classified.events_labelled
                WHERE pipeline_run_id = {run} AND classification = 'Class I'), 1) AS share_of_all_class_i
FROM classified.events_labelled
WHERE pipeline_run_id = {run}
GROUP BY category
HAVING count(*) >= 30          -- ignore categories too small for a stable rate
ORDER BY class_i_pct DESC, category"""

TREND_SQL = """\
WITH counts AS (
  SELECT category,
         count(*) FILTER (WHERE report_year IN (2020, 2021)) AS n_2020_21,
         count(*) FILTER (WHERE report_year IN (2024, 2025)) AS n_2024_25
  FROM classified.events_labelled
  WHERE pipeline_run_id = {run}
  GROUP BY category)
SELECT category, n_2020_21, n_2024_25,
       round(100.0 * n_2020_21 / sum(n_2020_21) OVER (), 1) AS pct_2020_21,
       round(100.0 * n_2024_25 / sum(n_2024_25) OVER (), 1) AS pct_2024_25,
       round(100.0 * n_2024_25 / sum(n_2024_25) OVER () - 100.0 * n_2020_21 / sum(n_2020_21) OVER (), 1)
         AS change_pp
FROM counts
ORDER BY abs(100.0 * n_2024_25 / sum(n_2024_25) OVER () - 100.0 * n_2020_21 / sum(n_2020_21) OVER ()) DESC,
         category"""

CLASS_I_BY_PERIOD_SQL = """\
SELECT round(100.0 * avg((classification = 'Class I')::int) FILTER (WHERE report_year IN (2020, 2021)), 1),
       round(100.0 * avg((classification = 'Class I')::int) FILTER (WHERE report_year IN (2024, 2025)), 1),
       round(100.0 * avg((classification = 'Class I')::int), 1)
FROM classified.events_labelled
WHERE pipeline_run_id = {run}"""

class FindingSpec(NamedTuple):
    """How one finding is computed. The reviewer and the reporting code read these too."""
    no: int
    title: str
    sql: str     # template with a {run} placeholder; the first row of its result is the headline
    column: str  # the result column holding the headline number
    unit: str


# One finding per part of the question: why (top_cause), how serious (severity), how it changed (trend).
FINDINGS = {
    "top_cause": FindingSpec(1, "Why drugs are recalled: the leading root cause", TOP_CAUSE_SQL,
                             "pct_of_events", "% of recall events"),
    "severity": FindingSpec(2, "Which reasons lead to the most serious (Class I) recalls", SEVERITY_SQL,
                            "class_i_pct", "% of the category's recall events that are Class I"),
    "trend": FindingSpec(3, "How the mix of reasons changed: 2020-21 vs 2024-25", TREND_SQL,
                         "change_pp", "percentage-point change in share of recall events"),
}


def sql_for(template: str, run_id: int) -> str:
    """Write the run id into a query template, so the stored SQL re-runs exactly as it ran."""
    return template.format(run=int(run_id))  # int() keeps the stored SQL injection-proof


def name(category: str) -> str:
    """Category label for use mid-sentence: lower-case first letter, except acronyms."""
    label = CATEGORIES[category][0]
    return label if label[:2].isupper() else label[0].lower() + label[1:]  # keep acronyms like CGMP


def _plain(rows: list[dict]) -> list[dict]:
    """Decimal -> float, so rows can be stored as JSON."""
    return [{k: float(v) if isinstance(v, Decimal) else v for k, v in r.items()} for r in rows]


def summarize(topic: str, rows: list[dict], class_i_early: float, class_i_late: float, class_i_all: float) -> str:
    """Plain-English summary built only from the query's own rows (plus the Class I shares)."""
    r = rows
    if topic == "top_cause":
        events, products = sum(x["events"] for x in r), sum(x["products"] for x in r)
        top3 = sum(x["pct_of_events"] for x in r[:3])
        return (
            f"Of {events:,} US drug recall events reported 2020-2025 (covering {products:,.0f} recalled products), "
            f"the most common root cause was {name(r[0]['category'])}: {r[0]['pct_of_events']}% of events "
            f"({r[0]['events']:,}). Next were {name(r[1]['category'])} ({r[1]['pct_of_events']}%) and "
            f"{name(r[2]['category'])} ({r[2]['pct_of_events']}%); "
            f"together the top three account for {top3:.1f}% of events."
        )
    if topic == "severity":
        biggest = max(r, key=lambda x: x["class_i_events"])
        return (
            f"Class I is the most serious recall class (use could cause serious harm or death). "
            f"{CATEGORIES[r[0]['category']][0]} recalls are the most likely to be Class I: {r[0]['class_i_pct']}% "
            f"of its {r[0]['events']:,} recall events, versus {class_i_all}% across all events. By volume, "
            f"{name(biggest['category'])} produces the most Class I events ({biggest['class_i_events']:,}, "
            f"{biggest['share_of_all_class_i']}% of all Class I events)."
        )
    t0, t1 = r[0], r[1]
    return (
        f"Comparing 2020-21 with 2024-25, the biggest shift was in {name(t0['category'])}, which went from "
        f"{t0['pct_2020_21']}% to {t0['pct_2024_25']}% of recall events ({t0['change_pp']:+.1f} percentage points). "
        f"Second was {name(t1['category'])} ({t1['pct_2020_21']}% -> {t1['pct_2024_25']}%, {t1['change_pp']:+.1f} pp). "
        f"Recall events went from {sum(x['n_2020_21'] for x in r):,} to {sum(x['n_2024_25'] for x in r):,}, "
        f"and the share that is Class I from {class_i_early}% to {class_i_late}%."
    )


def run(pipeline_run_id: int) -> int:
    """Compute the three findings for this run and store them; returns the number of findings written."""
    with connect() as conn:  # one transaction: all three findings or none
        if not conn.execute("SELECT count(*) FROM classified.events_labelled WHERE pipeline_run_id = %s",
                            (pipeline_run_id,)).fetchone()[0]:
            raise RuntimeError(f"no labelled recall events for run {pipeline_run_id}; run the classifier first")
        class_i = [float(v) for v in conn.execute(sql_for(CLASS_I_BY_PERIOD_SQL, pipeline_run_id)).fetchone()]
        cur = conn.cursor(row_factory=dict_row)
        for topic, spec in FINDINGS.items():
            sql = sql_for(spec.sql, pipeline_run_id)
            rows = _plain(cur.execute(sql).fetchall())
            if len(rows) < 3:
                raise RuntimeError(f"finding {spec.no}: query returned {len(rows)} rows, too few to summarize")
            summary = summarize(topic, rows, *class_i)
            conn.execute(
                """INSERT INTO analysis.findings (pipeline_run_id, finding_no, topic, title, headline_label,
                       headline_value, headline_unit, query, result, summary)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                   ON CONFLICT (pipeline_run_id, finding_no) DO UPDATE SET
                       headline_label = EXCLUDED.headline_label, headline_value = EXCLUDED.headline_value,
                       headline_unit = EXCLUDED.headline_unit, query = EXCLUDED.query,
                       result = EXCLUDED.result, summary = EXCLUDED.summary""",
                (pipeline_run_id, spec.no, topic, spec.title, rows[0]["category"], rows[0][spec.column],
                 spec.unit, sql, Jsonb(rows), summary),
            )
            log.info("finding %s: %s", spec.no, summary)
    return len(FINDINGS)
