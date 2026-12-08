from __future__ import annotations

import asyncio
import os
import shlex as _shlex
import signal as _signal
from pathlib import Path
from typing import TYPE_CHECKING

from ..policies.process import BashSafetyPolicy
from .registry import ToolDef

if TYPE_CHECKING:
    from ...core.tool_context import ToolContext


TOOL_BASH_DEF = ToolDef(
    name="bash",
    description="Execute a command and return its output. Use for building, running tests, "
                "git operations, or any CLI task. Supports a leading `cd <dir> &&` prefix "
                "and an explicit workdir; when the command uses shell operators (&&, ||, |, "
                ";, etc.) it runs through a shell so chained commands work. Each call is a "
                "fresh process with no persistent working directory — use cd prefixes or the "
                "workdir parameter to run in another directory. For long-running or "
                "never-exiting commands (dev servers, watchers, `tail -f`) pass "
                "run_in_background=true: the call returns a job handle immediately and you "
                "poll it with job_output / stop it with job_kill instead of blocking. "
                "WARNING: arbitrary shell "
                "commands are executed WITHOUT a sandbox and can read/write the host "
                "filesystem, access the network, and run as the invoking user — this is a "
                "deliberate security-boundary decision of the harness.",
    input_schema={
        "type": "object",
        "properties": {
            "command": {"type": "string", "description": "Command with arguments to execute. A leading 'cd <dir> && ' prefix sets the working directory; shell chains (&&, |, ;) are supported."},
            "timeout": {"type": "integer", "description": "Timeout in milliseconds (default 120000, maximum 600000). Ignored for background jobs."},
            "workdir": {"type": "string", "description": "Working directory to run the command in (overrides a leading cd prefix; default is the sandbox/generated root)"},
            "run_in_background": {"type": "boolean", "description": "Start the command detached and return a job handle immediately instead of waiting. Use job_output to read its log and job_kill to stop it. Ideal for servers, watchers, and long builds."},
            "lock": {"type": "boolean", "description": "Override the workspace-lock decision. Omit to lock only suspected writers (mutating commands, including a suspected segment in a shell chain); reads, builds, tests, network, and unknown commands run lock-free. Pass true when a write must serialize even if the harness does not recognize it; pass false to force no lock."},
        },
        "required": ["command"],
    },
)


