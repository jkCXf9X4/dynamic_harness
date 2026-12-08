"""Shell-safety policy as a composable policy object.

The ``bash`` tool's concurrency decision — which commands mutate the working
tree and therefore need the workspace lock serialized — lives here as a
composable policy. The rule is deliberately *fail-open*: only commands whose
head is a known writer take the lock. Everything else — reads, builds, tests,
installs, network calls, and any command the harness does not recognize — runs
lock-free, so parallel agents stay unblocked. The model can override the verdict
per call with ``lock`` (``true`` forces serialization, ``false`` suppresses a
suspected writer). The policy also owns shell-metacharacter detection and the
leading-``cd`` prefix handling, so a plugin host providing a guarded ``bash``
wrapper (one of the advertised MCP bridge tools) applies the same safety
decisions without importing the tool.

The fail-open miss is deliberate: unrecognized writes such as ``find -delete``,
``sort -o f``, or ``echo x > f`` run unlocked because their command head is not
a known mutator. Callers that need such a write serialized pass ``lock=true``.

The policy is pure: it never acquires locks or spawns processes. The caller
decides what to do with the verdict (acquire the workspace lock / use a shell /
set the workdir).
"""

from __future__ import annotations

import re
import shlex
from pathlib import Path
from typing import Literal


class BashSafetyPolicy:
    """Decides mutating-ness, shell-ness, and workdir for a bash command.

    Host-agnostic: an MCP ``bash`` wrapper reuses the exact same classification
    so a command the harness treats as read-only stays lock-free on the host.

    Fail-open by design: only a recognized writer (see ``MUTATING_COMMANDS`` /
    ``MUTATING_GIT_SUBCOMMANDS``) takes the workspace lock. An unrecognized
    write runs unlocked; pass ``lock=true`` to serialize it.
    """

    #: Command heads that are known to mutate the working tree. This is the
    #: *only* set that takes the lock: a command whose basename is absent runs
    #: lock-free, so builds, tests, and network calls never block siblings.
    MUTATING_COMMANDS: frozenset[str] = frozenset({
        "rm", "rmdir", "mv", "cp", "mkdir", "touch", "chmod", "chown", "chgrp",
        "ln", "truncate", "dd", "tee", "sed", "patch", "tar", "unzip", "gunzip",
    })

    #: ``git`` subcommands that write to the repository. A ``git`` command whose
    #: subcommand is absent (status, log, diff, …) runs lock-free.
    MUTATING_GIT_SUBCOMMANDS: frozenset[str] = frozenset({
        "add", "am", "apply", "branch", "checkout", "cherry-pick", "clean",
        "clone", "commit", "config", "fetch", "init", "merge", "mv", "pull",
        "push", "rebase", "reset", "restore", "revert", "rm", "stash",
        "submodule", "switch", "tag", "worktree",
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

    #: Shell-chain separators: each segment is classified independently so a
    #: suspected writer anywhere in the chain takes the lock. Redirects (`>`)
    #: are NOT separators — `echo x > f` stays one segment and is lock-free
    #: (the deliberate fail-open miss).
    SEGMENT_SEP: re.Pattern[str] = re.compile(r"[|&;\n]+")

    #: Leading environment assignments (`NAME=value`) before the real command
    #: word, e.g. `FOO=1 rm -rf x` must classify as `rm`.
    ENV_ASSIGN: re.Pattern[str] = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")

    @classmethod
    def classify(cls, args: list[str]) -> Literal["read", "mutate"]:
        """Classify a command for locking.

        ``mutate`` means the command head is a recognized writer and takes the
        per-path workspace lock; everything else — including an empty token
        list — is ``read`` and runs lock-free (fail-open).
        """
        if not args:
            return "read"
        base = Path(args[0]).name
        if base in cls.MUTATING_COMMANDS:
            return "mutate"
        if base == "git" and len(args) > 1 and args[1] in cls.MUTATING_GIT_SUBCOMMANDS:
            return "mutate"
        return "read"

    @classmethod
    def requires_lock(
        cls,
        command: str,
        args: list[str],
        lock: bool | None = None,
    ) -> bool:
        """Decide whether a bash call must take the workspace lock.

        An explicit ``lock`` override wins (``True`` forces, ``False`` skips —
        even for a shell line). Otherwise every shell segment of ``command`` is
        classified independently: the call locks iff some segment's command
        head is a recognized writer. Leading ``NAME=value`` env assignments are
        dropped before classification. Shell metacharacters, redirects, pipes,
        and unparsable segments do NOT force a lock by themselves; an
        unrecognized write runs unlocked (pass ``lock=true`` to serialize it).
        An empty command is lock-free.
        """
        if lock is True:
            return True
        if lock is False:
            return False
        if not command:
            return False
        for segment in cls.SEGMENT_SEP.split(command):
            if not segment.strip():
                continue
            try:
                tokens = shlex.split(segment)
            except ValueError:
                # One bad quote must not hide a suspected writer: fall back to
                # a plain whitespace split and classify the head anyway.
                tokens = segment.split()
            tokens = cls._strip_env_assignments(tokens)
            if cls.classify(tokens) == "mutate":
                return True
        return False

    @classmethod
    def _strip_env_assignments(cls, tokens: list[str]) -> list[str]:
        """Drop leading ``NAME=value`` tokens before the real command word."""
        index = 0
        while index < len(tokens) and cls.ENV_ASSIGN.match(tokens[index]):
            index += 1
        return tokens[index:]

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
