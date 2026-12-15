import os
from pathlib import Path

import psycopg
from dotenv import load_dotenv

load_dotenv()


def connect(autocommit: bool = False) -> psycopg.Connection:
    return psycopg.connect(os.environ["DATABASE_URL"], autocommit=autocommit)


def init_schema() -> None:
    """Create schemas/tables if missing. Idempotent; docker-compose also runs it on first boot."""
    with connect() as conn:
        conn.execute((Path(__file__).parent / "schema.sql").read_text())


if __name__ == "__main__":
    init_schema()
    print("schema ready")
