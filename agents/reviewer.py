"""REVIEWER: checks classifier labels and analyst findings -> review.label_audits, review.finding_reviews.

1. Label audit. Per category, up to 20 reason texts are drawn with probability proportional to
   the number of recall events that use them (so the audit weighs labels by how much they move
   the findings), and re-labelled BLIND (the judge never sees the assigned label) by a different
   model (REVIEW_MODEL). Agreement per category comes with a Wilson 95% confidence interval;
   Cohen's kappa summarizes overall agreement beyond chance.
2. Finding checks, for each of the analyst's findings:
   a. Reproducibility: re-run the stored SQL read-only; the headline must come out identical.
   b. Robustness: recompute the metric counting each event under EVERY category its products
      carry, instead of its main category, to test the analyst's one-category-per-event choice.
   c. Label reliability of the headline category, from step 1.
   The product-level number is recorded too, as context only: it is known to be skewed by large
   multi-product events, which is why the analyst counts events.
   Verdict: REJECTED if (a) fails or audited agreement is below 60%; ADJUSTED if the robustness
   recount changes the leader, moves the number >5 pp, flips a trend's sign, or the agreement's
   95% interval reaches below 60%; otherwise CONFIRMED. Every verdict carries its reason.
"""
import logging
import math
from concurrent.futures import ThreadPoolExecutor

from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from pydantic import BaseModel

from agents.analyst import FINDINGS, sql_for
from agents.classifier import CATEGORIES, Category, category_guide
from core.db import connect
from core.llm import REVIEW_MODEL, generate_json

log = logging.getLogger(__name__)

AUDIT_PER_CATEGORY = 20
JUDGE_BATCH = 20
JUDGE_WORKERS = 4
MAX_PP_SHIFT = 5.0
MIN_AGREEMENT, MIN_AUDITED = 0.6, 10

# Weighted sample without replacement (Efraimidis-Spirakis): key = -ln(u) / weight, smallest keys win.
# u comes from md5(hash || run), so the sample is random but repeatable for a run.
SAMPLE_SQL = """\
WITH usage AS (
  SELECT reason_hash, count(DISTINCT event_id) AS events
  FROM clean.recalls WHERE pipeline_run_id = %(run)s GROUP BY reason_hash),
keyed AS (
  SELECT l.reason_hash, l.reason_text, l.category, u.events,
         -ln((('x' || substr(md5(l.reason_hash || %(seed)s), 1, 8))::bit(32)::bigint + 1) / 4294967297.0)
           / u.events AS k
  FROM classified.reason_labels l JOIN usage u USING (reason_hash)
  WHERE l.pipeline_run_id = %(run)s),
ranked AS (SELECT *, row_number() OVER (PARTITION BY category ORDER BY k, reason_hash) AS rn FROM keyed)
SELECT reason_hash, reason_text, category, events FROM ranked
WHERE rn <= %(per_category)s
  AND reason_hash NOT IN (SELECT reason_hash FROM review.label_audits WHERE pipeline_run_id = %(run)s)
ORDER BY category, rn"""

# Robustness recount: every category an event's products carry counts that event once.
# Each returns (category, value), headline first.
ALT_SQL = {
    "top_cause": """\
WITH ev AS (SELECT DISTINCT category, event_id FROM classified.recalls_labelled WHERE pipeline_run_id = {run})
SELECT category, round(100.0 * count(*) / (SELECT count(DISTINCT event_id) FROM ev), 1) AS value
FROM ev GROUP BY category ORDER BY value DESC, category""",
    "severity": """\
WITH ev AS (SELECT category, event_id, bool_or(classification = 'Class I') AS class_i
            FROM classified.recalls_labelled WHERE pipeline_run_id = {run} GROUP BY category, event_id)
SELECT category, round(100.0 * count(*) FILTER (WHERE class_i) / count(*), 1) AS value
FROM ev GROUP BY category HAVING count(*) >= 30 ORDER BY value DESC, category""",
    "trend": """\
WITH ev AS (SELECT DISTINCT category, event_id,
                   report_year IN (2020, 2021) AS early, report_year IN (2024, 2025) AS late
            FROM classified.recalls_labelled WHERE pipeline_run_id = {run}),
c AS (SELECT category, count(*) FILTER (WHERE early) AS e, count(*) FILTER (WHERE late) AS l FROM ev GROUP BY category)
SELECT category, round(100.0 * l / sum(l) OVER () - 100.0 * e / sum(e) OVER (), 1) AS value
FROM c ORDER BY abs(100.0 * l / sum(l) OVER () - 100.0 * e / sum(e) OVER ()) DESC, category""",
}

