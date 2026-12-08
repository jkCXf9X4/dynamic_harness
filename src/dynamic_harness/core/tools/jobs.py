"""Background job support for the ``bash`` tool.

A command that never exits (a dev server, a watcher, ``tail -f``) cannot be run
synchronously: the harness would block until its timeout and then kill it. The
``bash(run_in_background=true)`` path instead detaches the process with its
stdout/stderr redirected to a log file and returns a job handle immediately.
The agent polls the handle with ``job_output`` and stops it with ``job_kill``.

Jobs are held by a process-local :data:`JOB_MANAGER`. They are killed when the
runtime's run ends and on interpreter exit, so a detached server can never
outlive the harness.
"""

from __future__ import annotations

import asyncio
import atexit
import json
import os
import shlex
import signal
import tempfile
import time
from pathlib import Path
from typing import TYPE_CHECKING

from .process import _kill_process_group
from .registry import ToolDef

if TYPE_CHECKING:
    from ..tool_context import ToolContext


#: Cap how many bytes of a job log ``job_output`` reads from the tail. Keeps a
#: chatty server from blowing up the tool result (the full log stays on disk).
_LOG_TAIL_BYTES = 256 * 1024

#: How long ``start`` waits after spawning before it reports the job as started.
#: A command that dies instantly (bad flag, missing binary, immediate crash)
#: must not be reported as a cheerful success the agent only discovers by
#: polling, so ``start`` gives it this bounded window to reveal itself. Kept
#: small on purpose: background must stay a fast return, and a job that is
#: still running after the window costs exactly this much added latency.
#:
#: 10ms, not 100ms. Detection saturates almost immediately — a sweep measured
#: 4/4 instantly-dead commands caught at 1ms, 10ms and 100ms alike (5/5
#: trials), while live-job start latency tracked the window exactly: 1.9ms /
#: 11.0ms / 101.9ms. The 100ms window therefore bought no detection at all and
#: cost a ~110x regression on the one property background work exists for
#: ("returns immediately"). A non-blocking ``proc.poll()`` with no sleep is
#: strictly worse (0/4 caught), so the sleep is required; 10ms keeps a 10x
#: margin over the 1ms floor that already saturated detection.
_LIVENESS_WINDOW_SECONDS = 0.010

#: Hard ceiling on how many job logs may sit in the log directory. Only reached
#: when a previous harness died without reaping; the sweep in ``start`` trims
#: the oldest logs down to this bound.
_MAX_LOG_FILES = 64

#: How many jobs ``job_list`` returns. Completed jobs are never auto-deregistered
#: (a finished job must stay pollable for its post-mortem log), so the registry
#: grows monotonically for the life of the process and the listing grew with it:
#: measured 5 jobs = 1.2k chars, 50 jobs = 10.1k chars / ~2.5k tokens, 25x over
#: the 100-token default. ``job_list`` is exempt from the registry's truncation
#: (``DEFAULT_VERBATIM``) so that its output stays parseable JSON, which means
#: the bound has to come from here instead. The newest N are returned and the
#: envelope says so explicitly (``truncated`` / ``omitted``) — a partial view is
#: fine, a silently partial view is not.
_MAX_LISTED_JOBS = 20

#: Longest command echoed per job in ``job_list``. A command is unbounded (a
#: heredoc, a chained build) and 20 of them would defeat the cap on their own.
#: The full command is still available from ``job_output``.
_MAX_LISTED_COMMAND_CHARS = 80

#: Hard ceiling on the serialized ``job_list`` document. ``_MAX_LISTED_JOBS``
#: alone is not a size bound: a row carries an absolute ``log_path``, so the
#: document grows with the length of the job directory (measured 3.7k chars for
#: 20 rows under a short temp root, 5.1k under this project's scratch root).
#: Rows are dropped oldest-first until the document fits, and ``omitted`` grows
#: to match, so the cap holds whatever the paths look like.
_MAX_LISTED_CHARS = 4000

