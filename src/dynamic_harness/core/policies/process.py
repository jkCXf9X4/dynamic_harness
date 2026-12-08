"""Shell-safety policy as a composable policy object.

The ``bash`` tool's concurrency decision — which commands mutate state and
therefore need the workspace lock serialized — used to live as module
constants inside the tool. This policy owns a *hybrid* rule: a short, stable
read allowlist proves the common read commands lock-free, while everything
else defaults to locked because a shell line cannot be proven read-only. The
model can override the verdict per call with ``lock``. The policy also owns
shell-metacharacter detection and the leading-``cd`` prefix handling, so a
plugin host providing a guarded ``bash`` wrapper (one of the advertised MCP
bridge tools) applies the same safety decisions without importing the tool.

The policy is pure: it never acquires locks or spawns processes. The caller
decides what to do with the verdict (acquire the workspace lock / use a shell /
set the workdir).
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Literal


class BashSafetyPolicy:
    """Decides read-only-ness, shell-ness, and workdir for a bash command.

    Host-agnostic: an MCP ``bash`` wrapper reuses the exact same classification
    so a command the harness treats as read-only stays read-only on the host.
    """

    #: Short, stable read allowlist: commands with no workspace side effects.
    #: Deliberately tiny — anything not proven here defaults to ``mutate`` and
    #: the model can override with ``lock=false`` when it knows otherwise.
    READ_ONLY_COMMANDS: frozenset[str] = frozenset({
        "ls", "cat", "head", "tail", "pwd", "grep", "rg", "wc", "stat", "diff",
    })

    #: ``git`` subcommands that only inspect repository state.
    READ_ONLY_GIT_SUBCOMMANDS: frozenset[str] = frozenset({
        "status", "log", "diff", "show", "rev-parse",
    })

    #: Default per-call bash timeout, in milliseconds (advertised in the tool
    #: schema). Kept here so an MCP bash wrapper reuses the same value.
    DEFAULT_TIMEOUT_MS: int = 120_000

    #: Hard cap on a model-supplied per-call bash timeout. Without it a model
    #: that reads "command timed out" can escalate to an hour and block an
    #: agent — and, under the old code path, the whole repo lock — indefinitely.
    MAX_TIMEOUT_MS: int = 600_000

    #: How long a mutating command waits for the per-path workspace lock before
    #: returning a clean, retryable error instead of hanging behind another
    #: agent's long-running mutation.
    LOCK_WAIT_SECONDS: float = 30.0

    #: Shell metacharacters that require a shell to interpret (&&, ||, |, ;, <,
    #: >, backtick). A leading `cd <dir> &&` is handled separately and stripped
    #: before this check so a bare `cd X && ls` chain still funnels into the
    #: shell path.
    SHELL_META: re.Pattern[str] = re.compile(r"[|&;<>`]")

    #: Leading `cd <dir> && ` (or a bare `cd <dir>`). Captured as the working
    #: directory; the remainder is the command to run.
    LEADING_CD: re.Pattern[str] = re.compile(r"^\s*cd\s+(\S+)\s*(?:&&\s*)?")

    @classmethod
    def classify(cls, args: list[str]) -> Literal["read", "mutate"]:
        """Classify a command for locking.

        ``read`` means the command is on the short allowlist and takes no lock;
        everything else is ``mutate`` and serializes on the per-path workspace
        lock. An empty token list is treated as ``read`` here; callers use
        :meth:`requires_lock`, which treats it as locked.
        """
        if not args:
            return "read"
        base = Path(args[0]).name
        if base in cls.READ_ONLY_COMMANDS:
            return "read"
        if base == "git" and len(args) > 1 and args[1] in cls.READ_ONLY_GIT_SUBCOMMANDS:
            return "read"
        return "mutate"

    @classmethod
    def requires_lock(
        cls,
        command: str,
        args: list[str],
        lock: bool | None = None,
    ) -> bool:
        """Decide whether a bash call must take the workspace lock.

        An explicit ``lock`` override wins (``True`` forces, ``False`` skips —
        even for a shell line). Otherwise shell metacharacter commands are
        locked because a shell line cannot be proven read-only, an empty token
        list is locked because it is unparsable, and the short read allowlist
        is the only way to run lock-free.
        """
        if lock is True:
            return True
        if lock is False:
            return False
        if cls.needs_shell(command):
            return True
        if not args:
            return True
        return cls.classify(args) != "read"

    @classmethod
    def clamp_timeout(cls, timeout_ms: int | None) -> int:
        """Clamp a model-supplied timeout into ``(0, MAX_TIMEOUT_MS]``.

        Missing, non-numeric, or non-positive values fall back to the default.
        The upper clamp stops an agent from turning one command into an
        unbounded block (the old failure mode: timeout at 120 s -> the error
        told the model to pass a larger timeout -> it passed an hour).
        """
        if timeout_ms is None:
            return cls.DEFAULT_TIMEOUT_MS
        try:
            value = int(timeout_ms)
        except (TypeError, ValueError):
            return cls.DEFAULT_TIMEOUT_MS
        if value <= 0:
            return cls.DEFAULT_TIMEOUT_MS
        return min(value, cls.MAX_TIMEOUT_MS)

    @classmethod
    def needs_shell(cls, command: str) -> bool:
        """Shell operators present -> interpret via a shell so ``cd X && ...``,
        pipes, and chained commands run instead of a hard exec error."""
        return bool(cls.SHELL_META.search(command))

    @classmethod
    def resolve_workdir(cls, command: str, workdir: str | None) -> tuple[str, str | None]:
        """Pull a leading ``cd <dir> &&`` prefix into the working directory.

        Stripping it here means a common agent habit — ``cd /path && ls ...`` —
        stops failing as an ``exec`` ``[Errno 2] No such file or directory:
        'cd'`` error, which was churning the conversation prefix with identical
        repeated failures. Returns ``(command_without_cd, resolved_workdir)``.
        """
        m = cls.LEADING_CD.match(command or "")
        if not m:
            return command, (workdir or None)
        resolved = workdir or m.group(1)
        rest = (command[m.end():]).strip()
        if not rest:
            return "", resolved
        return rest, resolved