# Context only: the same metrics counted per recalled product. Each returns (category, value).
PRODUCT_SQL = {
    "top_cause": """\
SELECT category, round(100.0 * count(*) / sum(count(*)) OVER (), 1) AS value
FROM classified.recalls_labelled WHERE pipeline_run_id = {run} GROUP BY category ORDER BY value DESC, category""",
    "severity": """\
SELECT category, round(100.0 * count(*) FILTER (WHERE classification = 'Class I') / count(*), 1) AS value
FROM classified.recalls_labelled WHERE pipeline_run_id = {run} GROUP BY category HAVING count(*) >= 30
ORDER BY value DESC, category""",
    "trend": """\
WITH c AS (SELECT category, count(*) FILTER (WHERE report_year IN (2020, 2021)) AS e,
                  count(*) FILTER (WHERE report_year IN (2024, 2025)) AS l
           FROM classified.recalls_labelled WHERE pipeline_run_id = {run} GROUP BY category)
SELECT category, round(100.0 * l / sum(l) OVER () - 100.0 * e / sum(e) OVER (), 1) AS value
FROM c ORDER BY abs(100.0 * l / sum(l) OVER () - 100.0 * e / sum(e) OVER ()) DESC, category""",
}


class Judgment(BaseModel):
    """One auditor answer: the category the review model picked, with a short note."""
    id: int
    category: Category
    note: str


def wilson(k: int, n: int, z: float = 1.96) -> tuple[float, float]:
    """Wilson score interval for k successes in n trials."""
    if n == 0:
        return 0.0, 1.0
    p = k / n
    d = 1 + z * z / n
    centre = (p + z * z / (2 * n)) / d
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / d
    return max(0.0, centre - half), min(1.0, centre + half)


def cohen_kappa(pairs: list[tuple[str, str]]) -> float | None:
    """Agreement between two labellers beyond what chance would give (1 = perfect, 0 = chance)."""
    n = len(pairs)
    if not n:
        return None
    observed = sum(a == b for a, b in pairs) / n
    cats = {c for p in pairs for c in p}
    expected = sum((sum(a == c for a, _ in pairs) / n) * (sum(b == c for _, b in pairs) / n) for c in cats)
    return 1.0 if expected == 1 else (observed - expected) / (1 - expected)


def judge(texts: list[str]) -> dict[int, Judgment]:
    """Ask the review model for a category per text, without showing it the classifier's label."""
    items = "\n".join(f"{i}. {t[:600]}" for i, t in enumerate(texts))
    prompt = (
        "You are auditing a classification of FDA drug recall reasons. For each item choose the ONE "
        f"category that best describes the root cause.\nCategories:\n{category_guide()}\n\n"
        "Rules: a named defect beats a generic CGMP mention; if several defects are named, pick the one "
        "most directly creating patient risk. note: at most 12 words.\n"
        f"Return one object per item, id = item number.\n\nItems:\n{items}"
    )
    judgments = generate_json(prompt, list[Judgment], model=REVIEW_MODEL)
    return {j.id: j for j in judgments if 0 <= j.id < len(texts)}


def audit_labels(conn, run_id: int) -> int:
    """Judge this run's label sample in parallel batches; each batch is committed as it returns.

    Texts already audited in this run are left out of the sample, so a resumed reviewer picks up
    where it stopped. Returns the number of audit rows written.
    """
    params = {"seed": str(run_id), "run": run_id, "per_category": AUDIT_PER_CATEGORY}
    sample = conn.execute(SAMPLE_SQL, params).fetchall()  # rows: (reason_hash, text, assigned, events)
    batches = [sample[i:i + JUDGE_BATCH] for i in range(0, len(sample), JUDGE_BATCH)]
    written = 0
    with ThreadPoolExecutor(JUDGE_WORKERS) as pool:
        results = pool.map(lambda b: judge([text for _, text, _, _ in b]), batches)
        for n, (batch, verdicts) in enumerate(zip(batches, results, strict=True), 1):
            rows = [
                (run_id, h, assigned, verdicts[k].category, verdicts[k].category == assigned,
                 verdicts[k].note[:300], REVIEW_MODEL, events)
                for k, (h, _, assigned, events) in enumerate(batch) if k in verdicts
            ]
            with conn.transaction():
                conn.cursor().executemany(
                    """INSERT INTO review.label_audits
                       (pipeline_run_id, reason_hash, assigned, judged, agrees, judge_note, model, events_using)
                       VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                       ON CONFLICT (pipeline_run_id, reason_hash) DO NOTHING""",
                    rows,
                )
            written += len(rows)
            log.info("label audit: batch %s/%s, %s/%s judged", n, len(batches), len(rows), len(batch))
    return written


