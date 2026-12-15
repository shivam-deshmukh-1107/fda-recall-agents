"""CLASSIFIER: clean.recalls -> classified.reason_labels (Gemini on Vertex AI).

Unit of work is the distinct reason text (reason_hash), not the recall: many products share
the same wording, so each distinct text is labelled once and every recall inherits it.
Labels are stored per run. A text already labelled in an earlier run with the same model and
PROMPT_VERSION is copied forward (bump PROMPT_VERSION after changing the categories to force
re-labelling). Only unlabelled hashes are sent, so a crashed run resumes where it stopped. Batches go to
Gemini with a fixed JSON schema (category is an enum) at temperature 0; every batch is
committed as it returns. Any items the model skips are retried in a second pass.

Category design: root causes a quality/regulatory reader would act on differently, and that
are distinguishable from the short FDA reason text. A specific defect wins over a generic
"CGMP deviations" mention; CGMP_PROCESS is for recalls where the process failure IS the reason.
"""
import logging
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Literal

from pydantic import BaseModel, Field

from core.db import connect
from core.llm import MODEL, generate_json

log = logging.getLogger(__name__)

PROMPT_VERSION = "v1"
BATCH_SIZE = 40
WORKERS = 4
MAX_UNLABELLED_SHARE = 0.01   # fail the step if more than 1% of distinct reasons stay unlabelled

# name -> (short label for reports, definition given to the model)
CATEGORIES = {
    "STERILITY_MICROBIAL": ("Sterility / microbial contamination",
        "Lack of sterility assurance, non-sterility, microbial or fungal contamination, failed "
        "microbial limits or endotoxin tests, sterile products made under non-sterile conditions."),
    "CHEMICAL_CONTAMINATION": ("Chemical impurity / contamination",
        "Impurities or degradants above limits, carcinogenic impurities (e.g. NDMA/nitrosamines, "
        "benzene), toxic chemicals (e.g. methanol), cross-contamination with another drug or substance."),
    "POTENCY_DISSOLUTION": ("Potency / dissolution failure",
        "Subpotent or superpotent product, failed assay, failed dissolution, failed content or dose uniformity."),
    "SPECIFICATION_STABILITY": ("Other out-of-specification / stability",
        "Failed stability or other specifications not covered above: pH, viscosity, appearance, "
        "discoloration, preservative content, moisture, odor, unspecified OOS results."),
    "FOREIGN_PARTICULATE": ("Foreign matter / particulates",
        "Visible or subvisible particulate matter, glass, metal, fibers, or other foreign material in the product."),
    "CGMP_PROCESS": ("CGMP / process & storage failures",
        "Generic CGMP deviations, inadequate process or equipment controls, data integrity, or storage "
        "and distribution failures (e.g. temperature excursions) with no more specific defect named."),
    "LABELING_MIXUP": ("Labeling error / product mix-up",
        "Wrong, missing or misleading labeling or strength, wrong expiry/NDC on label, missing warnings, "
        "wrong product or foreign tablets/capsules in the package."),
    "PACKAGING_CONTAINER": ("Packaging / container / device defect",
        "Defective container or closure, leaks, broken seals, child-resistant packaging failures, "
        "malfunctioning delivery device or component (pump, inhaler, syringe)."),
    "UNAPPROVED_UNDECLARED": ("Unapproved drug / undeclared ingredient",
        "Marketed without an approved application, unapproved new drug, or contains an undeclared "
        "active ingredient (e.g. sildenafil in a supplement)."),
    "OTHER": ("Other / insufficient information",
        "None of the above apply, or the text does not state a reason."),
}
Category = Literal[tuple(CATEGORIES)]  # type: ignore[valid-type]


class Label(BaseModel):
    """One classifier answer, as Gemini must return it (category is an enum)."""
    id: int
    category: Category
    confidence: float = Field(ge=0, le=1)
    rationale: str


def category_guide() -> str:
    """The category list with definitions, as shown to both the classifier and the auditor."""
    return "\n".join(f"- {name}: {definition}" for name, (_, definition) in CATEGORIES.items())


def build_prompt(texts: list[str]) -> str:
    """The classification prompt for one batch of reason texts, numbered from 0."""
    items = "\n".join(f"{i}. {t[:600]}" for i, t in enumerate(texts))
    return (
        "You classify FDA drug recall reasons into ONE root-cause category.\n"
        f"Categories:\n{category_guide()}\n\n"
        "Rules: pick the single most specific root cause; a named defect beats a generic CGMP mention; "
        "if several defects are named, pick the one most directly creating patient risk. "
        "confidence is your probability (0-1) that the category is right. rationale: at most 15 words.\n"
        "Return one object per item, with id equal to the item number.\n\n"
        f"Items:\n{items}"
    )


