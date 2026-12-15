"""REVIEWER: checks classifier labels and analyst findings -> review.label_audits, review.finding_reviews.

1. Label audit. Per category, the 4 most-used reason texts plus 4 pseudo-random ones are
   re-labelled BLIND (the judge never sees the assigned label) by a different model
   (REVIEW_MODEL). Agreement rate per category = how far each category's counts can be trusted.
2. Finding checks, for each of the analyst's findings:
   a. Reproducibility: re-run the stored SQL read-only; the headline must come out identical.
   b. Robustness: recompute the same metric counting recall EVENTS instead of products, since
      one event can cover dozens of products and inflate a category.
   c. Label reliability of the headline category from step 1.
   Verdict: REJECTED if (a) fails or labels are unreliable (<60% agreement); ADJUSTED if the
   event-level result changes the leader, moves the number >5 pp, flips a trend's sign, or
   label agreement is only 60-80%; otherwise CONFIRMED. Every verdict carries its reason.
"""
import logging

from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from pydantic import BaseModel

from agents.analyst import FINDINGS
from agents.classifier import CATEGORIES, Category, category_guide
from db import connect
from llm import REVIEW_MODEL, generate_json

log = logging.getLogger(__name__)

JUDGE_BATCH = 20
MAX_PP_SHIFT = 5.0
REJECT_AGREEMENT, ADJUST_AGREEMENT, MIN_AUDITED = 0.6, 0.8, 4

SAMPLE_SQL = """\
WITH usage AS (SELECT reason_hash, count(*) AS n FROM clean.recalls GROUP BY reason_hash),
ranked AS (
  SELECT l.reason_hash, l.reason_text, l.category,
         row_number() OVER (PARTITION BY l.category ORDER BY u.n DESC, l.reason_hash) AS by_use,
         row_number() OVER (PARTITION BY l.category ORDER BY md5(l.reason_hash || %(seed)s)) AS by_chance
  FROM classified.reason_labels l JOIN usage u USING (reason_hash))
SELECT reason_hash, reason_text, category FROM ranked
WHERE (by_use <= 4 OR by_chance <= 4)
  AND reason_hash NOT IN (SELECT reason_hash FROM review.label_audits WHERE pipeline_run_id = %(run)s)
ORDER BY category, reason_hash"""

# Same metrics as the analyst's, counted by distinct event_id. Each returns (category, value), headline first.
EVENT_SQL = {
    "top_cause": """\
SELECT category,
       round(100.0 * count(DISTINCT event_id) / (SELECT count(DISTINCT event_id) FROM classified.recalls_labelled), 1) AS value
FROM classified.recalls_labelled GROUP BY category ORDER BY value DESC, category""",
    "severity": """\
WITH ev AS (SELECT category, event_id, bool_or(classification = 'Class I') AS class_i
            FROM classified.recalls_labelled GROUP BY category, event_id)
SELECT category, round(100.0 * count(*) FILTER (WHERE class_i) / count(*), 1) AS value
FROM ev GROUP BY category HAVING count(*) >= 15 ORDER BY value DESC, category""",
    "trend": """\
WITH ev AS (SELECT DISTINCT category, event_id,
                   CASE WHEN report_year IN (2020, 2021) THEN 'early' WHEN report_year IN (2024, 2025) THEN 'late' END AS period
            FROM classified.recalls_labelled),
c AS (SELECT category, count(*) FILTER (WHERE period = 'early') AS e, count(*) FILTER (WHERE period = 'late') AS l
      FROM ev GROUP BY category)
SELECT category, round(100.0 * l / sum(l) OVER () - 100.0 * e / sum(e) OVER (), 1) AS value
FROM c ORDER BY abs(100.0 * l / sum(l) OVER () - 100.0 * e / sum(e) OVER ()) DESC, category""",
}


class Judgment(BaseModel):
    id: int
    category: Category
    note: str


def judge(texts: list[str]) -> dict[int, Judgment]:
    items = "\n".join(f"{i}. {t[:600]}" for i, t in enumerate(texts))
    prompt = (
        "You are auditing a classification of FDA drug recall reasons. For each item choose the ONE "
        f"category that best describes the root cause.\nCategories:\n{category_guide()}\n\n"
        "Rules: a named defect beats a generic CGMP mention; if several defects are named, pick the one "
        "most directly creating patient risk. note: at most 12 words.\n"
        f"Return one object per item, id = item number.\n\nItems:\n{items}"
    )
    return {j.id: j for j in generate_json(prompt, list[Judgment], model=REVIEW_MODEL) if 0 <= j.id < len(texts)}