def decide(topic: str, label: str, value: float, reproduced: tuple[str, float] | None,
           alt_rows: list[tuple[str, float]], agreed: int, audited: int) -> dict:
    """Pure verdict logic. Returns verdict, reason, adjusted_value and the checks it used."""
    pretty = CATEGORIES[label][0]
    alt_value = dict(alt_rows).get(label)
    low, high = wilson(agreed, audited)
    checks = {"reproduced": reproduced, "alt_top": alt_rows[0] if alt_rows else None, "alt_value": alt_value,
              "labels_agreed": agreed, "labels_audited": audited,
              "label_agreement": agreed / audited if audited else None, "agreement_ci95": [low, high]}
    rejects, adjusts, notes = [], [], []

    if reproduced is None or reproduced[0] != label or abs(reproduced[1] - value) > 0.05:
        rejects.append(f"re-running the stored query gives {reproduced}, not ({label}, {value})")
    else:
        notes.append(f"stored query reproduces {value}")

    if audited >= MIN_AUDITED:
        ci = f"{agreed} of {audited} audited {pretty} labels confirmed (95% CI {low:.0%}-{high:.0%})"
        if agreed / audited < MIN_AGREEMENT:
            rejects.append(f"only {ci}, so the category's counts are unreliable")
        elif low < MIN_AGREEMENT:
            adjusts.append(f"{ci}; the true agreement could be below {MIN_AGREEMENT:.0%}, "
                           "so treat the number as approximate")
        else:
            notes.append(ci)
    else:
        notes.append(f"only {audited} {pretty} labels audited, too few to judge")

    adjusted = None
    alt_desc = "counting each event under every category its products carry"
    if alt_value is None:
        adjusts.append(f"{pretty} is too small to measure when {alt_desc}")
    elif alt_rows[0][0] != label:
        adjusted = alt_value
        adjusts.append(f"{alt_desc}, {CATEGORIES[alt_rows[0][0]][0]} leads ({alt_rows[0][1]}) and {pretty} is "
                       f"{alt_value}, so the ranking depends on how mixed events are counted")
    elif abs(alt_value - value) > MAX_PP_SHIFT or (topic == "trend" and alt_value * value < 0):
        adjusted = alt_value
        adjusts.append(f"{alt_desc} the value is {alt_value} instead of {value}")
    else:
        notes.append(f"holds when {alt_desc} ({alt_value})")

    verdict = "REJECTED" if rejects else "ADJUSTED" if adjusts else "CONFIRMED"
    reason = "; ".join(rejects + adjusts + notes)
    reason = reason[0].upper() + reason[1:] + "."
    return {"verdict": verdict, "reason": reason, "adjusted_value": adjusted, "checks": checks}


def run(pipeline_run_id: int) -> int:
    """Audit labels, then review each finding; returns audit rows plus reviews written."""
    with connect(autocommit=True) as conn:
        findings = conn.cursor(row_factory=dict_row).execute(
            "SELECT * FROM analysis.findings WHERE pipeline_run_id = %s ORDER BY finding_no", (pipeline_run_id,)
        ).fetchall()
        if len(findings) != len(FINDINGS):
            raise RuntimeError(f"expected {len(FINDINGS)} findings for run {pipeline_run_id}, found {len(findings)}")

        audited = audit_labels(conn, pipeline_run_id)
        agreement = {cat: (int(k), int(n)) for cat, k, n in conn.execute(
            "SELECT assigned, count(*) FILTER (WHERE agrees), count(*) FROM review.label_audits"
            " WHERE pipeline_run_id = %s GROUP BY assigned", (pipeline_run_id,))}
        pairs = conn.execute("SELECT assigned, judged FROM review.label_audits WHERE pipeline_run_id = %s",
                             (pipeline_run_id,)).fetchall()
        log.info("label audit: %s labels, kappa %.2f", len(pairs), cohen_kappa(pairs) or 0)

        for f in findings:
            topic, column = f["topic"], FINDINGS[f["topic"]].column
            with conn.transaction():
                conn.execute("SET TRANSACTION READ ONLY")
                first = conn.cursor(row_factory=dict_row).execute(f["query"]).fetchone()
            reproduced = (first["category"], float(first[column])) if first else None
            alt_rows = [(c, float(v)) for c, v in conn.execute(sql_for(ALT_SQL[topic], pipeline_run_id))]
            product = dict((c, float(v)) for c, v in conn.execute(sql_for(PRODUCT_SQL[topic], pipeline_run_id)))
            k, n = agreement.get(f["headline_label"], (0, 0))
            d = decide(topic, f["headline_label"], float(f["headline_value"]), reproduced, alt_rows, k, n)
            d["checks"]["product_level_value"] = product.get(f["headline_label"])  # context only
            conn.execute(
                """INSERT INTO review.finding_reviews
                       (finding_id, verdict, reason, reproduced_value, adjusted_value, checks)
                   VALUES (%s, %s, %s, %s, %s, %s)
                   ON CONFLICT (finding_id) DO UPDATE SET verdict = EXCLUDED.verdict, reason = EXCLUDED.reason,
                       reproduced_value = EXCLUDED.reproduced_value, adjusted_value = EXCLUDED.adjusted_value,
                       checks = EXCLUDED.checks, created_at = now()""",
                (f["id"], d["verdict"], d["reason"], reproduced[1] if reproduced else None,
                 d["adjusted_value"], Jsonb(d["checks"])),
            )
            log.info("finding %s: %s - %s", f["finding_no"], d["verdict"], d["reason"])
    return audited + len(findings)