#: The sweep never deletes a log younger than this. The log directory is shared
#: by every harness process on the host, so a *concurrent* run's live job log
#: must not be swept out from under it; only genuinely abandoned logs age out.
_LOG_MAX_AGE_SECONDS = 3600.0


class Job:
    """One detached process group."""

    __slots__ = ("command", "cwd", "job_id", "log_path", "proc", "started_at")

    def __init__(
        self,
        job_id: str,
        command: str,
        cwd: Path | None,
        proc: asyncio.subprocess.Process,
        log_path: Path,
    ) -> None:
        self.job_id = job_id
        self.command = command
        self.cwd = cwd
        self.proc = proc
        self.log_path = log_path
        self.started_at = time.monotonic()

    def snapshot(self) -> dict:
        returncode = self.proc.returncode
        return {
            "job_id": self.job_id,
            "command": self.command,
            "cwd": str(self.cwd) if self.cwd is not None else None,
            "pid": self.proc.pid,
            "running": returncode is None,
            "exit_code": returncode,
            "elapsed_seconds": round(time.monotonic() - self.started_at, 1),
            "log_path": str(self.log_path),
        }


class JobManager:
    """Process-local registry of detached background jobs."""

    def __init__(self, root: Path | None = None) -> None:
        self._root = root or (Path(tempfile.gettempdir()) / "dynamic_harness_jobs")
        self._jobs: dict[str, Job] = {}
        self._counter = 0

    def _new_id(self) -> str:
        self._counter += 1
        return f"job-{int(time.time() * 1000)}-{self._counter}"

    async def start(self, command: str, cwd: Path | None, *, use_shell: bool) -> Job:
        """Spawn ``command`` detached and register it. Returns immediately."""
        self._root.mkdir(parents=True, exist_ok=True)
        self._sweep_orphan_logs()
        job_id = self._new_id()
        log_path = self._root / f"{job_id}.log"
        # Redirect both streams to the log so the child never blocks on a full
        # pipe nobody drains (the exact failure a synchronous run hits).
        fd = os.open(log_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o644)
        try:
            spawn_kwargs = {
                "stdout": fd,
                "stderr": asyncio.subprocess.STDOUT,
                "stdin": asyncio.subprocess.DEVNULL,
                "cwd": cwd,
                "start_new_session": True,
            }
            if use_shell:
                proc = await asyncio.create_subprocess_exec(
                    "sh", "-c", command, **spawn_kwargs
                )
            else:
                proc = await asyncio.create_subprocess_exec(
                    *shlex.split(command), **spawn_kwargs
                )
        finally:
            # The child owns a duplicated fd; close ours.
            os.close(fd)
        job = Job(job_id, command, cwd, proc, log_path)
        self._jobs[job_id] = job
        await self._await_liveness(job)
        return job

    @staticmethod
    async def _await_liveness(job: Job) -> None:
        """Give an instantly-dying job a bounded window to reveal itself.

        Returns as soon as the process exits (a fast failure therefore costs
        only the time it took to die) or after ``_LIVENESS_WINDOW_SECONDS`` for
        a job that is still running. Never raises: a liveness probe must not
        turn a successful spawn into a start failure. The job stays registered
        either way, so ``job_output`` still works on a dead job.
        """
        try:
            await asyncio.wait_for(
                job.proc.wait(), timeout=_LIVENESS_WINDOW_SECONDS
            )
        except asyncio.TimeoutError:
            pass
        except Exception:  # pragma: no cover - defensive: never fail a start
            pass

    def get(self, job_id: str) -> Job | None:
        return self._jobs.get(job_id)

    def list(self) -> list[Job]:
        return list(self._jobs.values())

    async def kill(self, job_id: str) -> bool:
        job = self._jobs.get(job_id)
        if job is None:
            return False
        if job.proc.returncode is None:
            await _kill_process_group(job.proc)
        return True

    async def kill_all(self) -> None:
        for job in list(self._jobs.values()):
            if job.proc.returncode is None:
                await _kill_process_group(job.proc)
        self._reap_logs()
        self._jobs.clear()

    def kill_all_sync(self) -> None:
        """Synchronous best-effort kill for interpreter-exit cleanup."""
        for job in list(self._jobs.values()):
            if job.proc.returncode is None:
                try:
                    os.killpg(job.proc.pid, signal.SIGKILL)
                except (ProcessLookupError, PermissionError):
                    pass
        self._reap_logs()
        self._jobs.clear()

    def _reap_logs(self) -> None:
        """Delete the log files of the jobs being reaped.

        Reaping is the point at which a job stops being pollable, so this is
        the earliest moment its log can go without breaking post-mortem
        debugging: a job that has *completed* but has not been reaped keeps its
        log and stays readable through ``job_output``. Without this the log
        directory grows without bound (measured: 132 files / 2.1 MB after one
        session).
        """
        for job in list(self._jobs.values()):
            try:
                job.log_path.unlink()
            except FileNotFoundError:
                pass
            except OSError:  # pragma: no cover - best effort, never fail a reap
                pass

    def _sweep_orphan_logs(self) -> None:
        """Bound the log directory against logs no live job owns.

        ``_reap_logs`` covers the normal path, but a crashed or SIGKILLed
        harness never runs it. This sweep keeps the directory bounded by
        deleting the oldest logs beyond ``_MAX_LOG_FILES``, skipping any log
        still owned by a registered job (those must stay readable) and any log
        younger than ``_LOG_MAX_AGE_SECONDS`` (it may belong to a concurrent
        harness process sharing the directory).
        """
        try:
            logs = sorted(
                self._root.glob("*.log"), key=lambda p: p.stat().st_mtime
            )
        except OSError:  # pragma: no cover - defensive
            return
        excess = len(logs) - _MAX_LOG_FILES
        if excess <= 0:
            return
        live = {job.log_path for job in self._jobs.values()}
        cutoff = time.time() - _LOG_MAX_AGE_SECONDS
        for path in logs:
            if excess <= 0:
                break
            if path in live:
                continue
            try:
                if path.stat().st_mtime > cutoff:
                    continue
                path.unlink()
                excess -= 1
            except OSError:  # pragma: no cover - best effort
                pass

    @staticmethod
    def tail_log(log_path: Path, tail_lines: int) -> str:
        try:
            with open(log_path, "rb") as fh:
                fh.seek(0, os.SEEK_END)
                size = fh.tell()
                start = max(0, size - _LOG_TAIL_BYTES)
                fh.seek(start)
                data = fh.read()
        except FileNotFoundError:
            return ""
        text = data.decode(errors="replace")
        if start > 0:
            # Drop the partial first line produced by the byte-offset cut.
            newline = text.find("\n")
            if newline != -1:
                text = text[newline + 1:]
        lines = text.splitlines()
        if tail_lines and tail_lines > 0:
            lines = lines[-tail_lines:]
        return "\n".join(lines)


