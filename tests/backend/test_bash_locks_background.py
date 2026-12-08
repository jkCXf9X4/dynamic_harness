from __future__ import annotations

import asyncio
import re
import time

import pytest

from dynamic_harness.core.policies.process import BashSafetyPolicy
from dynamic_harness.core.task import Task
from dynamic_harness.core.tools.jobs import JOB_MANAGER
from dynamic_harness.core.tools.registry import ToolDef, ToolRegistry

# ── B: timeout clamping ──────────────────────────────────────────────


def test_clamp_timeout_defaults_and_caps() -> None:
    assert BashSafetyPolicy.clamp_timeout(None) == BashSafetyPolicy.DEFAULT_TIMEOUT_MS
    assert BashSafetyPolicy.clamp_timeout(0) == BashSafetyPolicy.DEFAULT_TIMEOUT_MS
    assert BashSafetyPolicy.clamp_timeout(-5) == BashSafetyPolicy.DEFAULT_TIMEOUT_MS
    assert BashSafetyPolicy.clamp_timeout(100) == 100
    assert (
        BashSafetyPolicy.clamp_timeout(10_000_000)
        == BashSafetyPolicy.MAX_TIMEOUT_MS
    )


# ── A: read/mutate classification and lock override ──────────────────


def test_classify_read_mutate() -> None:
    # Read / build / network / unknown commands are all lock-free.
    assert BashSafetyPolicy.classify(["ls", "-la"]) == "read"
    assert BashSafetyPolicy.classify(["cat", "f"]) == "read"
    assert BashSafetyPolicy.classify(["git", "status"]) == "read"
    assert BashSafetyPolicy.classify(["git", "log", "--oneline"]) == "read"
    assert BashSafetyPolicy.classify(["diff", "a", "b"]) == "read"
    assert BashSafetyPolicy.classify(["grep", "-r", "x"]) == "read"
    assert BashSafetyPolicy.classify(["wc", "-l", "f"]) == "read"
    assert BashSafetyPolicy.classify(["pytest", "-q"]) == "read"
    assert BashSafetyPolicy.classify(["pip", "install", "x"]) == "read"
    assert BashSafetyPolicy.classify(["make"]) == "read"
    assert BashSafetyPolicy.classify(["curl", "https://x/api"]) == "read"
    assert BashSafetyPolicy.classify(["wget", "https://x/f"]) == "read"
    assert BashSafetyPolicy.classify(["frobnicate", "--thing"]) == "read"
    # Recognized writers (by basename) are the only mutators.
    assert BashSafetyPolicy.classify(["rm", "-rf", "x"]) == "mutate"
    assert BashSafetyPolicy.classify(["mv", "a", "b"]) == "mutate"
    assert BashSafetyPolicy.classify(["chmod", "+x", "f"]) == "mutate"
    assert BashSafetyPolicy.classify(["/bin/rm", "-rf", "x"]) == "mutate"
    assert BashSafetyPolicy.classify(["git", "fetch"]) == "mutate"
    assert BashSafetyPolicy.classify(["git", "pull"]) == "mutate"
    assert BashSafetyPolicy.classify(["git", "commit", "-m", "x"]) == "mutate"
    assert BashSafetyPolicy.classify([]) == "read"


def test_requires_lock_reads_lock_free() -> None:
    assert BashSafetyPolicy.requires_lock("ls -la", ["ls", "-la"]) is False
    assert BashSafetyPolicy.requires_lock("git status", ["git", "status"]) is False
    assert BashSafetyPolicy.requires_lock("cat f", ["cat", "f"]) is False


def test_requires_lock_recognized_writers_locked_by_default() -> None:
    assert BashSafetyPolicy.requires_lock("rm -rf x", ["rm", "-rf", "x"]) is True
    assert BashSafetyPolicy.requires_lock("mv a b", ["mv", "a", "b"]) is True
    assert BashSafetyPolicy.requires_lock("chmod +x f", ["chmod", "+x", "f"]) is True
    assert BashSafetyPolicy.requires_lock(
        "git commit -m x", ["git", "commit", "-m", "x"]
    ) is True