def audit_labels(conn, run_id: int) -> int:
    sample = conn.execute(SAMPLE_SQL, {"seed": str(run_id), "run": run_id}).fetchall()
    written = 0
    for i in range(0, len(sample), JUDGE_BATCH):
        batch = sample[i:i + JUDGE_BATCH]
        verdicts = judge([t for _, t, _ in batch])
        rows = [
            (run_id, h, assigned, verdicts[k].category, verdicts[k].category == assigned, verdicts[k].note[:300], REVIEW_MODEL)
            for k, (h, _, assigned) in enumerate(batch) if k in verdicts
        ]
        with conn.transaction():
            conn.cursor().executemany(
                """INSERT INTO review.label_audits (pipeline_run_id, reason_hash, assigned, judged, agrees, judge_note, model)
                   VALUES (%s, %s, %s, %s, %s, %s, %s) ON CONFLICT (pipeline_run_id, reason_hash) DO NOTHING""",
                rows,
            )
        written += len(rows)
        log.info("label audit: %s/%s judged", i + len(batch), len(sample))
    return written


def decide(topic: str, label: str, value: float, reproduced: tuple[str, float] | None,
           event_rows: list[tuple[str, float]], agree: float | None, audited: int) -> dict:
    """Pure verdict logic. Returns verdict, reason, adjusted_value and the checks it used."""
    pretty = CATEGORIES[label][0]
    event = dict(event_rows)
    event_value = event.get(label)
    checks = {"reproduced": reproduced, "event_level_top": event_rows[0] if event_rows else None,
              "event_level_value": event_value, "label_agreement": agree, "labels_audited": audited}
    rejects, adjusts, notes = [], [], []

    if reproduced is None or reproduced[0] != label or abs(reproduced[1] - value) > 0.05:
        rejects.append(f"re-running the stored query gives {reproduced}, not ({label}, {value})")
    else:
        notes.append(f"stored query reproduces {value}")

    if agree is not None and audited >= MIN_AUDITED:
        if agree < REJECT_AGREEMENT:
            rejects.append(f"an independent model agreed with only {agree:.0%} of {audited} audited {pretty} labels")
        elif agree < ADJUST_AGREEMENT:
            adjusts.append(f"only {agree:.0%} of {audited} audited {pretty} labels were confirmed, so treat the number as approximate")
        else:
            notes.append(f"{agree:.0%} of {audited} audited {pretty} labels confirmed")

    adjusted = None
    if event_value is None:
        adjusts.append(f"{pretty} is too small to measure when counted by recall event")
    elif event_rows[0][0] != label:
        adjusted = event_value
        adjusts.append(f"counted by recall event, {CATEGORIES[event_rows[0][0]][0]} leads ({event_rows[0][1]}) "
                       f"and {pretty} is {event_value}, so the ranking depends on multi-product events")
    elif abs(event_value - value) > MAX_PP_SHIFT or (topic == "trend" and event_value * value < 0):
        adjusted = event_value
        adjusts.append(f"counted by recall event the value is {event_value} instead of {value}")
    else:
        notes.append(f"holds when counted by recall event ({event_value})")

    verdict = "REJECTED" if rejects else "ADJUSTED" if adjusts else "CONFIRMED"
    reason = "; ".join(rejects + adjusts + notes)
    return {"verdict": verdict, "reason": reason[0].upper() + reason[1:] + ".", "adjusted_value": adjusted, "checks": checks}


def run(pipeline_run_id: int) -> int:
    with connect(autocommit=True) as conn:
        findings = conn.cursor(row_factory=dict_row).execute(
            "SELECT * FROM analysis.findings WHERE pipeline_run_id = %s ORDER BY finding_no", (pipeline_run_id,)
        ).fetchall()
        if len(findings) != len(FINDINGS):
            raise RuntimeError(f"expected {len(FINDINGS)} findings for run {pipeline_run_id}, found {len(findings)}")

        audited = audit_labels(conn, pipeline_run_id)
        agreement = {cat: (float(a), n) for cat, a, n in conn.execute(
            "SELECT assigned, avg(agrees::int), count(*) FROM review.label_audits"
            " WHERE pipeline_run_id = %s GROUP BY assigned", (pipeline_run_id,))}

        for f in findings:
            column = FINDINGS[f["topic"]][3]
            with conn.transaction():
                conn.execute("SET TRANSACTION READ ONLY")
                first = conn.cursor(row_factory=dict_row).execute(f["query"]).fetchone()
            reproduced = (first["category"], float(first[column])) if first else None
            event_rows = [(c, float(v)) for c, v in conn.execute(EVENT_SQL[f["topic"]])]
            agree, n = agreement.get(f["headline_label"], (None, 0))
            d = decide(f["topic"], f["headline_label"], float(f["headline_value"]), reproduced, event_rows, agree, n)
            conn.execute(
                """INSERT INTO review.finding_reviews (finding_id, verdict, reason, reproduced_value, adjusted_value, checks)
                   VALUES (%s, %s, %s, %s, %s, %s)
                   ON CONFLICT (finding_id) DO UPDATE SET verdict = EXCLUDED.verdict, reason = EXCLUDED.reason,
                       reproduced_value = EXCLUDED.reproduced_value, adjusted_value = EXCLUDED.adjusted_value,
                       checks = EXCLUDED.checks, created_at = now()""",
                (f["id"], d["verdict"], d["reason"], reproduced[1] if reproduced else None, d["adjusted_value"], Jsonb(d["checks"])),
            )
            log.info("finding %s: %s - %s", f["finding_no"], d["verdict"], d["reason"])
    return audited + len(findings)
