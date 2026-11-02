---
title: "Agent API Reference"
category: api
module: dynamic_harness.core.agent
class: Agent
summary: >
  The core agent class. One agent loop shared by all agents — receives a task,
  enters a tool-calling loop with the LLM, delegates to children, and terminates
  via report/escalate/fail.
related:
  - runtime.md
  - task.md
  - tools.md
  - ../breakdown/02-architecture/concepts/agent-lifecycle/README.md
---

# Agent

```python
from dynamic_harness.core.agent import Agent
```

The **Agent** is the core unit of execution. Every agent runs the same loop: receive a task, call tools via the LLM, delegate subtasks to children, verify results, and terminate. Agents are disposable — after `report()` they carry no state forward.

## Constructor

```python
Agent(
    agent_id: str,              # 12-char hex UUID
    task: Task,                 # The work this agent performs
    runtime: Runtime,           # Central orchestrator
    parent: Agent | None = None, # Parent agent (None for root)

    system_prompt: str | None = None,  # Override default AGENT_SYSTEM_PROMPT
    llm: LLMProvider | None = None,    # Per-agent provider (default: runtime.provider)
    model_info: ResolvedModel | None = None,  # Model this agent calls (default: runtime.model_info)
    safety_max_iterations: int = 500,  # Max turns before force-fail
    repeated_call_limit: int = 5,      # Repeated identical calls before force-fail
    safety_timeout_seconds: float | None = None,  # Optional wall-clock timeout
    active_turn_window: int = 50,      # Recent turns reported in Context Observation
    max_pruned_retained: int = 100,    # Pruned turns kept in memory for restore()
    delegate_nudge_threshold: int = 8, # Turns without delegating before a nudge fires
    delegate_nudge_attempts: int = 1,  # How many delegate-rarity nudges may fire
)
```

**Note:** Agents should be created via `runtime.delegate()` or `agent.delegate()` — never instantiated directly outside of tests. For runtime-spawned agents, the knobs are config-plumbed via the single `AgentPolicy` bundle: `delegate_nudge_threshold`/`delegate_nudge_attempts` (previously dormant in the runtime) are now delivered to the agent as constructor kwargs by `AgentPolicy.agent_ctor_kwargs()` — see `docs/api/policies.md`. `llm`/`model_info` are set by `runtime.delegate()` when the task carries a `model_profile`: the child is built on that profile's provider + model (via `ProviderRegistry.provider_for`) while every other agent keeps the runtime's provider.

### Properties

```python
agent.id: str                    # 12-char hex ID
agent.task: Task                 # The assigned task (status updates in place)
agent.parent: Agent | None       # Parent agent
agent.children: list[Agent]      # Child agents
agent.llm: LLMProvider | None    # LLM this agent calls (runtime's, or the profile's)
agent.model_info: ResolvedModel  # The fully resolved model this agent calls
agent.guidelines: str            # AGENT_SYSTEM_PROMPT text
```

## Policies the Agent Delegates To

The loop's mechanically-enforced decisions live in the host-agnostic
`core/policies/` package (the same decision layer an MCP host would reuse)
rather than inline in `Agent`. The agent owns/uses:

- `LoopGuard` (`core/policies/loop_guard.py`) — repeated-call / near-identical
  loop detection and the nudge→fail recovery ladder.
- `RetryPolicy` (`core/policies/retry.py`) — per-failure-class LLM retry /
  backoff: `_llm_call_with_retry` drives the loop and asks `RetryPolicy` for
  each classification, delay, and drop-session-pin decision. A gateway
  total-time timeout (504 `gateway_timeout`) or a `call_timeout_seconds`
  deadline hit is retried **shrunk**, not resent unchanged: the oldest
  committed turns are pruned down to `gateway_timeout_prompt_budget`
  estimated tokens (a `COMPRESSION` activity event with
  `trigger: "gateway_timeout_retry"` marks it; pruned turns stay restorable)
  and the retry's generation is capped at `gateway_timeout_max_tokens`.
- `TimeoutPolicy` / `TokenBudgetPolicy` (`core/policies/budget.py`) — the
  whole-run wall clock and the total-token hard cap.
- `NudgePolicy` (`core/policies/nudge.py`) — the delegate-rarity and
  low-iteration soft notices.
- `ContextFillPolicy` (`core/policies/context.py`) — the per-agent
  context-fill escalation ladder: when the live-context estimate (what the next
  provider call will send) reaches its threshold, one non-fatal warning tells
  the agent to `prune` / `compress` (see `request_compaction()` below); at the
  hard auto-compact threshold the directive instead sets the run loop's
  compaction event, so the context is LLM-compressed before the fat call.
- `ToolPermissionPolicy` (`core/policies/permissions.py`) — agent-state
  eligibility gates (killable / conversable / resumable).
- `ResumePlanner` (`core/policies/heal.py`) — the parent-driven `resume` ladder's
  decision half (strategy validation, rot refusal, layer ordering).

For the full inventory see `docs/api/policies.md`. The runtime's single
`AgentPolicy` bundle feeds these knobs into each spawned agent (
`docs/api/runtime.md`).

## Execution

### `async run() -> None`

The main entry point. Runs the agent to completion:

1. Formats the task description (with optional `[ROLE]` tag)
2. Prepares messages: system prompt + user message
3. Enters `_run_loop()` — the tool-calling loop
4. Terminates when `report()`, `escalate()`, or `fail()` is called