def test_requires_lock_build_network_unknown_lock_free() -> None:
    assert BashSafetyPolicy.requires_lock("pytest -q", ["pytest", "-q"]) is False
    assert BashSafetyPolicy.requires_lock(
        "curl https://x/api", ["curl", "https://x/api"]
    ) is False
    assert BashSafetyPolicy.requires_lock(
        "frobnicate --thing", ["frobnicate", "--thing"]
    ) is False


def test_requires_lock_checks_every_shell_segment() -> None:
    assert BashSafetyPolicy.requires_lock("ls | grep x", ["ls", "|", "grep", "x"]) is False
    assert BashSafetyPolicy.requires_lock(
        "cat a | tee b", ["cat", "a", "|", "tee", "b"]
    ) is True
    assert BashSafetyPolicy.requires_lock(
        "git commit -m x && git push", ["git", "commit", "-m", "x", "&&", "git", "push"]
    ) is True
    assert BashSafetyPolicy.requires_lock("FOO=1 rm -rf x", ["FOO=1", "rm", "-rf", "x"]) is True


def test_requires_lock_redirect_is_fail_open() -> None:
    # An unrecognized write (`echo x > f`) runs unlocked by default ...
    command = "echo x > f"
    args = ["echo", "x", ">", "f"]
    assert BashSafetyPolicy.requires_lock(command, args) is False
    # ... lock=true forces serialization, lock=false suppresses a suspected writer.
    assert BashSafetyPolicy.requires_lock(command, args, lock=True) is True
    assert BashSafetyPolicy.requires_lock("rm -rf x", ["rm", "-rf", "x"], lock=False) is False


def test_requires_lock_explicit_true_forces_read_command() -> None:
    assert BashSafetyPolicy.requires_lock("ls", ["ls"], lock=True) is True
    assert BashSafetyPolicy.requires_lock("git status", ["git", "status"], lock=True) is True


def test_requires_lock_empty_command_is_lock_free() -> None:
    assert BashSafetyPolicy.requires_lock("", []) is False


def test_requires_lock_unparsable_segment_falls_back_to_split() -> None:
    # A bad quote must not hide a suspected writer.
    assert BashSafetyPolicy.requires_lock("rm 'unterminated", []) is True


# ── A: bounded per-path lock ─────────────────────────────────────────


@pytest.mark.asyncio
async def test_mutate_gives_up_on_held_path_lock(runtime, tmp_path, monkeypatch) -> None:
    """A mutating command must not hang behind another agent's path lock."""
    agent = runtime.delegate(Task(description="test"))
    monkeypatch.setattr(BashSafetyPolicy, "LOCK_WAIT_SECONDS", 0.05)

    held = await runtime.acquire_path_lock(str(tmp_path))
    await held.acquire()
    try:
        start = time.monotonic()
        result = await runtime.tool_registry.execute(
            "bash", "tc1", agent=agent,
            command="mkdir sub", workdir=str(tmp_path),
        )
        elapsed = time.monotonic() - start
    finally:
        held.release()

    assert "workspace lock" in result.content
    assert elapsed < 1.0


@pytest.mark.asyncio
async def test_read_and_lock_false_skip_the_path_lock(runtime, tmp_path) -> None:
    """Read commands and explicit lock=false calls never wait on a held lock."""
    agent = runtime.delegate(Task(description="test"))

    held = await runtime.acquire_path_lock(str(tmp_path))
    await held.acquire()
    try:
        read = await runtime.tool_registry.execute(
            "bash", "tc1", agent=agent, command="ls", workdir=str(tmp_path),
        )
        build = await runtime.tool_registry.execute(
            "bash", "tc2", agent=agent, command="pytest --version",
            workdir=str(tmp_path), lock=False,
        )
        network = await runtime.tool_registry.execute(
            "bash", "tc3", agent=agent, command="curl --version",
            workdir=str(tmp_path), lock=False,
        )
        shell = await runtime.tool_registry.execute(
            "bash", "tc4", agent=agent,
            command=f"echo x > {tmp_path / 'out.txt'}", workdir=str(tmp_path),
            lock=False,
        )
    finally:
        held.release()

    assert "workspace lock" not in read.content
    assert "workspace lock" not in build.content
    assert "workspace lock" not in network.content
    assert "workspace lock" not in shell.content
    assert (tmp_path / "out.txt").read_text().strip() == "x"


