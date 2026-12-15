"""CLEANER: raw.drug_enforcement -> clean.recalls (+ clean.rejected_recalls).

What "clean" means here, and why (each rule serves the research question):
  1. One row per recall_number. It is the openFDA product-level key; duplicates would double count.
  2. classification must be exactly Class I/II/III. Severity is half the question, so a row
     without a valid class cannot be used; it is rejected, not guessed. severity_rank 1..3 is
     added so "most serious" sorts numerically.
  3. report_date must parse (YYYYMMDD) and fall in 2020-2025. It is the time axis for trends;
     report_year is derived once here so every query uses the same year definition.
  4. reason_for_recall must be non-empty. It is the classifier's only input. Whitespace is
     collapsed (the API text has line breaks and double spaces), wording is kept verbatim.
  5. event_id must be present. Several products often share one recall event; the reviewer
     uses it to check that findings are not driven by one large multi-product event.
  6. reason_hash = md5 of the lower-cased reason. Identical reasons are classified once, which
     cuts LLM calls and guarantees identical text always gets the identical label.
  7. Optional text fields: trimmed, and placeholder values ("", "N/A") become NULL.
     recall_initiation_date is parsed but an invalid one only becomes NULL (not needed for the question).
Rejected rows are kept in clean.rejected_recalls with the reason, so data loss is visible.
This run's slice is replaced in one transaction, so a failure never leaves it half written
and other runs' snapshots are never touched.
"""
import hashlib
import logging
import re
from collections import Counter
from datetime import date, datetime

from core.db import connect

log = logging.getLogger(__name__)

PERIOD = (date(2020, 1, 1), date(2025, 12, 31))
CLASSES = {"CLASS I": ("Class I", 1), "CLASS II": ("Class II", 2), "CLASS III": ("Class III", 3)}
COLUMNS = (
    "recall_number", "event_id", "classification", "severity_rank", "status", "report_date", "report_year",
    "recall_initiation_date", "recalling_firm", "product_description", "reason_for_recall", "reason_hash",
    "voluntary_mandated", "state", "country", "distribution_pattern",
)


def _text(value) -> str | None:
    if value is None:
        return None
    value = re.sub(r"\s+", " ", str(value)).strip()
    return None if value.upper() in ("", "N/A", "NA", "NONE") else value


def _date(value) -> date | None:
    try:
        return datetime.strptime(str(value).strip(), "%Y%m%d").date()
    except (TypeError, ValueError):
        return None


def clean_record(rec: dict) -> tuple[dict | None, str | None]:
    """Return (clean row, None) or (None, reject reason). Pure function: no I/O."""
    cls = CLASSES.get((_text(rec.get("classification")) or "").upper())
    if cls is None:
        return None, "invalid classification"
    report_date = _date(rec.get("report_date"))
    if report_date is None:
        return None, "unparseable report_date"
    if not PERIOD[0] <= report_date <= PERIOD[1]:
        return None, "report_date outside 2020-2025"
    reason = _text(rec.get("reason_for_recall"))
    if reason is None:
        return None, "missing reason_for_recall"
    event_id = _text(rec.get("event_id"))
    if event_id is None:
        return None, "missing event_id"
    return {
        "recall_number": rec["recall_number"].strip(),
        "event_id": event_id,
        "classification": cls[0],
        "severity_rank": cls[1],
        "status": _text(rec.get("status")),
        "report_date": report_date,
        "report_year": report_date.year,
        "recall_initiation_date": _date(rec.get("recall_initiation_date")),
        "recalling_firm": _text(rec.get("recalling_firm")),
        "product_description": _text(rec.get("product_description")),
        "reason_for_recall": reason,
        "reason_hash": hashlib.md5(reason.lower().encode()).hexdigest(),
        "voluntary_mandated": _text(rec.get("voluntary_mandated")),
        "state": _text(rec.get("state")),
        "country": _text(rec.get("country")),
        "distribution_pattern": _text(rec.get("distribution_pattern")),
    }, None


def run(pipeline_run_id: int) -> int:
    """Rebuild this run's clean.recalls and clean.rejected_recalls from its raw records."""
    with connect(autocommit=True) as conn:
        raw = conn.execute("SELECT recall_number, payload FROM raw.drug_enforcement WHERE pipeline_run_id = %s",
                           (pipeline_run_id,)).fetchall()
        if not raw:
            raise RuntimeError(f"raw.drug_enforcement has no rows for run {pipeline_run_id}; run the collector first")
        clean, rejected = [], []
        for recall_number, payload in raw:
            row, why = clean_record(payload)
            if row:
                row["recall_number"] = recall_number  # keep the raw key exactly, for the foreign key
                clean.append(tuple(row[c] for c in COLUMNS) + (pipeline_run_id,))
            else:
                rejected.append((recall_number, why, pipeline_run_id))

        with conn.transaction():  # replace this run's slice only; other runs stay untouched
            conn.execute("DELETE FROM clean.recalls WHERE pipeline_run_id = %s", (pipeline_run_id,))
            conn.execute("DELETE FROM clean.rejected_recalls WHERE pipeline_run_id = %s", (pipeline_run_id,))
            cur = conn.cursor()
            cur.executemany(
                f"INSERT INTO clean.recalls ({', '.join(COLUMNS)}, pipeline_run_id)"
                f" VALUES ({', '.join(['%s'] * (len(COLUMNS) + 1))})",
                clean,
            )
            cur.executemany(
                "INSERT INTO clean.rejected_recalls (recall_number, reject_reason, pipeline_run_id)"
                " VALUES (%s, %s, %s)",
                rejected,
            )
    log.info("cleaned %s of %s raw records; rejected: %s", len(clean), len(raw), dict(Counter(r[1] for r in rejected)))
    return len(clean) + len(rejected)
