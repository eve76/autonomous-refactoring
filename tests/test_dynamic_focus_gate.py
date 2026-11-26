"""Offline checks for dynamic-focus candidate evaluation and winner merge.

Uses a throwaway git repository, a fake benchmark side (no Go/Bazel/database
process), and stubbed build/test/static phases.
"""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from coordination import issue_history  # noqa: E402
from dynamic_metrics.runner import DynamicBenchmarkRunner, DynamicEvaluation  # noqa: E402
from merge_gate.focus import FocusCandidateGate, FocusIntegrityError, protected_paths  # noqa: E402
from merge_gate.gate import CommandResult  # noqa: E402

URL_ENV = "FOCUS_GATE_TEST_URL"


def git(cwd, *args):
    return subprocess.run(["git", *args], cwd=str(cwd), check=True,
                          capture_output=True, text=True).stdout.strip()


def ferret_comparison(ns_ratio, bytes_ratio=1.0):
    return {"comparisons": [
        {"status": "available", "key": {"case_name": "BenchmarkFind/ferretdb/A"},
         "ns_per_op_ratio": ns_ratio, "bytes_per_op_ratio": bytes_ratio,
         "candidate_ns_per_op_mean": 100.0 * ns_ratio, "candidate_bytes_per_op_mean": 10.0},
        {"status": "available", "key": {"case_name": "BenchmarkInsert/ferretdb/B"},
         "ns_per_op_ratio": ns_ratio, "bytes_per_op_ratio": bytes_ratio,
         "candidate_ns_per_op_mean": 200.0 * ns_ratio, "candidate_bytes_per_op_mean": 20.0},
    ]}


class FakeRunner(DynamicBenchmarkRunner):
    """Real promotion/pointer logic; benchmark measurement is scripted."""

    def __init__(self, config, outcome):
        super().__init__(config)
        self.outcome = outcome  # (available, comparable, candidate_available, ratio)
        self.calls = []

    def initialize_baseline(self, *args, **kwargs):  # must never run during a round
        raise AssertionError("baseline re-measured")

    def evaluate(self, baseline_root, candidate_root, artifact_dir):
        available, comparable, candidate_available, ratio = self.outcome
        self.calls.append(Path(artifact_dir))
        candidate_dir = Path(artifact_dir) / "candidate"
        candidate_dir.mkdir(parents=True, exist_ok=True)
        return DynamicEvaluation(
            "ferretdb", available, comparable, reason="" if available else "boom",
            artifact_dir=str(artifact_dir),
            comparison=ferret_comparison(ratio) if comparable else None,
            candidate_available=candidate_available,
            baseline_commit=self._git_commit(baseline_root),
            candidate_commit=self._git_commit(candidate_root),
            candidate_artifact_dir=str(candidate_dir),
        )


class StubGate(FocusCandidateGate):
    build_rc = 0
    test_rc = 0
    static_after = 100.0
    built = 0

    def _build(self):
        type(self).built += 1
        return CommandResult(self.build_rc)

    def _test(self):
        return CommandResult(self.test_rc)

    def _compute_penalty(self, target):
        return self.static_after


class FocusGateTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        self.repo = root / "repo"
        (self.repo / "src").mkdir(parents=True)
        (self.repo / "src" / "a.go").write_text("package a\n")
        (self.repo / "src" / "a_test.go").write_text("package a\n")
        git(self.repo, "init", "-q", "-b", "main")
        git(self.repo, "config", "user.email", "t@example.invalid")
        git(self.repo, "config", "user.name", "t")
        git(self.repo, "add", ".")
        git(self.repo, "commit", "-qm", "base")
        git(self.repo, "checkout", "-qb", "run/focus")
        self.baseline = git(self.repo, "rev-parse", "HEAD")
        self.wt = root / "PROG_1"
        git(self.repo, "worktree", "add", "-q", "-b", "feature/PROG_1", str(self.wt), "run/focus")
        for key in ("user.email", "user.name"):
            git(self.wt, "config", key, "t")
        self.results = root / "results"
        self.initial = self.results / "benchmarks" / "initial_baseline"
        self.initial.mkdir(parents=True)
        self.state = self.results / "dynamic_baseline.json"
        self.state.write_text(json.dumps({
            "version": 1, "profile": "ferretdb", "commit": self.baseline, "repetitions": 7,
            "measurement_dir": str(self.initial), "targets": [],
        }))
        self.history_dir = self.results / "issues"
        os.environ[URL_ENV] = "postgres://offline-placeholder"
        self.addCleanup(os.environ.pop, URL_ENV, None)
        StubGate.build_rc = StubGate.test_rc = 0
        StubGate.static_after = 100.0
        StubGate.built = 0

    def commit(self, name="a.go", text="package a // faster\n", worktree=None):
        wt = worktree or self.wt
        (wt / "src" / name).write_text(text)
        git(wt, "commit", "-qam", f"change {name}")
        return git(wt, "rev-parse", "HEAD")

    def gate(self, outcome=(True, True, True, 0.9), worktree=None):
        config = {
            "dynamic_mode": "dynamic-focus", "dynamic_repetitions": 7,
            "dynamic_weights": {"ferretdb_ns_per_op": 0.7, "ferretdb_bytes_per_op": 0.3},
            "dynamic_ferretdb_url_env": URL_ENV, "production_profile": "ferretdb",
            "dynamic_baseline_state_path": str(self.state),
        }
        self.runner = FakeRunner(config, outcome)
        return StubGate(
            worktree=worktree or self.wt, repo_root=self.repo, target_subdir="src",
            thresholds={}, build_cmd=["build"], test_cmd=["test"],
            integration_branch="run/focus", agent_id="PROG_1", issue_id="ISSUE-0001",
            issue_history_dir=self.history_dir, dynamic_config=config,
            dynamic_evaluator=self.runner, profile="ferretdb",
        )

    def evaluate(self, gate, commit, cid="C1"):
        return gate.evaluate_candidate(
            candidate_id=cid, round_number=1, baseline_commit=self.baseline,
            candidate_commit=commit, static_before=100.0,
            artifact_dir=self.results / "benchmarks" / "focus" / cid,
        )

    def pointer(self):
        return json.loads(self.state.read_text())

    def test_eligible_candidate_is_not_merged_or_promoted(self):
        commit = self.commit()
        result = self.evaluate(self.gate(), commit)
        self.assertEqual(result["status"], "eligible")
        self.assertAlmostEqual(result["dynamic_score"], 0.7 * 100 * (1 - 1 / 0.9))
        self.assertAlmostEqual(result["total_after"], 10.0 + result["dynamic_score"])
        self.assertEqual(git(self.repo, "rev-parse", "run/focus"), self.baseline)
        self.assertEqual(self.pointer()["commit"], self.baseline)
        records = issue_history.load(issue_history.history_path(self.history_dir, "ISSUE-0001"))
        self.assertEqual([r["outcome"] for r in records], ["focus_eligible"])
        self.assertEqual(len(self.runner.calls), 1)

    def test_positive_dynamic_still_measures_static_and_can_win_on_static(self):
        StubGate.static_after = 80.0
        result = self.evaluate(self.gate((True, True, True, 1.001)), self.commit())
        self.assertGreater(result["dynamic_score"], 0)
        self.assertEqual(result["static_after"], 80.0)
        self.assertEqual(result["status"], "eligible")

    def test_merge_selected_is_idempotent_and_keeps_original_baseline(self):
        commit = self.commit()
        gate = self.gate()
        result = self.evaluate(gate, commit)
        evaluation = DynamicEvaluation(**result["dynamic_evaluation"])
        self.assertEqual(gate.merge_selected(baseline_commit=self.baseline,
                                             candidate_commit=commit, evaluation=evaluation), "merged")
        self.assertEqual(git(self.repo, "rev-parse", "run/focus"), commit)
        self.assertEqual(self.pointer()["commit"], commit)
        self.assertEqual(self.pointer()["measurement_dir"], evaluation.candidate_artifact_dir)
        self.assertTrue(self.initial.is_dir())
        self.assertEqual(gate.merge_selected(baseline_commit=self.baseline,
                                             candidate_commit=commit, evaluation=evaluation),
                         "already_promoted")

    def test_merge_recovers_git_merged_but_unpromoted(self):
        commit = self.commit()
        gate = self.gate()
        evaluation = DynamicEvaluation(**self.evaluate(gate, commit)["dynamic_evaluation"])
        git(self.repo, "merge", "-q", "--ff-only", commit)
        self.assertEqual(gate.merge_selected(baseline_commit=self.baseline,
                                             candidate_commit=commit, evaluation=evaluation), "promoted")
        self.assertEqual(self.pointer()["commit"], commit)

    def test_stale_baseline_or_unexpected_state_blocks_evaluation_and_merge(self):
        commit = self.commit()
        gate = self.gate()
        evaluation = DynamicEvaluation(**self.evaluate(gate, commit)["dynamic_evaluation"])
        other = self.repo.parent / "other"
        git(self.repo, "worktree", "add", "-q", "-b", "feature/other", str(other), self.baseline)
        for key in ("user.email", "user.name"):
            git(other, "config", key, "t")
        (other / "src" / "a.go").write_text("package a // other\n")
        git(other, "commit", "-qam", "other")
        other_commit = git(other, "rev-parse", "HEAD")
        git(self.repo, "merge", "-q", "--ff-only", other_commit)
        with self.assertRaises(FocusIntegrityError):
            self.evaluate(gate, commit)
        with self.assertRaises(FocusIntegrityError):
            gate.merge_selected(baseline_commit=self.baseline, candidate_commit=commit,
                                evaluation=evaluation)
        self.assertEqual(self.pointer()["commit"], self.baseline)

    def test_protected_test_or_benchmark_files_make_candidate_ineligible(self):
        commit = self.commit("a_test.go", "package a // less work\n")
        result = self.evaluate(self.gate(), commit)
        self.assertEqual(result["status"], "protected_path")
        self.assertEqual(StubGate.built, 0)
        self.assertEqual(protected_paths("mongodb-query", ["src/mongo/db/query/x_bm.cpp",
                                                           "src/mongo/db/query/x.cpp"]),
                         ["src/mongo/db/query/x_bm.cpp"])
        # FerretDB benchmark harness and data live in the integration module.
        self.assertEqual(protected_paths("ferretdb", ["integration/shareddata/benchmarks.go",
                                                      "internal/handler/find.go"]),
                         ["integration/shareddata/benchmarks.go"])
        self.assertEqual(protected_paths("ferretdb", ["src/integration/setup/setup.go",
                                                      "src/internal/integration.go"], "src"),
                         ["src/integration/setup/setup.go"])

    def test_duplicate_patches_within_and_across_rounds(self):
        first = self.commit()
        self.assertEqual(self.evaluate(self.gate(), first)["status"], "eligible")
        # Re-evaluating the same commit (resume) is not a duplicate of itself.
        self.assertEqual(self.evaluate(self.gate(), first)["status"], "eligible")
        second_wt = self.repo.parent / "PROG_2"
        git(self.repo, "worktree", "add", "-q", "-b", "feature/PROG_2", str(second_wt), self.baseline)
        for key in ("user.email", "user.name"):
            git(second_wt, "config", key, "t")
        git(second_wt, "commit", "-q", "--allow-empty", "-m", "different history")
        second = self.commit(worktree=second_wt)
        self.assertNotEqual(first, second)
        result = self.evaluate(self.gate(worktree=second_wt), second, cid="C2")
        self.assertEqual(result["status"], "duplicate_patch")
        self.assertEqual(len(self.runner.calls), 0)

    def test_same_commit_in_another_slot_is_a_duplicate(self):
        commit = self.commit()
        self.assertEqual(self.evaluate(self.gate(), commit, cid="C1")["status"], "eligible")
        self.assertEqual(self.evaluate(self.gate(), commit, cid="C2")["status"], "duplicate_patch")
        self.assertEqual(len(self.runner.calls), 0)  # fresh runner of the second gate

    def test_merge_refuses_measurement_of_another_commit(self):
        from dataclasses import replace
        commit = self.commit()
        gate = self.gate()
        evaluation = DynamicEvaluation(**self.evaluate(gate, commit)["dynamic_evaluation"])
        for bad in (replace(evaluation, candidate_commit=self.baseline),
                    replace(evaluation, baseline_commit=commit),
                    replace(evaluation, profile="mongodb-query"),
                    replace(evaluation, comparable=False)):
            with self.assertRaises(FocusIntegrityError):
                gate.merge_selected(baseline_commit=self.baseline, candidate_commit=commit,
                                    evaluation=bad)
        self.assertEqual(git(self.repo, "rev-parse", "run/focus"), self.baseline)
        self.assertEqual(self.pointer()["commit"], self.baseline)

    def test_build_and_test_failures_skip_measurement(self):
        StubGate.build_rc = 2
        gate = self.gate()
        self.assertEqual(self.evaluate(gate, self.commit())["status"], "build_failed")
        StubGate.build_rc, StubGate.test_rc = 0, 1
        gate = self.gate()
        self.assertEqual(self.evaluate(gate, self.commit("a.go", "package a // v2\n"))["status"],
                         "test_failed")
        self.assertEqual(len(self.runner.calls), 0)

    def test_dynamic_failure_classification(self):
        os.environ.pop(URL_ENV)
        gate = self.gate()
        result = self.evaluate(gate, self.commit())
        self.assertEqual((result["status"], result["failure_cause"]),
                         ("dynamic_infrastructure", "infrastructure"))
        self.assertEqual(len(self.runner.calls), 0)
        os.environ[URL_ENV] = "postgres://offline-placeholder"

        result = self.evaluate(self.gate((False, False, False, 1.0)), self.commit("a.go", "x\n"))
        self.assertEqual((result["status"], result["failure_cause"]), ("dynamic_uncertain", "uncertain"))
        history = issue_history.load(issue_history.history_path(self.history_dir, "ISSUE-0001"))
        self.assertEqual(history, [])  # re-evaluable results are not final

        result = self.evaluate(self.gate((True, False, True, 1.0)), self.commit("a.go", "y\n"))
        self.assertEqual((result["status"], result["failure_cause"]),
                         ("dynamic_candidate_failure", "candidate"))

    def test_invalid_commits(self):
        result = self.evaluate(self.gate(), self.baseline)
        self.assertEqual(result["status"], "invalid_commit")
        commit = self.commit()
        (self.wt / "src" / "a.go").write_text("dirty\n")
        self.assertEqual(self.evaluate(self.gate(), commit)["status"], "invalid_commit")


if __name__ == "__main__":
    unittest.main()