@pytest.mark.asyncio
async def test_build_lock_free_by_default_recognized_writer_locks(
    runtime, tmp_path, monkeypatch
) -> None:
    """A build/test command runs lock-free; a recognized writer still locks."""
    agent = runtime.delegate(Task(description="test"))
    monkeypatch.setattr(BashSafetyPolicy, "LOCK_WAIT_SECONDS", 0.05)

    held = await runtime.acquire_path_lock(str(tmp_path))
    await held.acquire()
    try:
        build = await runtime.tool_registry.execute(
            "bash", "tc1", agent=agent, command="pytest --version",
            workdir=str(tmp_path),
        )
        writer = await runtime.tool_registry.execute(
            "bash", "tc2", agent=agent, command="rm -rf nonexistent",
            workdir=str(tmp_path),
        )
    finally:
        held.release()

    assert "workspace lock" not in build.content
    assert "workspace lock" in writer.content


@pytest.mark.asyncio
async def test_shell_redirect_lock_free_by_default_lock_true_serializes(
    runtime, tmp_path, monkeypatch
) -> None:
    """An unrecognized write (`echo x > f`) is fail-open; lock=true forces it."""
    agent = runtime.delegate(Task(description="test"))
    monkeypatch.setattr(BashSafetyPolicy, "LOCK_WAIT_SECONDS", 0.05)

    held = await runtime.acquire_path_lock(str(tmp_path))
    await held.acquire()
    try:
        open_by_default = await runtime.tool_registry.execute(
            "bash", "tc1", agent=agent,
            command=f"echo x > {tmp_path / 'open.txt'}", workdir=str(tmp_path),
        )
        forced = await runtime.tool_registry.execute(
            "bash", "tc2", agent=agent,
            command=f"echo x > {tmp_path / 'forced.txt'}", workdir=str(tmp_path),
            lock=True,
        )
    finally:
        held.release()

    assert "workspace lock" not in open_by_default.content
    assert (tmp_path / "open.txt").read_text().strip() == "x"
    assert "workspace lock" in forced.content
    assert not (tmp_path / "forced.txt").exists()


@pytest.mark.asyncio
async def test_lock_true_forces_read_command_to_lock(
    runtime, tmp_path, monkeypatch
) -> None:
    """Explicit lock=true serializes even an allowlisted read command."""
    agent = runtime.delegate(Task(description="test"))
    monkeypatch.setattr(BashSafetyPolicy, "LOCK_WAIT_SECONDS", 0.05)

    held = await runtime.acquire_path_lock(str(tmp_path))
    await held.acquire()
    try:
        blocked = await runtime.tool_registry.execute(
            "bash", "tc1", agent=agent, command="ls", workdir=str(tmp_path),
            lock=True,
        )
    finally:
        held.release()

    assert "workspace lock" in blocked.content


@pytest.mark.asyncio
async def test_mutate_different_paths_do_not_block(runtime, tmp_path) -> None:
    """Per-path locks let mutations in different directories run concurrently."""
    agent = runtime.delegate(Task(description="test"))
    dir_a = tmp_path / "a"
    dir_b = tmp_path / "b"
    dir_a.mkdir()
    dir_b.mkdir()

    held = await runtime.acquire_path_lock(str(dir_a))
    await held.acquire()
    try:
        result = await runtime.tool_registry.execute(
            "bash", "tc1", agent=agent, command="mkdir made", workdir=str(dir_b),
        )
    finally:
        held.release()

    assert (dir_b / "made").is_dir()
    assert "workspace lock" not in result.content


