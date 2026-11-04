"""Offline crossed-mode checks for the unified command-line entrypoint.

Each row travels through ``main.parse_args`` into a real ``MergeGate`` run
with an injected benchmark evaluator.  This proves that provider choice does
not alter static/dynamic gate semantics, while avoiding credentials, network
calls, or a target repository.
"""

import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(ROOT))

import main as entrypoint  # noqa: E402
from dynamic_metrics.runner import DynamicEvaluation  # noqa: E402
from merge_gate.gate import CommandResult, MergeGate  # noqa: E402


def check(label: str, condition: bool) -> None:
    if not condition:
        raise AssertionError(label)
    print(" PASS", label)


class StaticPassingGate(MergeGate):
    """A gate whose repository phases pass without starting any process."""

    def _is_dirty(self): return False
    def _rebase_onto_integration(self): return True
    def _out_of_scope_paths(self): return []
    def _capture_patch_and_check_duplicate(self): return False
    def _compute_penalty(self, target): return 100.0 if target == self._integration_target() else 90.0
    def _build(self): return CommandResult(0)
    def _test(self): return CommandResult(0)
    def _fast_forward_merge(self): return True


class RecordingEvaluator:
    def __init__(self):
        self.calls = 0

    def evaluate(self, baseline, candidate, artifact_dir):
        self.calls += 1
        return DynamicEvaluation(
            profile="offline", available=True, comparable=True,
            dynamic_penalty=0.0, artifact_dir=str(artifact_dir),
            comparison={"source": "offline-unified-mode-matrix"},
        )


def parse(provider: str, mode: str, root: Path):
    old_argv = sys.argv
    try:
        sys.argv = [
            "main.py", "--repo", str(root / "source"),
            "--work-root", str(root / "work"),
            "--build-cmd", "echo build", "--test-cmd", "echo test",
            "--provider", provider, "--dynamic-mode", mode,
        ]
        return entrypoint.parse_args()
    finally:
        sys.argv = old_argv


def run_gate(cfg, root: Path, evaluator: RecordingEvaluator):
    repo, worktree = root / "repo", root / "worktree"
    repo.mkdir(parents=True)
    worktree.mkdir(parents=True)
    return StaticPassingGate(
        worktree=worktree, repo_root=repo, target_subdir=".",
        thresholds={}, build_cmd=["offline-build"], test_cmd=["offline-test"],
        integration_branch="refactor/offline",
        dynamic_config={
            "dynamic_mode": cfg.dynamic_mode,
            "dynamic_artifact_dir": str(root / "benchmark-artifacts"),
        },
        dynamic_evaluator=evaluator,
    ).run()


def main() -> None:
    rows = (
        # Provider, dynamic mode, expected role models, expected evaluator calls.
        ("subscription", "off", "claude-opus-5", 0),
        ("subscription", "enforce", "claude-opus-5", 1),
        ("openrouter", "off", "anthropic/claude-opus-5", 0),
        ("openrouter", "enforce", "anthropic/claude-opus-5", 1),
        ("anthropic", "observe", "claude-opus-4-7", 1),
        ("deepseek", "enforce", "deepseek-v4-pro", 1),
    )
    with tempfile.TemporaryDirectory() as temporary:
        base = Path(temporary)
        for provider, mode, expected_orchestrator, expected_calls in rows:
            row_root = base / f"{provider}-{mode}"
            cfg = parse(provider, mode, row_root)
            check(
                f"{provider}+{mode} survives CLI parsing with its provider model",
                cfg.api_provider == provider
                and cfg.dynamic_mode == mode
                and cfg.orchestrator_model == expected_orchestrator,
            )
            if provider == "subscription":
                check(
                    f"{provider}+{mode} retains OAuth-safe CLI isolation",
                    cfg.effective_api_key_env == "" and "--safe-mode" in cfg.agent_cli_extra_args,
                )
            if provider == "openrouter":
                check(
                    f"{provider}+{mode} selects its API key boundary",
                    cfg.effective_api_key_env == "OPENROUTER_API_KEY"
                    and cfg.effective_api_base_url == "https://openrouter.ai/api",
                )
            if provider == "deepseek":
                check(
                    "deepseek+enforce retains the worker-specific 1M model",
                    cfg.agent_model == "deepseek-v4-pro[1m]",
                )

            evaluator = RecordingEvaluator()
            result = run_gate(cfg, row_root, evaluator)
            check(
                f"{provider}+{mode} reaches the matching static/dynamic gate path",
                result.success and result.merged and evaluator.calls == expected_calls,
            )
            if mode == "off":
                check(
                    f"{provider}+off remains a static-only acceptance",
                    result.dynamic_available is False and result.dynamic_penalty == 0.0,
                )
            else:
                check(
                    f"{provider}+{mode} archives a comparable benchmark result",
                    result.dynamic_available and result.dynamic_comparable
                    and result.dynamic_comparison["source"] == "offline-unified-mode-matrix",
                )

    print("ALL unified mode-matrix checks PASSED")


if __name__ == "__main__":
    main()
