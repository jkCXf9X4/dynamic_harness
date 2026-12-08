from __future__ import annotations

import argparse
import functools
import tempfile
from datetime import datetime
from pathlib import Path
from uuid import uuid4

from dotenv import load_dotenv

from ..config import load_harness_config
from ..core.runtime import Runtime
from ..llm.registry import ProviderRegistry


def default_workspace_base() -> Path:
    return Path.cwd() / ".dynamic-harness"


@functools.lru_cache(maxsize=1)
def workspace_dir() -> Path:
    ts = datetime.now().strftime("%y%m%d_%H%M%S")
    tmp_id = uuid4().hex[:4]
    return default_workspace_base() / f"{ts}_{tmp_id}"


def find_run_checkpoint(agent_id: str) -> Path | None:
    """Locate a prior run's checkpoint dir by agent id under the default base.

    Every CLI process gets a fresh timestamped workspace, so ``--resume <id>``
    from the same directory cannot otherwise see an earlier run's state.
    """
    base = default_workspace_base()
    if not base.is_dir():
        return None
    hits = [
        d
        for d in base.glob("*/checkpoints")
        if (d / f"{agent_id}.json").is_file()
    ]
    if not hits:
        return None
    return max(hits, key=lambda d: (d / f"{agent_id}.json").stat().st_mtime)


def build_runtime(args: argparse.Namespace) -> Runtime:
    if args.temp:
        artifact_root = Path(args.artifact_dir) if args.artifact_dir else Path(tempfile.mkdtemp())
        repo_root = Path(args.repo_dir) if args.repo_dir else Path(tempfile.mkdtemp())
        trace_root = None
        checkpoint_root = None
    else:
        base = workspace_dir()
        artifact_root = Path(args.artifact_dir) if args.artifact_dir else base / "artifacts"
        repo_root = Path(args.repo_dir) if args.repo_dir else base / "repo"
        trace_root = base / "traces"
        checkpoint_root = base / "checkpoints"
        base.mkdir(parents=True, exist_ok=True)
        artifact_root.mkdir(parents=True, exist_ok=True)
        repo_root.mkdir(parents=True, exist_ok=True)

    # Point a fresh process at a previous run's persisted state. An explicit
    # --checkpoint-dir wins; otherwise --resume discovers the earlier run under
    # the default base and reuses its artifacts/repo as well.
    checkpoint_dir = getattr(args, "checkpoint_dir", None)
    resume_id = getattr(args, "resume", None)
    discovered = None if args.temp or checkpoint_dir or not resume_id else find_run_checkpoint(resume_id)
    if checkpoint_dir:
        checkpoint_root = Path(checkpoint_dir)
    elif discovered is not None:
        checkpoint_root = discovered
        run_root = discovered.parent
        if not args.artifact_dir:
            artifact_root = run_root / "artifacts"
            artifact_root.mkdir(parents=True, exist_ok=True)
        if not args.repo_dir:
            repo_root = run_root / "repo"
            repo_root.mkdir(parents=True, exist_ok=True)
        trace_root = run_root / "traces"

    config = load_harness_config(getattr(args, "config", None))
    # The registry resolves the active model (``--model``/``--provider``
    # override the config) and owns provider construction + credentials, so
    # the four construction sites stop duplicating ``OpenAIProvider`` wiring.
    registry = ProviderRegistry.from_config(
        config,
        model_ref=args.model,
        provider=getattr(args, "provider", None),
        api_key=args.api_key,
        base_url=args.base_url,
    )
    rt = Runtime(
        artifact_root=artifact_root,
        repo_root=repo_root,
        trace_root=trace_root,
        checkpoint_root=checkpoint_root,
        config=config,
        provider_registry=registry,
    )

    load_dotenv()
    api_key = args.api_key or registry.api_key_for(registry.active_provider_id)
    if api_key:
        rt.set_llm(registry.select())
    return rt