# ── C: registry execution ceiling ────────────────────────────────────


@pytest.mark.asyncio
async def test_registry_ceiling_cancels_slow_tool(runtime) -> None:
    agent = runtime.delegate(Task(description="test"))
    registry = ToolRegistry(tool_timeout_seconds=0.05)

    async def slow(*, ctx):
        await asyncio.sleep(1.0)
        return "never"

    registry.register(
        ToolDef(name="slow", description="slow", input_schema={"type": "object"}), slow
    )
    start = time.monotonic()
    result = await registry.execute("slow", "tc1", agent=agent)
    elapsed = time.monotonic() - start

    assert "execution ceiling" in result.content
    assert elapsed < 0.5


@pytest.mark.asyncio
async def test_registry_ceiling_exempts_agent_control_tools(runtime) -> None:
    agent = runtime.delegate(Task(description="test"))
    registry = ToolRegistry(tool_timeout_seconds=0.02)

    async def wait_a_bit(*, ctx):
        await asyncio.sleep(0.08)
        return "done"

    registry.register(
        ToolDef(name="status", description="status", input_schema={"type": "object"}),
        wait_a_bit,
    )
    result = await registry.execute("status", "tc1", agent=agent)
    assert result.content == "done"


# ── D: background jobs ───────────────────────────────────────────────


_JOB_ID = re.compile(r"job-\d+-\d+")


def _job_id(result_content: str) -> str:
    match = _JOB_ID.search(result_content)
    assert match, result_content
    return match.group(0)


@pytest.mark.asyncio
async def test_background_returns_immediately_and_streams_log(runtime) -> None:
    agent = runtime.delegate(Task(description="test"))
    start = time.monotonic()
    result = await runtime.tool_registry.execute(
        "bash", "tc1", agent=agent,
        command="echo started; sleep 30", run_in_background=True,
    )
    elapsed = time.monotonic() - start
    job_id = _job_id(result.content)
    try:
        assert "Started background job" in result.content
        assert elapsed < 2.0

        seen = ""
        for _ in range(100):
            out = await runtime.tool_registry.execute(
                "job_output", "tc2", agent=agent, job_id=job_id
            )
            seen = out.content
            if "started" in seen:
                break
            await asyncio.sleep(0.02)

        assert '"running": true' in seen
        assert "started" in seen
    finally:
        await JOB_MANAGER.kill_all()


@pytest.mark.asyncio
async def test_background_job_kill_and_exit_code(runtime) -> None:
    agent = runtime.delegate(Task(description="test"))
    started = await runtime.tool_registry.execute(
        "bash", "tc1", agent=agent,
        command="echo bye; exit 0", run_in_background=True,
    )
    job_id = _job_id(started.content)
    try:
        out = ""
        for _ in range(100):
            res = await runtime.tool_registry.execute(
                "job_output", "tc2", agent=agent, job_id=job_id
            )
            out = res.content
            if '"running": false' in out:
                break
            await asyncio.sleep(0.02)
        assert '"exit_code": 0' in out
        assert "bye" in out

        killed = await runtime.tool_registry.execute(
            "job_kill", "tc3", agent=agent, job_id=job_id
        )
        assert "already exited" in killed.content
    finally:
        await JOB_MANAGER.kill_all()


@pytest.mark.asyncio
async def test_job_kill_stops_running_job(runtime) -> None:
    agent = runtime.delegate(Task(description="test"))
    started = await runtime.tool_registry.execute(
        "bash", "tc1", agent=agent, command="sleep 30", run_in_background=True
    )
    job_id = _job_id(started.content)
    try:
        killed = await runtime.tool_registry.execute(
            "job_kill", "tc2", agent=agent, job_id=job_id
        )
        assert "Killed background job" in killed.content

        listing = await runtime.tool_registry.execute(
            "job_list", "tc3", agent=agent
        )
        assert job_id in listing.content
    finally:
        await JOB_MANAGER.kill_all()