async def _kill_process_group(proc: asyncio.subprocess.Process) -> None:
    """Kill every process in ``proc``'s group (spawned via start_new_session,
    so pgid == proc.pid) and reap it. Kills the grandchildren too — a plain
    ``proc.kill()`` only terminates the direct child, orphaning the actual
    command running underneath a shell. A bounded wait prevents an
    un-terminatable process from wedging the loop forever."""
    try:
        os.killpg(proc.pid, _signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        try:
            proc.kill()
        except ProcessLookupError:
            pass
    try:
        await asyncio.wait_for(proc.wait(), timeout=2.0)
    except asyncio.TimeoutError:
        pass
    await _retrieve_stdin_close_state(proc)


async def _retrieve_stdin_close_state(proc: asyncio.subprocess.Process) -> None:
    """Retrieve stdin's close state so its exception is never orphaned.

    When the killed child's pipe dies, the write transport closes stdin's
    StreamReaderProtocol with a bare ``BrokenPipeError()`` (unix_events.py
    ``_read_ready`` → ``_close``); that lands on the StreamWriter's
    ``_closed`` future, which nobody else ever awaits — left unretrieved it
    surfaces at GC as "Future exception was never retrieved" and the event
    loop reports it as an unhandled exception (observed to abort a run).
    """
    stdin = proc.stdin
    if stdin is None:
        return
    try:
        await stdin.wait_closed()
    except (BrokenPipeError, ConnectionResetError):
        pass


async def bash(
    *,
    ctx: ToolContext,
    command: str,
    timeout: int = BashSafetyPolicy.DEFAULT_TIMEOUT_MS,
    workdir: str | None = None,
    run_in_background: bool = False,
    lock: bool | None = None,
) -> str:
    command, workdir = BashSafetyPolicy.resolve_workdir(command, workdir)
    if not command:
        return f"(no-op) Working directory would be: {workdir or ctx.generated_root}"

    # Never let the model escalate a single command into an unbounded block.
    timeout = BashSafetyPolicy.clamp_timeout(timeout)
    cwd = Path(workdir) if workdir else ctx.generated_root

    # Shell operators present -> interpret via a shell so `cd X && ...`, pipes,
    # and chained commands actually run instead of producing a hard exec error.
    use_shell = BashSafetyPolicy.needs_shell(command)

    if run_in_background:
        # Detached work must not hold the workspace write lock (a dev server
        # would otherwise block every other agent forever). It also returns
        # immediately, so the per-call timeout does not apply.
        from .jobs import JOB_MANAGER

        try:
            job = await JOB_MANAGER.start(command, cwd, use_shell=use_shell)
        except (OSError, ValueError) as exc:
            return f"Error: could not start background command: {exc}"
        if job.proc.returncode is not None:
            # The job died inside the start-time liveness window. Reporting
            # "Started background job" here would hide the failure until the
            # agent happened to poll, so surface it now with the exit code and
            # the log tail. The job stays registered: job_output still works.
            tail = JOB_MANAGER.tail_log(job.log_path, 20)
            return (
                f"Error: background job {job.job_id} exited immediately with "
                f"exit code {job.proc.returncode} (pid {job.proc.pid}). It is "
                f"registered, so job_output(job_id='{job.job_id}') still shows "
                f"its log. Log: {job.log_path}\n"
                f"--- log tail ---\n{tail or '(no output)'}"
            )
        return (
            f"Started background job {job.job_id} (pid {job.proc.pid}). It is not "
            f"waited on. Read its output with "
            f"job_output(job_id='{job.job_id}'), list jobs with job_list, and stop "
            f"it with job_kill(job_id='{job.job_id}'). Log: {job.log_path}"
        )

    # Locking decision lives in BashSafetyPolicy so an MCP bash wrapper reuses
    # the same fail-open rule: only recognized mutating commands take the lock,
    # everything else (reads, builds, tests, network, unknown) runs lock-free,
    # and the model can override with lock=true/false.
    try:
        tokens = _shlex.split(command)
    except ValueError:
        tokens = []
    must_lock = BashSafetyPolicy.requires_lock(command, tokens, lock)

    workspace_lock = None
    lock_acquired = False
    if must_lock:
        lock_key = str(cwd) if cwd is not None else str(ctx.generated_root)
        workspace_lock = await ctx.workspace_lock(lock_key)
        try:
            # Bound the wait: a sibling mutating the same directory must not
            # stall this agent (or the whole tree) behind a long command.
            await asyncio.wait_for(
                workspace_lock.acquire(), timeout=BashSafetyPolicy.LOCK_WAIT_SECONDS
            )
            lock_acquired = True
        except asyncio.TimeoutError:
            return (
                f"Error: another agent is currently mutating {lock_key}; waited "
                f"{BashSafetyPolicy.LOCK_WAIT_SECONDS:.0f}s for the workspace lock "
                f"and gave up. Retry shortly, pass lock=true to serialize a "
                f"write, or use run_in_background=true."
            )
    try:
        if use_shell:
            proc = await asyncio.create_subprocess_exec(
                "sh", "-c", command,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                cwd=cwd,
                start_new_session=True,
            )
        else:
            try:
                args = _shlex.split(command)
            except ValueError as e:
                return f"Error: invalid command syntax: {e}"
            proc = await asyncio.create_subprocess_exec(
                *args,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                cwd=cwd,
                start_new_session=True,
            )
        try:
            stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout / 1000)
        except asyncio.TimeoutError:
            await _kill_process_group(proc)
            return (
                f"Error: command timed out after {timeout}ms and its process group "
                f"was killed. For long-running work use run_in_background=true and "
                f"poll job_output; the maximum synchronous timeout is "
                f"{BashSafetyPolicy.MAX_TIMEOUT_MS}ms."
            )
        except asyncio.CancelledError:
            # The agent was cancelled (kill/resume/reset) mid-command: take the
            # process group down before re-raising so the run never orphans a
            # still-running subprocess (e.g. a pip install or test suite).
            await _kill_process_group(proc)
            raise
        result = ""
        if stdout:
            result += stdout.decode(errors="replace")
        if stderr:
            result += f"\n(STDERR)\n{stderr.decode(errors='replace')}"
        return result.strip() or "(no output)"
    finally:
        if lock_acquired and workspace_lock is not None:
            workspace_lock.release()
