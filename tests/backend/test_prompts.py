"""Tests for the role-driven prompt composition and context instrumentation.

Covers: orchestrator role lookup (no more root override), conditional role tag,
the reconciled verification language, and the live-context token estimate.
"""

from __future__ import annotations

import asyncio

import pytest

from dynamic_harness.core.agent import Agent
from dynamic_harness.core.prompts import (
    AGENT_SYSTEM_PROMPT,
    ORCHESTRATOR_ROLE,
    ORCHESTRATOR_SYSTEM_PROMPT,
    build_system_prompt,
    build_user_message,
)
from dynamic_harness.core.runtime import Runtime
from dynamic_harness.core.task import Task
from dynamic_harness.core.tools.registry import (
    ORCHESTRATOR_ALLOWED_TOOLS,
    tools_for_role,
)


def test_orchestrator_prompt_is_role_driven() -> None:
    """The delegation-only directive comes from role, not from being root."""
    base = "plain base prompt"
    with_role = build_system_prompt(base, role=ORCHESTRATOR_ROLE)
    assert "ORCHESTRATOR" in with_role
    assert base in with_role

    # A worker with no role must NOT receive the orchestrator directive.
    no_role = build_system_prompt(base, role=None)
    assert no_role == base
    assert "ORCHESTRATOR" not in no_role

    # A different role is scoped but is not an orchestrator, and must not
    # inherit the [ROLE]/scope double tag.
    other = build_system_prompt(base, role="Security Auditor")
    assert "ORCHESTRATOR" not in other
    assert "Security Auditor" in other


def test_orchestrator_prompt_is_depth_neutral() -> None:
    """An orchestrator may sit at any depth (sub-orchestrators supported)."""
    p = ORCHESTRATOR_SYSTEM_PROMPT.lower()
    assert "top-level" not in p
    assert "root agent" not in p
    assert "any depth" in p or "orchestrator" in p
    assert "report up" in p


def test_role_tag_omitted_when_no_role() -> None:
    """No role set -> no [ROLE] tag in either system prompt or user message."""
    base = "plain base prompt"
    no_role_sys = build_system_prompt(base, role=None)
    assert "[ROLE]" not in no_role_sys

    no_role_user = build_user_message("Do the thing", None)
    assert no_role_user == "Do the thing"

    # With a role set, the user message carries the tag (system prompt must not).
    with_role_user = build_user_message("Do the thing", "Security Auditor")
    assert "[ROLE] Security Auditor" in with_role_user
    assert "[ROLE]" not in build_system_prompt(base, role="Security Auditor")


def test_intent_block_rendered_only_when_set() -> None:
    """Mission-command brief sections appear only when provided (minimal stays lean)."""
    from dynamic_harness.core.prompts import build_brief_block

    bare = build_brief_block()
    assert bare == ""
    for tag in ("[INTENT]", "[END STATE]", "[CONSTRAINTS]", "[AUTHORITY]"):
        assert tag not in bare

    briefed = build_brief_block(
        intent="The release depends on auth being trustworthy",
        end_state="A verdict per finding, written to audit.md",
        constraints=["do not modify code", "ignore performance"],
        authority="Adapt the checks if the codebase differs; report deviations",
    )
    assert "[INTENT] The release depends on auth being trustworthy" in briefed
    assert "[END STATE] A verdict per finding, written to audit.md" in briefed
    assert "[CONSTRAINTS]\n- do not modify code\n- ignore performance" in briefed
    assert "[AUTHORITY] Adapt the checks if the codebase differs; report deviations" in briefed


def test_base_prompt_has_no_dead_role_placeholder() -> None:
    """The static prompt must not contain an uninterpolated [ROLE] token."""
    assert "[ROLE]" not in AGENT_SYSTEM_PROMPT


def test_verification_language_reconciled_with_context_economics() -> None:
    """Verification must prefer summaries / read_artifact over re-delegating."""
    assert "progressive disclosure" in AGENT_SYSTEM_PROMPT.lower()
    assert "converse" in AGENT_SYSTEM_PROMPT
    assert "progressive disclosure" in ORCHESTRATOR_SYSTEM_PROMPT.lower()
    assert "read_artifact" in ORCHESTRATOR_SYSTEM_PROMPT
    # The corrected guidance: pull a child's full_report via read_artifact and
    # do NOT re-read the same file by spawning fresh sub-agents.
    assert "do not" in ORCHESTRATOR_SYSTEM_PROMPT.lower()
    assert "same file" in ORCHESTRATOR_SYSTEM_PROMPT.lower()