def classify_batch(texts: list[str]) -> dict[int, Label]:
    """Label one batch; returns {item index: label}. Items the model skipped are simply missing."""
    labels = generate_json(build_prompt(texts), list[Label])
    return {label.id: label for label in labels if 0 <= label.id < len(texts)}


def _pending(conn, run_id: int) -> list[tuple[str, str]]:
    return conn.execute(
        """SELECT DISTINCT ON (r.reason_hash) r.reason_hash, r.reason_for_recall
           FROM clean.recalls r
           LEFT JOIN classified.reason_labels l
                  ON l.pipeline_run_id = r.pipeline_run_id AND l.reason_hash = r.reason_hash
           WHERE r.pipeline_run_id = %s AND l.reason_hash IS NULL
           ORDER BY r.reason_hash""", (run_id,)
    ).fetchall()


def _carry_forward(conn, run_id: int) -> int:
    """Copy labels from the latest earlier run for texts labelled with the same model and prompt."""
    with conn.transaction():
        cur = conn.execute(
            """INSERT INTO classified.reason_labels
                   (pipeline_run_id, reason_hash, reason_text, category, confidence, rationale, model,
                    prompt_version, reused_from_run)
               SELECT DISTINCT ON (l.reason_hash) %(run)s, l.reason_hash, l.reason_text, l.category, l.confidence,
                      l.rationale, l.model, l.prompt_version, coalesce(l.reused_from_run, l.pipeline_run_id)
               FROM classified.reason_labels l
               WHERE l.pipeline_run_id < %(run)s AND l.model = %(model)s AND l.prompt_version = %(prompt)s
                 AND l.reason_hash IN (SELECT reason_hash FROM clean.recalls WHERE pipeline_run_id = %(run)s)
               ORDER BY l.reason_hash, l.pipeline_run_id DESC
               ON CONFLICT (pipeline_run_id, reason_hash) DO NOTHING""",
            {"run": run_id, "model": MODEL, "prompt": PROMPT_VERSION},
        )
    return cur.rowcount


def _label_pass(conn, pending, pipeline_run_id: int) -> int:
    batches = [pending[i:i + BATCH_SIZE] for i in range(0, len(pending), BATCH_SIZE)]
    written = 0
    with ThreadPoolExecutor(WORKERS) as pool:
        futures = {pool.submit(classify_batch, [t for _, t in b]): b for b in batches}
        for n, fut in enumerate(as_completed(futures), 1):
            batch = futures[fut]
            try:
                labels = fut.result()
            except Exception:
                log.exception("batch failed after retries; its %s items stay pending", len(batch))
                continue
            rows = [
                (pipeline_run_id, h, t, labels[i].category, labels[i].confidence, labels[i].rationale[:300],
                 MODEL, PROMPT_VERSION)
                for i, (h, t) in enumerate(batch) if i in labels
            ]
            with conn.transaction():
                conn.cursor().executemany(
                    """INSERT INTO classified.reason_labels
                       (pipeline_run_id, reason_hash, reason_text, category, confidence, rationale,
                        model, prompt_version)
                       VALUES (%s, %s, %s, %s, %s, %s, %s, %s) ON CONFLICT (pipeline_run_id, reason_hash) DO NOTHING""",
                    rows,
                )
            written += len(rows)
            log.info("batch %s/%s: %s/%s labelled", n, len(batches), len(rows), len(batch))
    return written


def run(pipeline_run_id: int) -> int:
    """Label every distinct reason text in this run; returns labels written (reused + new)."""
    with connect(autocommit=True) as conn:
        total = conn.execute("SELECT count(DISTINCT reason_hash) FROM clean.recalls WHERE pipeline_run_id = %s",
                             (pipeline_run_id,)).fetchone()[0]
        if not total:
            raise RuntimeError(f"clean.recalls has no rows for run {pipeline_run_id}; run the cleaner first")
        written = _carry_forward(conn, pipeline_run_id)
        log.info("reused %s labels from earlier runs (same model %s, prompt %s)", written, MODEL, PROMPT_VERSION)
        for pass_no in (1, 2):
            pending = _pending(conn, pipeline_run_id)
            log.info("pass %s: %s of %s distinct reasons need a label", pass_no, len(pending), total)
            if not pending:
                break
            written += _label_pass(conn, pending, pipeline_run_id)
        left = len(_pending(conn, pipeline_run_id))
    if left / total > MAX_UNLABELLED_SHARE:
        raise RuntimeError(f"{left} of {total} distinct reasons still unlabelled; re-run to resume")
    if left:
        log.warning("%s distinct reasons left unlabelled (within tolerance)", left)
    return written
