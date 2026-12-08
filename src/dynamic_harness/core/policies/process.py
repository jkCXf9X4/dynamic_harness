"""Shell-safety policy as a composable policy object.

The ``bash`` tool's concurrency decision — which commands mutate state and
therefore need the global repo lock serialized — used to live as module
constants inside the tool. This policy owns that classification, plus the
shell-metacharacter detection and the leading-``cd`` prefix handling, so a
plugin host providing a guarded ``bash`` wrapper (one of the advertised MCP
bridge tools) applies the same safety decisions without importing the tool.

The policy is pure: it never acquires locks or spawns processes. The caller
decides what to do with the verdict (acquire the repo lock / use a shell / set
the workdir).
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

    #: Commands that only read, so no repo lock is needed.
    READ_ONLY_COMMANDS: frozenset[str] = frozenset({
        # file/text inspection
        "ls", "cat", "head", "tail", "less", "more", "nl", "tac", "od",
        "xxd", "hexdump", "file", "stat", "du", "df", "tree", "pwd",
        "realpath", "readlink", "basename", "dirname", "which", "wc",
        "sort", "uniq", "diff", "cmp", "comm", "cut", "paste", "tr",
        "column", "fold", "expand", "grep", "find", "rg", "ag", "fd",
        "fzf", "bat", "exa", "eza", "zcat", "zgrep", "strings", "jq", "yq",
        "md5sum", "sha256sum", "cksum",
        # process / environment observation
        "ps", "pgrep", "kill", "pkill", "sleep", "test", "printf",
        "date", "uname", "id", "whoami", "hostname", "echo", "env",
        "printenv",
        # script runners (no reliable static write signal)
        "python3", "python",
    })

    READ_ONLY_GIT_SUBCOMMANDS: frozenset[str] = frozenset({
        "status", "log", "show", "diff", "branch", "config", "stash", "blame",
        "rev-parse",
    })

    #: Build/test/install commands. They write artifacts (caches, build dirs,
    #: installed packages) but must NOT take the workspace write lock: holding
    #: it for the whole lifetime of a slow build is exactly what serialized the
    #: whole agent tree behind one command. They are treated as ``build`` and
    #: run lock-free; the per-path write lock is reserved for genuine source
    #: mutations (git commit, rm, mv, sed -i, ...).
    BUILD_COMMANDS: frozenset[str] = frozenset({
        "pytest", "py.test", "tox", "nox", "coverage",
        "pip", "pip3", "uv", "poetry", "pipenv", "conda", "mamba",
        "npm", "npx", "yarn", "pnpm", "bun",
        "make", "cmake", "ninja", "meson", "bazel",
        "cargo", "rustc", "go", "mvn", "mvnw", "gradle", "gradlew",
        "tsc", "vite", "webpack", "esbuild", "rollup",
        "ruff", "black", "isort", "mypy", "flake8",
        "gcc", "g++", "clang", "clang++", "ld",
        # linters / formatters / test runners
        "eslint", "prettier", "biome", "stylelint", "jest", "vitest",
        "mocha", "ava", "playwright", "cypress", "phpunit", "rspec", "rake",
        "dotnet", "swift", "xcodebuild", "gofmt", "gofumpt", "shellcheck",
        "hadolint", "yamllint", "markdownlint", "pre-commit",
        "golangci-lint", "composer", "bundle", "gem", "sbt", "lein", "stack",
        "cabal", "ghc", "dune", "opam", "mix",
        # package managers (system/global, not the working tree)
        "apt", "apt-get", "dnf", "yum", "pacman", "brew", "apk", "snap",
        "flatpak", "nix",
    })

    #: Network clients that do not, on their own, coordinate local source
    #: writes. They run lock-free (like build commands): a slow download must
    #: not hold a directory's write lock. Caveat: ``curl -o file`` / ``wget`` /
    #: ``scp`` / ``rsync`` download locally, yet still run unlocked — the
    #: accepted cost of a simple name-based rule (use a file tool or a mutating
    #: wrapper when coordination matters).
    NETWORK_COMMANDS: frozenset[str] = frozenset({
        "curl", "wget", "rsync", "scp", "sftp", "ftp", "ssh", "telnet",
        "nc", "netcat", "ping", "traceroute", "mtr", "dig", "nslookup",
        "host", "whois", "http", "https", "xh", "aria2c",
        # infra / cloud CLIs (act on remote systems; no cwd lock)
        "docker", "podman", "docker-compose", "terraform", "kubectl", "helm",
        "aws", "gcloud", "az",
    })

    #: ``git`` subcommands that are network-bound (and may be slow). Treated as
    #: network/lock-free for the same reason as ``curl``: a slow fetch must not
    #: hold a directory's write lock.
    NETWORK_GIT_SUBCOMMANDS: frozenset[str] = frozenset({
        "fetch", "pull", "clone",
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
    def classify(cls, args: list[str]) -> Literal["read", "build", "network", "mutate"]:
        """Classify a command for locking: ``read`` / ``build`` / ``network``
        take no lock (they do not coordinate local source mutations), while
        ``mutate`` serializes on the per-path workspace lock."""
        if not args:
            return "read"
        base = Path(args[0]).name
        if base in cls.READ_ONLY_COMMANDS:
            return "read"
        if base == "git" and len(args) > 1 and args[1] in cls.READ_ONLY_GIT_SUBCOMMANDS:
            return "read"
        if base == "git" and len(args) > 1 and args[1] in cls.NETWORK_GIT_SUBCOMMANDS:
            return "network"
        if base in cls.BUILD_COMMANDS:
            return "build"
        if base in cls.NETWORK_COMMANDS:
            return "network"
        return "mutate"

    @classmethod
    def is_read_only(cls, args: list[str]) -> bool:
        """Heuristic: does this command only read?"""
        return cls.classify(args) == "read"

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