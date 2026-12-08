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


# ── A: read/build/mutate classification ──────────────────────────────


def test_classify_read_build_mutate() -> None:
    assert BashSafetyPolicy.classify(["ls", "-la"]) == "read"
    assert BashSafetyPolicy.classify(["git", "status"]) == "read"
    assert BashSafetyPolicy.classify(["jq", ".x"]) == "read"
    assert BashSafetyPolicy.classify(["diff", "a", "b"]) == "read"
    assert BashSafetyPolicy.classify(["ps", "aux"]) == "read"
    assert BashSafetyPolicy.classify(["pytest", "-q"]) == "build"
    assert BashSafetyPolicy.classify(["pip", "install", "x"]) == "build"
    assert BashSafetyPolicy.classify(["make"]) == "build"
    assert BashSafetyPolicy.classify(["eslint", "."]) == "build"
    assert BashSafetyPolicy.classify(["dotnet", "build"]) == "build"
    assert BashSafetyPolicy.classify(["curl", "https://x/api"]) == "network"
    assert BashSafetyPolicy.classify(["wget", "https://x/f"]) == "network"
    assert BashSafetyPolicy.classify(["rsync", "a", "b"]) == "network"
    assert BashSafetyPolicy.classify(["docker", "ps"]) == "network"
    assert BashSafetyPolicy.classify(["git", "fetch"]) == "network"
    assert BashSafetyPolicy.classify(["git", "pull"]) == "network"
    assert BashSafetyPolicy.classify(["rm", "-rf", "x"]) == "mutate"
    assert BashSafetyPolicy.classify(["git", "commit", "-m", "x"]) == "mutate"
    assert BashSafetyPolicy.classify([]) == "read"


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
async def test_read_and_build_skip_the_path_lock(runtime, tmp_path) -> None:
    """Read/build commands never wait on a held write lock."""
    agent = runtime.delegate(Task(description="test"))

    held = await runtime.acquire_path_lock(str(tmp_path))
    await held.acquire()
    try:
        read = await runtime.tool_registry.execute(
            "bash", "tc1", agent=agent, command="ls", workdir=str(tmp_path),
        )
        build = await runtime.tool_registry.execute(
            "bash", "tc2", agent=agent, command="pytest --version", workdir=str(tmp_path),
        )
    finally:
        held.release()

    assert "workspace lock" not in read.content
    assert "workspace lock" not in build.content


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
