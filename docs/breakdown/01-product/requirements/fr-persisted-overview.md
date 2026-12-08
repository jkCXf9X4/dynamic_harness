---
id: INFO-017
type: info
title: "FR-2. Persisted overview"
summary: >
  Every run writes a continuously-refreshed overview to the run root (the parent
  of artifacts/, repo/, and traces/).
date: 2026-09-23
status: current
---

# FR-2. Persisted overview

Every run writes a continuously-refreshed overview to the **run root** (the
parent of `artifacts/`, `repo/`, and `traces/`):

- **FR-2.1** `agents.txt` — plain-text agent tree (id, status, description,
  the profile/model the agent runs on, messages, token usage; live agents with
  their last activity and its age), rewritten on a fixed ≈3 s heartbeat while a
  run is live (plus on terminal events and at shutdown). Watchable with
  `tail -f`.
- **FR-2.2** `agent_tree.json` — same tree as structured JSON for machine use.
- **FR-2.3** `stats.json` — aggregate agent/commit/token counts (+ write
  timestamp).
- **FR-2.4** `events.jsonl` — append-only structured event stream
  (report/failure/escalation/activity).
- **FR-2.5** `index.jsonl` — flat artifact to agent/task/path map, written
  after the run when artifacts exist.

## Related

- `INFO-014` — why the CLI is minimal and prompt-only
- `INFO-026` — pipelines and long jobs built on the persisted overview
