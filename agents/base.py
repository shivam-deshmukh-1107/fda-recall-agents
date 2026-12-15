"""ADK wrapper that turns a plain `run(pipeline_run_id) -> rows_written` function into a pipeline agent.

The wrapper owns everything an agent should not care about:
  * reads the pipeline_run_id from ADK session state (control metadata only, never business data)
  * skips the agent if it already succeeded in this run (resume after failure)
  * records every attempt in ops.agent_runs, retries the whole step, re-raises after the last attempt
"""
import asyncio
import logging
from collections.abc import AsyncGenerator, Callable

from google.adk.agents import BaseAgent
from google.adk.agents.invocation_context import InvocationContext
from google.adk.events import Event
from google.genai import types

from core.db import connect

log = logging.getLogger(__name__)


def _event(author: str, text: str) -> Event:
    return Event(author=author, content=types.Content(role="model", parts=[types.Part(text=text)]))


class PipelineStep(BaseAgent):
    """An ADK agent that runs one pipeline agent's run() with bookkeeping, retries and resume."""
    run_fn: Callable[[int], int]
    max_attempts: int = 2
    retry_delay_s: float = 10.0

    async def _run_async_impl(self, ctx: InvocationContext) -> AsyncGenerator[Event, None]:
        run_id = ctx.session.state["pipeline_run_id"]
        with connect(autocommit=True) as conn:
            succeeded, attempts_so_far = conn.execute(
                "SELECT count(*) FILTER (WHERE status = 'succeeded'), count(*)"
                " FROM ops.agent_runs WHERE pipeline_run_id = %s AND agent = %s",
                (run_id, self.name),
            ).fetchone()
            if succeeded:
                log.info("%s already succeeded in run %s, skipping", self.name, run_id)
                yield _event(self.name, f"{self.name}: skipped (already succeeded)")
                return

            last = attempts_so_far + self.max_attempts
            for attempt in range(attempts_so_far + 1, last + 1):
                agent_run_id = conn.execute(
                    "INSERT INTO ops.agent_runs (pipeline_run_id, agent, attempt) VALUES (%s, %s, %s) RETURNING id",
                    (run_id, self.name, attempt),
                ).fetchone()[0]
                log.info("%s: attempt %s started", self.name, attempt)
                try:
                    rows = await asyncio.to_thread(self.run_fn, run_id)
                except Exception as e:
                    log.exception("%s: attempt %s failed", self.name, attempt)
                    conn.execute(
                        "UPDATE ops.agent_runs SET status = 'failed', error = %s, finished_at = now() WHERE id = %s",
                        (f"{type(e).__name__}: {e}"[:2000], agent_run_id),
                    )
                    if attempt == last:
                        raise
                    await asyncio.sleep(self.retry_delay_s)
                    continue
                conn.execute(
                    "UPDATE ops.agent_runs SET status = 'succeeded', rows_written = %s, finished_at = now()"
                    " WHERE id = %s",
                    (rows, agent_run_id),
                )
                log.info("%s: succeeded, %s rows written", self.name, rows)
                yield _event(self.name, f"{self.name}: {rows} rows written")
                return