**No-LLM mode:** If `runtime._llm` is `None`, the agent immediately calls `fail()` with `"No LLM provider configured"`.

```python
agent = runtime.delegate(Task(description="Read foo.py and count lines"))
await agent.run()
# agent.task.status == TaskStatus.completed
```

### `async _run_loop() -> None`

The core tool-calling loop. Not called directly — invoked by `run()`.

Each iteration:
1. Appends a **Context Observation** (turn count, message count, token estimate)
2. Calls `llm.generate_with_tools(messages, tools)`
3. If the response has tool calls: executes them via `ToolRegistry.execute()`, feeds results back
4. If the response has no tool calls: treats content as the report summary —
   unless streamed children are still running (`stream_children=True`), in which
   case the turn is a wait: the content is committed to context and the loop
   harvests the next settling child instead of reporting (a final report would
   cancel the in-flight children the agent is waiting for)
5. Safety checks: max iterations, repeated-call detection

### `async continue_with_input(user_message: str) -> None`

Resume an agent with new input. Appends a user message and re-enters the tool loop.

```python
# After agent completes, use converse to ask follow-up
await completed_agent.continue_with_input("What about the error handling in main.py?")
```

### `request_compaction() -> None`

Ask the agent to compact its context at its next safe point. The run loop
performs the actual LLM summarization at the top of its next iteration — after
queued user input is drained, before the next provider call — so an in-flight
turn is never raced and the compressed summary becomes the context the next
LLM call sees. This is the programmatic seam behind the CLI `/compact` command,
which calls it on the top (root) agent so the operator can force a long run to
compress its context without waiting for the model to choose the `compress`
tool on its own. The context-fill policy's auto-compact escalation sets the
same event reactively: when an agent's live-context estimate crosses
`context_auto_compact_tokens`, its reactive directive carries
`action="compact"` and the shared applier sets the event on THAT agent (see
`core/policies/context.py`). A no-op (context too small / no LLM) is silently skipped at
the safe point; a request left pending while the agent is idle is honored if
the root is later continued (interactive REPL keeps the same root).

## Delegation

### `delegate(description, agent_type=None, role=None, system_prompt=None, **metadata) -> Agent`

Create a child agent for a subtask. Returns immediately — the child is NOT run yet.

```python
child = agent.delegate(
    description="You are a Security Auditor. Run bandit on src/ and report HIGH severity findings.",
    role="Security Auditor",
)
await child.run()
```

The child's `Task` is created with `parent_id=agent.task.id`. The child is added to `agent.children` and registered in the runtime's task graph.

## Termination Methods

All three set the task status and deliver the event to the Runtime.

### `report(payload: ReportPayload) -> None`

Signals successful completion. The Runtime saves an artifact + commit.

```python
agent.report(ReportPayload(
    task_id=agent.task.id,
    summary="Found 3 HIGH-severity issues in auth.py",
    artifact_ids=["/tmp/security_findings.json"],
    confidence=0.9,
))
```

### `escalate(issue: str, **context) -> None`

Escalate to parent when blocked. Task status → `escalated`.

```python
agent.escalate("Cannot access auth.py: Permission denied", file="src/auth.py")
```

### `fail(error: str, trace: str | None = None) -> None`

Report irrecoverable failure. Task status → `failed`.

```python
agent.fail("Required dependency 'bandit' is not installed")
```

## Budget

### `request_more_budget(current_usage: int, requested: int, reason: str) -> None`

Signal the runtime that the agent needs more token budget.

## Safety Invariants

| Mechanism | Default | Behavior on Violation |
|-----------|---------|----------------------|
| `safety_max_iterations` | 500 | `fail()` with safety limit message |
| `repeated_call_limit` | 5 | `fail()` if 5 identical tool call batches in a row |
| Context observation | Every turn | Informs LLM about turn/message/token counts |

## AGENT_SYSTEM_PROMPT

The `AGENT_SYSTEM_PROMPT` constant defines the mandatory workflow all agents follow:

```
ANALYZE → DECOMPOSE → DELEGATE → VERIFY → SYNTHESIZE → TERMINATE
```

Key rules enforced in the prompt:
- **Decompose first, act second** — never call tools before planning
- **Delegate aggressively** — 2+ tool calls → delegate to sub-agent
- **Verify before synthesizing** — read child artifacts, confirm they exist
- **Communicate compactly** — lead with the result; default one short paragraph or ≤3 bullets
- **Context health** — compress at 50+ messages, delegate at 5–15 turns
- **Artifact-driven communication** — write findings to disk, reference by path

See `../breakdown/02-architecture/methodology/README.md` for the full detailed methodology.

## Public State

```python
agent.context                 # AgentContext — turn/prune/restore/compress state
agent.context.messages        # Conversation history (list[dict])
agent.outcome                 # AgentOutcome — report | failure | escalation
agent.last_report             # ReportPayload | None — set on terminal report()
agent.last_failure            # Failure | None — set on terminal fail()
agent.last_escalation         # Escalation | None — set on escalate()
agent.message_count           # int — messages in this agent's context
agent.iteration_count         # int — LLM iterations executed
```

Full agent lifecycle details in `../breakdown/02-architecture/concepts/agent-lifecycle/README.md`.