JOB_MANAGER = JobManager()
atexit.register(JOB_MANAGER.kill_all_sync)


TOOL_JOB_OUTPUT_DEF = ToolDef(
    name="job_output",
    description=(
        "Read the status and recent log output of a background job started with "
        "bash(run_in_background=true). Use it to poll a long-running command "
        "(server, watcher, build) without blocking the agent. Shows whether the "
        "job is still running, its exit code once finished, and the tail of its "
        "combined stdout/stderr log."
    ),
    input_schema={
        "type": "object",
        "properties": {
            "job_id": {
                "type": "string",
                "description": "Job handle returned by the background bash call.",
            },
            "tail_lines": {
                "type": "integer",
                "description": "Return only the last N log lines (default 200; 0 = all buffered tail).",
            },
        },
        "required": ["job_id"],
    },
)

TOOL_JOB_KILL_DEF = ToolDef(
    name="job_kill",
    description=(
        "Terminate a background job and its whole process group. No-op (with a "
        "note) if the job already exited."
    ),
    input_schema={
        "type": "object",
        "properties": {
            "job_id": {
                "type": "string",
                "description": "Job handle returned by the background bash call.",
            },
        },
        "required": ["job_id"],
    },
)

TOOL_JOB_LIST_DEF = ToolDef(
    name="job_list",
    description=(
        "List background jobs started with bash(run_in_background=true). Returns "
        "a JSON envelope with count/running totals and the newest 20 jobs; when "
        "older jobs are omitted the envelope sets truncated=true and reports how "
        "many via omitted."
    ),
    input_schema={"type": "object", "properties": {}},
)


