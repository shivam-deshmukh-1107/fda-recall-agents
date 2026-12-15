"""PostgreSQL access shared by every agent, the orchestrator and the reporting code.

Each caller opens its own short-lived connection: agents never share a connection or pass
rows to each other in memory; the database is the only hand-off channel.

    python -m core.db      # create or update the schema (safe to repeat)
"""
import os
from pathlib import Path

import psycopg
from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parents[1]  # project root (where .env and schema.sql live)
load_dotenv(ROOT / ".env")


def connect(autocommit: bool = False) -> psycopg.Connection:
    """Open a new connection to DATABASE_URL.

    With autocommit=True every statement commits on its own and `conn.transaction()` blocks are real
    transactions; agents that commit progress step by step (collector, classifier, reviewer) use this.
    """
    return psycopg.connect(os.environ["DATABASE_URL"], autocommit=autocommit)


def init_schema() -> None:
    """Create schemas, tables and views if missing. Idempotent; docker-compose also runs it on first boot."""
    with connect() as conn:
        conn.execute((ROOT / "schema.sql").read_text(encoding="utf-8"))


def latest_succeeded_run() -> int:
    """Id of the most recent pipeline run that finished successfully."""
    with connect() as conn:
        run_id = conn.execute("SELECT max(id) FROM ops.pipeline_runs WHERE status = 'succeeded'").fetchone()[0]
    if run_id is None:
        raise SystemExit("No succeeded pipeline run yet. Run `python orchestrator.py` first.")
    return run_id


if __name__ == "__main__":
    init_schema()
    print("schema ready")
