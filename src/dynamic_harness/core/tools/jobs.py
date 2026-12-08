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
        return job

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
        self._jobs.clear()

    def kill_all_sync(self) -> None:
        """Synchronous best-effort kill for interpreter-exit cleanup."""
        for job in list(self._jobs.values()):
            if job.proc.returncode is None:
                try:
                    os.killpg(job.proc.pid, signal.SIGKILL)
                except (ProcessLookupError, PermissionError):
                    pass
        self._jobs.clear()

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
    description="List background jobs started with bash(run_in_background=true).",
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
    jobs = JOB_MANAGER.list()
    if not jobs:
        return "No background jobs."
    return json.dumps([job.snapshot() for job in jobs], indent=2)
