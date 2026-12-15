"""Central orchestrator: runs COLLECTOR -> CLEANER -> CLASSIFIER -> ANALYST -> REVIEWER as a
Google ADK SequentialAgent and records the status of every run and step in Postgres (ops.*).

Agents get no data from here, only the pipeline_run_id (via ADK session state); each reads
its input from and writes its output to Postgres.

    python orchestrator.py                 # new run
    python orchestrator.py --resume 7      # continue run 7; agents that already succeeded are skipped
"""
import argparse
import asyncio
import logging
import sys
from pathlib import Path

from google.adk.agents import SequentialAgent
from google.adk.runners import Runner
from google.adk.sessions import InMemorySessionService
from google.genai import types

from agents import analyst, classifier, cleaner, collector, reviewer
from agents.base import PipelineStep
from core.db import connect, init_schema
from reporting import report

log = logging.getLogger("orchestrator")
APP = "fda_recall_pipeline"


def setup_logging() -> None:
    """Log to the console and logs/pipeline.log; quiet the HTTP and SDK loggers."""
    logs = Path(__file__).parent / "logs"
    logs.mkdir(exist_ok=True)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
        handlers=[logging.StreamHandler(), logging.FileHandler(logs / "pipeline.log", encoding="utf-8")],
    )
    for noisy in ("httpx", "google_genai", "google.adk", "urllib3"):
        logging.getLogger(noisy).setLevel(logging.WARNING)


def build_pipeline() -> SequentialAgent:
    """The five agents, in order, as one ADK SequentialAgent.

    The order is the readiness contract: SequentialAgent starts an agent only after the previous one
    has finished (and recorded 'succeeded' in ops.agent_runs); an exception stops the whole sequence.
    """
    steps = [
        (collector, "Pulls openFDA drug recalls (2020-2025) into raw.*"),
        (cleaner, "Builds analysis-ready clean.* from raw.*"),
        (classifier, "Labels each distinct recall reason with a root-cause category (Gemini)"),
        (analyst, "Answers the question with three findings in analysis.*"),
        (reviewer, "Audits labels and marks each finding CONFIRMED/ADJUSTED/REJECTED in review.*"),
    ]
    return SequentialAgent(
        name="pipeline",
        sub_agents=[PipelineStep(name=m.__name__.split(".")[-1], description=d, run_fn=m.run) for m, d in steps],
    )


async def execute(run_id: int) -> None:
    """Run the pipeline through an ADK Runner. Only the run id goes into session state."""
    sessions = InMemorySessionService()
    await sessions.create_session(app_name=APP, user_id="orchestrator", session_id=str(run_id),
                                  state={"pipeline_run_id": run_id})
    runner = Runner(app_name=APP, agent=build_pipeline(), session_service=sessions)
    start = types.Content(role="user", parts=[types.Part(text=f"run pipeline {run_id}")])
    async for event in runner.run_async(user_id="orchestrator", session_id=str(run_id), new_message=start):
        if event.content and event.content.parts:
            log.info("[%s] %s", event.author, event.content.parts[0].text)


def main() -> int:
    """Start or resume a run, record its outcome in ops.pipeline_runs, and write REPORT.md."""
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--resume", type=int, metavar="RUN_ID", help="continue a failed run")
    args = parser.parse_args()
    setup_logging()
    init_schema()

    with connect(autocommit=True) as conn:
        if args.resume:
            row = conn.execute("SELECT status FROM ops.pipeline_runs WHERE id = %s", (args.resume,)).fetchone()
            if row is None:
                log.error("run %s does not exist", args.resume)
                return 2
            conn.execute("UPDATE ops.pipeline_runs SET status = 'running', finished_at = NULL WHERE id = %s",
                         (args.resume,))
            run_id = args.resume
        else:
            run_id = conn.execute("INSERT INTO ops.pipeline_runs DEFAULT VALUES RETURNING id").fetchone()[0]
        log.info("pipeline run %s %s", run_id, "resumed" if args.resume else "started")

        try:
            asyncio.run(execute(run_id))
        except Exception:
            log.exception("pipeline run %s failed", run_id)
            conn.execute("UPDATE ops.pipeline_runs SET status = 'failed', finished_at = now() WHERE id = %s", (run_id,))
            log.error("fix the cause, then resume with: python orchestrator.py --resume %s", run_id)
            return 1
        conn.execute("UPDATE ops.pipeline_runs SET status = 'succeeded', finished_at = now() WHERE id = %s", (run_id,))

    log.info("pipeline run %s succeeded; report written to %s", run_id, report.write(run_id))
    return 0


if __name__ == "__main__":
    sys.exit(main())