async def job_output(
    *, ctx: ToolContext, job_id: str, tail_lines: int = 200
) -> str:
    job = JOB_MANAGER.get(job_id)
    if job is None:
        return (
            f"Error: unknown job_id '{job_id}'. Use job_list to see active jobs."
        )
    status = json.dumps(job.snapshot(), indent=2)
    log = JOB_MANAGER.tail_log(job.log_path, tail_lines)
    return status + "\n--- log ---\n" + (log or "(no output yet)")


async def job_kill(*, ctx: ToolContext, job_id: str) -> str:
    job = JOB_MANAGER.get(job_id)
    if job is None:
        return f"Error: unknown job_id '{job_id}'."
    if job.proc.returncode is not None:
        return f"Job {job_id} already exited (exit code {job.proc.returncode})."
    await JOB_MANAGER.kill(job_id)
    return f"Killed background job {job_id} (pid {job.proc.pid})."


async def job_list(*, ctx: ToolContext) -> str:
    """List jobs as a compact, bounded JSON envelope.

    Deliberately one line per job and no indentation: the registry truncates
    every tool result to ``token_limit`` (default 100 tokens ≈ 400 chars) and
    appends a paging footer, so an indented array became invalid JSON after
    about two jobs. The envelope keeps the whole document small enough to
    survive the default limit, and ``ResultCachePolicy.render`` never appends a
    footer to it (``job_list`` is non-cacheable and verbatim), so ``json.loads``
    on the default output always succeeds.

    Bounded on purpose: the registry only ever grows (completed jobs stay
    pollable), so the listing is capped at the newest ``_MAX_LISTED_JOBS`` and
    the envelope reports ``truncated`` / ``omitted`` rather than silently
    showing a partial view. ``count`` and ``running`` always describe the whole
    registry, not the returned slice.
    """
    jobs = JOB_MANAGER.list()
    running = sum(1 for job in jobs if job.proc.returncode is None)
    rows = [_list_row(job) for job in jobs[-_MAX_LISTED_JOBS:]]
    # Drop oldest rows until the document fits the size budget. The row cap
    # alone is not a size bound (log paths are absolute and vary in length).
    while True:
        omitted = len(jobs) - len(rows)
        document = json.dumps(
            {
                "count": len(jobs),
                "running": running,
                "truncated": omitted > 0,
                "omitted": omitted,
                "jobs": rows,
            },
            separators=(",", ":"),
        )
        if len(document) <= _MAX_LISTED_CHARS or not rows:
            return document
        rows.pop(0)


def _list_row(job: Job) -> dict:
    """One compact ``job_list`` row: the fields a caller needs to pick a job.

    ``cwd`` is dropped (it is the agent's own working directory, already known)
    and ``command`` is clipped, so 20 rows stay inside the size budget even when
    the commands are long. ``job_output`` still returns the full snapshot.
    """
    snapshot = job.snapshot()
    command = snapshot["command"]
    if len(command) > _MAX_LISTED_COMMAND_CHARS:
        command = command[: _MAX_LISTED_COMMAND_CHARS - 1] + "…"
    return {
        "job_id": snapshot["job_id"],
        "command": command,
        "running": snapshot["running"],
        "exit_code": snapshot["exit_code"],
        "elapsed_seconds": snapshot["elapsed_seconds"],
        "log_path": snapshot["log_path"],
    }