def test_base_prompt_mandates_compact_answers() -> None:
    """Answers stay short without losing verification or evidence."""
    assert "## Communicate Compactly" in AGENT_SYSTEM_PROMPT
    assert "Lead with the result" in AGENT_SYSTEM_PROMPT
    assert "one short paragraph" in AGENT_SYSTEM_PROMPT
    assert "never replay" in AGENT_SYSTEM_PROMPT
    assert "Brevity never justifies dropping verification" in AGENT_SYSTEM_PROMPT


def test_orchestrator_role_in_production_prompt() -> None:
    """The shipped prompt wired up for orchestrator behavior."""
    built = build_system_prompt(AGENT_SYSTEM_PROMPT, role=ORCHESTRATOR_ROLE)
    assert "ORCHESTRATOR" in built


def test_delegate_tool_documents_sub_orchestrator() -> None:
    """The delegate tool points at 'orchestrator' for forced deeper decomposition."""
    from dynamic_harness.core.tools.agents import TOOL_DELEGATE_DEF

    doc = TOOL_DELEGATE_DEF.description
    schema = TOOL_DELEGATE_DEF.input_schema["properties"]["role"]["description"]
    assert "orchestrator" in doc.lower()
    assert "'orchestrator'" in schema or '"orchestrator"' in schema
    assert "sub-orchestrator" in doc.lower() + schema.lower()


def test_runtime_run_does_not_force_orchestrator(runtime: Runtime) -> None:
    """Low-level runtime.run() leaves the role explicit (CLI sets orchestrator)."""
    root = asyncio.run(runtime.run("work"))
    assert root.task.role is None


def test_steerage_injects_wall_clock_budget(runtime: Runtime) -> None:
    """The child's own wall-clock ramar is baked into its system prompt so it
    can pace work, instead of discovering the cap when the run is stopped."""
    agent = runtime.delegate(Task(description="T"))
    agent._safety_timeout_seconds = 120.0
    steer = agent._build_steerage()
    assert "wall-clock" in steer
    assert "120s" in steer

    # No timeout configured -> no wall-clock line (a bare delegation stays lean).
    agent._safety_timeout_seconds = None
    steer = agent._build_steerage()
    assert "wall-clock" not in steer


def test_agent_context_estimates_live_prompt_tokens(runtime: Runtime) -> None:
    """The token estimate is a live figure of the current context, not cumulative
    usage; and the conversation is pure append-only (no per-turn observation)."""
    agent = runtime.delegate(Task(description="T"))
    agent.context.reset("[system]", "[user] T")
    assert agent.context.messages  # system + user seeded
    base = agent.context.estimate_prompt_tokens()
    assert base >= 1
    # Appending a turn raises the live estimate.
    agent.context.append({"role": "assistant", "content": "a" * 80})
    agent.context.append({"role": "tool", "content": "r" * 80, "tool_call_id": "x"})
    assert agent.context.estimate_prompt_tokens() > base
    # No observation message is ever part of the history.
    assert not any(
        isinstance(m.get("content"), str) and "Context Observation" in m["content"]
        for m in agent.context.messages
    )


@pytest.mark.asyncio
async def test_orchestrator_tool_allowlist_blocks_worker_tools(runtime: Runtime) -> None:
    """An orchestrator physically cannot call worker tools (code-enforced)."""
    root = runtime.delegate(Task(description="work", role=ORCHESTRATOR_ROLE))
    schema_names = {s["function"]["name"] for s in runtime.tool_registry.openai_schemas(role=ORCHESTRATOR_ROLE)}
    assert "delegate" in schema_names
    assert "report" in schema_names
    for worker in ("read", "write", "bash", "webfetch", "glob", "grep", "edit"):
        assert worker not in schema_names, f"orchestrator schema should hide {worker}"

    res = await runtime.tool_registry.execute("bash", "tc1", root, command="echo hi")
    assert "not allowed" in res.content
    assert "delegate" in res.content
    res2 = await runtime.tool_registry.execute("delegate", "tc2", root, description="sub")
    assert "not allowed" not in res2.content


@pytest.mark.asyncio
async def test_worker_role_has_full_tools(runtime: Runtime) -> None:
    """A normal (non-orchestrator) agent keeps the full toolset."""
    worker = runtime.delegate(Task(description="work", role=None))
    schema_names = {s["function"]["name"] for s in runtime.tool_registry.openai_schemas(role=None)}
    assert "read" in schema_names
    assert "bash" in schema_names
    result = await runtime.tool_registry.execute("read", "tc1", worker, path="x")
    assert "not allowed" not in result.content


def test_tools_for_role_mapping() -> None:
    assert tools_for_role(None) is None
    assert tools_for_role("other") is None
    assert tools_for_role(ORCHESTRATOR_ROLE) == ORCHESTRATOR_ALLOWED_TOOLS