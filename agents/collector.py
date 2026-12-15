"""COLLECTOR: openFDA drug enforcement API (report_date 2020-2025) -> raw.drug_enforcement.

Stores each record exactly as received (JSONB). Pages with limit/skip, one query per year,
throttled below the keyless 240 requests/minute limit. Transient HTTP errors are retried
with exponential backoff. Each finished year is checkpointed in ops.collector_progress, so
resuming a failed run does not re-download years it already has.
"""
import logging
import time

import requests
from psycopg.types.json import Jsonb
from tenacity import before_sleep_log, retry, retry_if_exception, stop_after_attempt, wait_exponential

from core.db import connect

log = logging.getLogger(__name__)

URL = "https://api.fda.gov/drug/enforcement.json"
YEARS = range(2020, 2026)
PAGE_SIZE = 1000          # API maximum
PAUSE_S = 0.3             # ~200 requests/minute, under the 240/minute keyless limit


def _transient(e: BaseException) -> bool:
    if isinstance(e, (requests.ConnectionError, requests.Timeout)):
        return True
    return isinstance(e, requests.HTTPError) and e.response is not None and (
        e.response.status_code == 429 or e.response.status_code >= 500
    )


@retry(
    retry=retry_if_exception(_transient),
    stop=stop_after_attempt(6),
    wait=wait_exponential(multiplier=2, min=2, max=60),
    before_sleep=before_sleep_log(log, logging.WARNING),
    reraise=True,
)
def fetch_page(year: int, skip: int) -> dict:
    """One page of one year's records. Retries 429, 5xx and network errors with backoff."""
    resp = requests.get(
        URL,
        params={"search": f"report_date:[{year}0101 TO {year}1231]", "limit": PAGE_SIZE, "skip": skip},
        timeout=60,
    )
    if resp.status_code == 404:  # openFDA answers "no matches" with 404
        return {"meta": {"results": {"total": 0}}, "results": []}
    resp.raise_for_status()
    return resp.json()


def run(pipeline_run_id: int) -> int:
    """Fetch every 2020-2025 record into raw.drug_enforcement for this run; returns records fetched."""
    written = 0
    with connect(autocommit=True) as conn:
        done = {y for (y,) in conn.execute(
            "SELECT report_year FROM ops.collector_progress WHERE pipeline_run_id = %s", (pipeline_run_id,)
        )}
        for year in YEARS:
            if year in done:
                log.info("year %s already collected in this run, skipping", year)
                continue
            skip = fetched = 0
            while True:
                data = fetch_page(year, skip)
                total = data["meta"]["results"]["total"]
                records = [r for r in data.get("results", []) if r.get("recall_number")]
                with conn.transaction():
                    conn.cursor().executemany(
                        """INSERT INTO raw.drug_enforcement (recall_number, payload, query_year, pipeline_run_id)
                           VALUES (%s, %s, %s, %s)
                           ON CONFLICT (pipeline_run_id, recall_number) DO UPDATE
                           SET payload = EXCLUDED.payload, query_year = EXCLUDED.query_year, fetched_at = now()""",
                        [(r["recall_number"], Jsonb(r), year, pipeline_run_id) for r in records],
                    )
                fetched += len(data.get("results", []))
                skip += PAGE_SIZE
                log.info("year %s: %s/%s records", year, fetched, total)
                if not data.get("results") or skip >= total:
                    break
                time.sleep(PAUSE_S)
            if fetched != total:
                raise RuntimeError(f"year {year}: API reported {total} records but {fetched} were returned")
            with conn.transaction():
                conn.execute(
                    "INSERT INTO ops.collector_progress (pipeline_run_id, report_year, api_total, fetched)"
                    " VALUES (%s, %s, %s, %s)",
                    (pipeline_run_id, year, total, fetched),
                )
            written += fetched
            time.sleep(PAUSE_S)
    return written
