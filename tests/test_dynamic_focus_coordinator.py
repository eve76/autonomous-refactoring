"""Offline end-to-end, stagnation and recovery checks for dynamic-focus.

A throwaway git repository stands in for the target.  Analysts, the
Orchestrator, Programmers, build/test/static phases and benchmarks are fakes;
no model, CLI, database, Go or Bazel process is started.
"""

import json
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

if "anthropic" not in sys.modules:  # no client is constructed in these checks
    try:
        import anthropic  # noqa: F401
    except ImportError:
        fake = types.ModuleType("anthropic")
        fake.Anthropic = object
        sys.modules["anthropic"] = fake

from agents.focus_sessions import FocusAnalystSession, FocusProgrammerSession  # noqa: E402
from agents.orchestrator import StuckDecision  # noqa: E402
from config import Config  # noqa: E402
from coordination import message_queue as mq  # noqa: E402
from coordination import penalty_history as ph  # noqa: E402
from coordination.backlog import DONE, IN_PROGRESS, SKIPPED  # noqa: E402
from coordination.dynamic_focus import FocusCoordinator, FocusStateError  # noqa: E402
from dynamic_metrics.runner import (  # noqa: E402
    DynamicBaselineResult, DynamicBenchmarkRunner, DynamicEvaluation,
)
from merge_gate.focus import FocusCandidateGate  # noqa: E402
from merge_gate.gate import CommandResult  # noqa: E402

URL_ENV = "FOCUS_COORD_TEST_URL"
H = None  # the active Harness; fakes are constructed by legacy initialisation


def git(cwd, *args):
    return subprocess.run(["git", *args], cwd=str(cwd), check=True,
                          capture_output=True, text=True).stdout.strip()


def comparison(ratio):
    return {"comparisons": [
        {"status": "available", "key": {"case_name": f"BenchmarkFind/ferretdb/{n}"},
         "ns_per_op_ratio": ratio, "bytes_per_op_ratio": ratio,
         "baseline_ns_per_op_mean": 100.0, "candidate_ns_per_op_mean": 100.0 * ratio,
         "baseline_bytes_per_op_mean": 10.0, "candidate_bytes_per_op_mean": 10.0 * ratio}
        for n in ("A", "B")
    ]}


class Harness:
    def __init__(self, root: Path):
        self.root = root
        self.repo = root / "repo"
        (self.repo / "src").mkdir(parents=True)
        (self.repo / "src" / "a.go").write_text("package a\n" + "// line\n" * 50)
        git(self.repo, "init", "-q", "-b", "main")
        git(self.repo, "config", "user.email", "t@example.invalid")
        git(self.repo, "config", "user.name", "t")
        git(self.repo, "add", ".")
        git(self.repo, "commit", "-qm", "base")
        self.static_baseline = 100.0
        self.waves = []          # list of per-wave issue line numbers
        self.default = {}        # candidate behaviour defaults
        self.behaviour = lambda issue, rnd, cid: {}
        self.behaviours = {}     # commit -> behaviour
        self.session_calls = {}  # slot -> count
        self.evaluated = []      # commits in evaluation order
        self.baseline_measurements = 0
        self.assign_payload = None
        self.assign_calls = 0
        self.stuck = StuckDecision()
        self.after_evaluate = None

    def config(self, **overrides):
        values = dict(
            repo_root=self.repo, target_subdir="src", work_root=self.root / "work",
            production_profile="ferretdb", dynamic_mode="dynamic-focus",
            dynamic_tolerance=0.0, gate_timeout_sec=4 * 60 * 60, run_id="focus-t",
            dynamic_ferretdb_url_env=URL_ENV, backlog_drain_interval_sec=0.01,
            max_run_cost_usd=0, max_run_cost_cny=0, lizard_language="go",
        )
        values.update(overrides)
        return Config(**values)

    def run(self, cfg):
        c = TestCoordinator(cfg)
        c._initialize()
        try:
            c._main_loop()
        finally:
            c._shutdown()
        return c


class FakeAnalyst(FocusAnalystSession):
    def run(self, focus_metrics, metric_breakdown="", candidate_leads=None):
        lines = H.waves.pop(0) if H.waves else []
        issues = [{"file_path": "src/a.go", "line": n, "severity": "high",
                   "issue_type": "performance", "message": f"slow path {n}"} for n in lines]
        self.queue.put(mq.Message(self.analyst_id, mq.ADD_ISSUES, {
            "issues": issues, "review_completed": True, "dispatch_id": self.dispatch_id}))
        self.queue.put(mq.Message(self.analyst_id, mq.ANALYST_FINISHED, {
            "analyst_id": self.analyst_id, "returncode": 0, "review_completed": True,
            "dispatch_id": self.dispatch_id}))


class FakeProgrammer(FocusProgrammerSession):
    def run_candidate(self, spec):
        self.aborted = False
        self._stop = threading.Event()
        self.started_at = time.time()
        H.session_calls[self.programmer_id] = H.session_calls.get(self.programmer_id, 0) + 1
        H.specs.append(spec)
        b = {**H.default, **H.behaviour(spec["issue"]["id"], spec["round"], spec["candidate_id"])}
        action = b.get("action", "commit")
        if action == "block":
            (self.worktree / "src" / "partial.go").write_text("package a // partial\n")
            self._stop.wait(30)
            return {"aborted": True, "returncode": -9, "log_path": ""}
        if action == "crash":
            return {"returncode": 1, "log_path": ""}
        if action == "quota":
            return {"returncode": 0, "subscription_quota_exhausted": True, "log_path": ""}
        name = f"c_{spec['issue']['id']}_{spec['round']}_{spec['candidate_id']}_{H.session_calls[self.programmer_id]}.go"
        (self.worktree / "src" / name).write_text(f"package a // {name}\n")
        git(self.worktree, "add", ".")
        git(self.worktree, "commit", "-qm", name)
        H.behaviours[git(self.worktree, "rev-parse", "HEAD")] = b
        return {"returncode": 0, "log_path": "", "protocol": {
            "reported_status": "committed",
            "implemented_mechanism": spec["direction"]["mechanism"], "summary": ""}}

    def kill(self):
        self.aborted = True
        if getattr(self, "_stop", None) is not None:
            self._stop.set()


class FakeOrchestrator:
    def assign_focus(self, *, issues, round_number, fixed_issue_id, context, feedback):
        H.assign_calls += 1
        H.feedback_seen.append((round_number, len(feedback)))
        if H.assign_payload is not None:
            return H.assign_payload
        return {"issue_id": fixed_issue_id or issues[0]["id"], "reasoning": "r", "directions": [
            {"candidate_id": f"C{k}", "mechanism": f"mechanism {k} round {round_number}",
             "description": f"direction {k}"} for k in (1, 2, 3)]}

    def evaluate_stuck(self, *, stuck, stagnation, hard_timeout_sec):
        return H.stuck


class FakeRunner(DynamicBenchmarkRunner):
    def evaluate(self, baseline_root, candidate_root, artifact_dir):
        commit = self._git_commit(candidate_root)
        b = H.behaviours[commit]
        dyn = b.get("dyn", "ok")
        candidate_dir = Path(artifact_dir) / "candidate"
        candidate_dir.mkdir(parents=True, exist_ok=True)
        if dyn == "uncertain":
            return DynamicEvaluation("ferretdb", False, False, reason="benchmark exited 1",
                                     artifact_dir=str(artifact_dir))
        return DynamicEvaluation(
            "ferretdb", True, True, artifact_dir=str(artifact_dir),
            comparison=comparison(b.get("ratio", 1.05)), candidate_available=True,
            baseline_commit=self._git_commit(baseline_root), candidate_commit=commit,
            candidate_artifact_dir=str(candidate_dir))


class TestGate(FocusCandidateGate):
    def _b(self):
        return H.behaviours[self._rev_parse(self.worktree, "HEAD")]

    def _build(self):
        return CommandResult(self._b().get("build_rc", 0))

    def _test(self):
        return CommandResult(0)

    def _compute_penalty(self, target):
        return self._b().get("static", H.static_baseline)

    def evaluate_candidate(self, **kwargs):
        H.evaluated.append(kwargs["candidate_commit"])
        result = super().evaluate_candidate(**kwargs)
        if H.after_evaluate:
            H.after_evaluate(H.current, kwargs["candidate_id"])
        return result


def fake_initialize_baseline(self, root, artifact_dir, commit):
    state_path = Path(self.config["dynamic_baseline_state_path"])
    if state_path.exists() and json.loads(state_path.read_text()).get("commit") == commit:
        return DynamicBaselineResult("ferretdb", True, commit, str(artifact_dir), reused=True)
    H.baseline_measurements += 1
    artifact_dir.mkdir(parents=True, exist_ok=True)
    state_path.write_text(json.dumps({
        "version": 1, "profile": "ferretdb", "commit": commit, "repetitions": 7,
        "measurement_dir": str(artifact_dir), "targets": []}))
    return DynamicBaselineResult("ferretdb", True, commit, str(artifact_dir))


class TestCoordinator(FocusCoordinator):
    programmer_session_cls = FakeProgrammer
    analyst_session_cls = FakeAnalyst

    def __init__(self, cfg):
        super().__init__(cfg, orchestrator=FakeOrchestrator(), gate_factory=TestGate)
        self.dynamic_runner = FakeRunner(self._dynamic_config())
        H.current = self

    def _measure(self):
        return H.static_baseline, {}, {}

    def _prewarm_baseline_build(self, restored):
        pass

    def _self_comparison(self, measurement_dir, commit, state):
        return comparison(1.0)

    def _shutdown_benchmark_build_server(self, worktree):
        pass


class FocusCoordinatorTests(unittest.TestCase):
    def setUp(self):
        global H
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        H = Harness(Path(self.temp.name))
        H.specs, H.feedback_seen = [], []
        self.h = H
        os.environ[URL_ENV] = "postgres://offline-placeholder"
        self.addCleanup(os.environ.pop, URL_ENV, None)
        self.addCleanup(signal.signal, signal.SIGTERM, signal.getsignal(signal.SIGTERM))
        patcher = patch.object(DynamicBenchmarkRunner, "initialize_baseline", fake_initialize_baseline)
        patcher.start()
        self.addCleanup(patcher.stop)

    # helpers -----------------------------------------------------------

    def integration(self, c):
        return git(self.h.repo, "rev-parse", c.cfg.integration_branch)

    def pointer(self, c):
        return json.loads(c.cfg.dynamic_baseline_state_path.read_text())["commit"]

    def candidate(self, c, issue, rnd, cid):
        return json.loads((c.focus_root / issue / f"R{rnd}" / f"{cid}.json").read_text())

    def status(self, c, issue):
        return c.backlog.snapshot().items[issue].status

    def by_candidate(self, mapping):
        return lambda issue, rnd, cid: mapping.get((issue, rnd, cid), mapping.get(cid, {}))

    # tests -------------------------------------------------------------

    def test_end_to_end_round_selects_minimum_total_and_merges_once(self):
        self.h.waves = [[10], [], []]
        self.h.behaviour = self.by_candidate({
            "C1": {"ratio": 0.9}, "C2": {"ratio": 0.8}, "C3": {"build_rc": 2}})
        c = self.h.run(self.h.config())
        self.assertEqual(c.stop_reason, "no_actionable_work")
        c2 = self.candidate(c, "ISSUE-0001", 1, "C2")
        self.assertEqual(self.integration(c), c2["implementation"]["commit"])
        self.assertEqual(self.pointer(c), c2["implementation"]["commit"])
        self.assertEqual(self.status(c, "ISSUE-0001"), DONE)
        self.assertEqual(c.history.merge_count(), 1)
        self.assertEqual(self.h.baseline_measurements, 1)
        self.assertEqual(self.candidate(c, "ISSUE-0001", 1, "C3")["evaluation"]["status"], "build_failed")
        self.assertTrue(self.candidate(c, "ISSUE-0001", 1, "C1")["evaluation"]["eligible"])
        selection = json.loads((c.focus_root / "ISSUE-0001" / "R1" / "selection.json").read_text())
        self.assertEqual(selection["winner"], "C2")
        self.assertEqual(c.focus["references"][-1]["commit"], c2["implementation"]["commit"])
        self.assertEqual(c.focus["references"][0]["source"], "initial")
        baseline = json.loads((c.focus_root / "baseline.json").read_text())
        self.assertEqual((baseline["self_dynamic_score"], baseline["total_before"]), (0.0, 10.0))
        summary = json.loads((c.cfg.run_results_path / c.cfg.run_summary_filename).read_text())
        self.assertEqual(summary["dynamic_focus"]["candidates_evaluated"], 3)
        self.assertEqual(summary["dynamic_focus"]["issues_accepted"], 1)
        self.assertIsNone(summary["failures"]["gate_attempts"])
        self.assertFalse((c.cfg.run_results_path / c.cfg.gate_attempts_filename).exists())
        lines = (c.cfg.run_results_path / "focus_candidates.jsonl").read_text().splitlines()
        self.assertEqual(len(lines), 3)

    def test_issue_level_stagnation_resets_on_success_and_stops_after_three(self):
        # A and B fail all three rounds; C succeeds in round 2; D, E, F fail.
        self.h.waves = [[1, 2, 3, 4, 5, 6], [], []]
        self.h.behaviour = self.by_candidate({("ISSUE-0003", 2, "C1"): {"ratio": 0.9}})
        self.h.default = {"ratio": 1.05}
        c = self.h.run(self.h.config())
        self.assertEqual(c.stop_reason, "stagnation")
        outcomes = [(f["issue_id"], f["outcome"]) for f in c.focus["finished"]]
        self.assertEqual(outcomes, [
            ("ISSUE-0001", "skipped"), ("ISSUE-0002", "skipped"), ("ISSUE-0003", "accepted"),
            ("ISSUE-0004", "skipped"), ("ISSUE-0005", "skipped"), ("ISSUE-0006", "skipped")])
        skips = [e for e in c.history.events if e["event"] == "focus_issue_skipped"]
        self.assertEqual([e["stagnation_counter"] for e in skips], [1, 2, 1, 2, 3])
        for issue in ("ISSUE-0001", "ISSUE-0004"):
            self.assertEqual(len(list((c.focus_root / issue).glob("R*/C*.json"))), 9)
        self.assertEqual(self.status(c, "ISSUE-0001"), SKIPPED)
        self.assertIn((2, 3), self.h.feedback_seen)  # round 2 sees round-1 results
        self.assertTrue(any(s["round"] == 3 and len(s["feedback"]) == 6 for s in self.h.specs))
        self.assertEqual(self.h.baseline_measurements, 1)

    def test_zero_static_penalty_does_not_stop_dynamic_optimization(self):
        self.h.static_baseline = 0.0
        self.h.waves = [[10], [], []]
        self.h.default = {"ratio": 0.999, "static": 0.0}
        c = self.h.run(self.h.config())
        self.assertEqual(c.history.merge_count(), 1)
        self.assertEqual(c.stop_reason, "no_actionable_work")

    def test_malformed_assignments_are_bounded(self):
        self.h.waves = [[10]]
        self.h.assign_payload = {"issue_id": "ISSUE-0001", "directions": [], "reasoning": ""}
        c = self.h.run(self.h.config(orchestrator_no_progress_limit=3))
        self.assertEqual(c.stop_reason, "orchestrator_no_progress")
        self.assertEqual(self.h.assign_calls, 3)
        self.assertFalse(any(c.focus_root.glob("*/R*")))

    def test_soft_stuck_verdict_ends_only_that_candidate(self):
        self.h.waves = [[10], [], []]
        self.h.behaviour = self.by_candidate({"C1": {"action": "block"}, "C2": {"ratio": 0.9}})
        self.h.stuck = StuckDecision(terminate=["PROG_1"], infeasible_issues=["ISSUE-0001"])
        cfg = self.h.config()
        cfg.issue_timeout_sec = 0
        cfg.stuck_eval_interval_sec = 0
        c = self.h.run(cfg)
        c1 = self.candidate(c, "ISSUE-0001", 1, "C1")
        self.assertEqual(c1["implementation"]["status"], "terminated_stuck")
        self.assertIn("partial.go", Path(c1["implementation"]["evidence_patch"]).read_text())
        self.assertEqual(self.status(c, "ISSUE-0001"), DONE)  # not skipped by the verdict
        self.assertEqual(c.history.event_count(ph.STUCK_TERMINATE), 1)

    def test_hard_timeout_is_candidate_level(self):
        self.h.waves = [[10], [], []]
        self.h.behaviour = self.by_candidate({"C1": {"action": "block"}})
        self.h.default = {"ratio": 1.05}
        cfg = self.h.config()
        cfg.programmer_timeout_sec = 0.5
        cfg.issue_timeout_sec = 10 ** 6
        original = FocusCoordinator._select

        def select_then_stop(self_, round_doc, records):
            original(self_, round_doc, records)
            self_.stop_reason = self_.stop_reason or "test_one_round"

        with patch.object(TestCoordinator, "_select", select_then_stop):
            c = self.h.run(cfg)
        c1 = self.candidate(c, "ISSUE-0001", 1, "C1")
        self.assertEqual(c1["implementation"]["status"], "timeout")
        self.assertEqual(c.stagnation.counter, 0)
        self.assertEqual(c.focus["active"], {"issue_id": "ISSUE-0001", "round": 2})

    def test_budget_closure_lets_running_round_finish_and_merge(self):
        self.h.waves = [[10, 11], [], []]
        self.h.default = {"ratio": 0.9}
        snapshot = {"totals": {"input_tokens": 0}}

        def token_snapshot(_self):
            if self.h.session_calls:
                snapshot["totals"]["input_tokens"] = 10
            return snapshot

        with patch.object(TestCoordinator, "_token_snapshot", token_snapshot):
            c = self.h.run(self.h.config(max_run_input_tokens=5))
        self.assertEqual(c.stop_reason, "token_budget_input_tokens")
        self.assertEqual(c.history.merge_count(), 1)
        self.assertEqual(self.h.assign_calls, 1)
        self.assertEqual(c.stagnation.counter, 0)

    def test_mixed_recovery_reuses_completed_candidates(self):
        self.h.waves = [[10], [], []]
        self.h.behaviour = self.by_candidate({
            "C1": {"ratio": 0.95}, "C2": {"ratio": 0.9}, "C3": {"action": "block"}})

        def interrupt_when_blocked():
            while self.h.session_calls.get("PROG_3", 0) == 0 or not hasattr(H, "current"):
                time.sleep(0.01)
            time.sleep(0.2)
            H.current._on_sigterm(signal.SIGTERM, None)

        thread = threading.Thread(target=interrupt_when_blocked)
        thread.start()
        c = self.h.run(self.h.config())
        thread.join()
        self.assertEqual(c.stop_reason, "wall_timeout")
        records = {k: self.candidate(c, "ISSUE-0001", 1, k) for k in ("C1", "C2", "C3")}
        self.assertEqual([records[k]["implementation"]["status"] for k in ("C1", "C2", "C3")],
                         ["committed", "committed", "unfinished"])
        self.assertTrue(records["C3"]["implementation"]["evidence_patch"])
        self.assertEqual(self.status(c, "ISSUE-0001"), IN_PROGRESS)
        commits = {k: records[k]["implementation"]["commit"] for k in ("C1", "C2")}

        # Resume 1: only C3 reruns; stop between evaluations after C1.
        self.h.behaviour = self.by_candidate({
            "C1": {"ratio": 0.95}, "C2": {"ratio": 0.9}, "C3": {"ratio": 0.85}})
        self.h.after_evaluate = lambda coord, cid: setattr(coord, "stop_reason", "wall_timeout")
        c = self.h.run(self.h.config(resume=True))
        self.assertEqual(self.h.session_calls, {"PROG_1": 1, "PROG_2": 1, "PROG_3": 2})
        self.assertEqual(self.h.evaluated, [commits["C1"]])
        self.assertEqual(self.status(c, "ISSUE-0001"), IN_PROGRESS)

        # Resume 2: C1's evaluation is reused; C2 and C3 are evaluated.
        self.h.after_evaluate = None
        c = self.h.run(self.h.config(resume=True))
        c3 = self.candidate(c, "ISSUE-0001", 1, "C3")["implementation"]["commit"]
        self.assertEqual(self.h.evaluated, [commits["C1"], commits["C2"], c3])
        self.assertEqual(self.h.session_calls, {"PROG_1": 1, "PROG_2": 1, "PROG_3": 2})
        self.assertEqual(self.integration(c), c3)
        self.assertEqual(c.history.merge_count(), 1)
        self.assertEqual(self.h.baseline_measurements, 1)

    def _crash_once(self, target, attribute):
        original = getattr(target, attribute)
        state = {"raised": False}

        def wrapper(*args, **kwargs):
            if not state["raised"]:
                state["raised"] = True
                raise RuntimeError("simulated crash")
            return original(*args, **kwargs)
        return patch.object(target, attribute, wrapper)

    def _pending_merge_case(self, target, attribute, expect_git_merged):
        self.h.waves = [[10], [], []]
        self.h.behaviour = self.by_candidate({"C1": {"ratio": 0.9}})
        self.h.default = {"ratio": 1.05}
        with self._crash_once(target, attribute):
            with self.assertRaises(RuntimeError):
                self.h.run(self.h.config())
        c = H.current
        self.assertIsNotNone(c.focus["pending_merge"])
        winner = self.candidate(c, "ISSUE-0001", 1, "C1")["implementation"]["commit"]
        self.assertEqual(self.integration(c) == winner, expect_git_merged)
        c = self.h.run(self.h.config(resume=True))
        self.assertIsNone(c.focus["pending_merge"])
        self.assertEqual((self.integration(c), self.pointer(c)), (winner, winner))
        self.assertEqual(c.history.merge_count(), 1)
        self.assertEqual(self.status(c, "ISSUE-0001"), DONE)
        self.assertEqual(self.h.baseline_measurements, 1)
        self.assertEqual([f["issue_id"] for f in c.focus["finished"]], ["ISSUE-0001"])
        self.assertEqual(len(c.focus["references"]), 2)

    def test_pending_merge_before_git_merge(self):
        self._pending_merge_case(FocusCandidateGate, "merge_selected", False)

    def test_pending_merge_after_git_merge_before_promotion(self):
        self._pending_merge_case(DynamicBenchmarkRunner, "promote_candidate", True)

    def test_pending_merge_after_promotion_before_bookkeeping(self):
        from coordination.backlog import BacklogStore
        self._pending_merge_case(BacklogStore, "mark_done", True)

    def test_persistence_failure_stops_without_merge(self):
        self.h.waves = [[10], [], []]
        self.h.default = {"ratio": 0.9}
        original = TestCoordinator._save_candidate

        def failing(self_, record):
            if record.get("evaluation"):
                raise FocusStateError("disk full")
            return original(self_, record)

        with patch.object(TestCoordinator, "_save_candidate", failing):
            c = self.h.run(self.h.config())
        self.assertEqual(c.stop_reason, "focus_state_error")
        self.assertEqual(c.history.merge_count(), 0)
        self.assertEqual(self.integration(c), c.focus["references"][0]["commit"])

    def test_uncertain_failure_stops_until_operator_diagnosis(self):
        self.h.waves = [[10], [], []]
        self.h.behaviour = self.by_candidate({
            "C1": {"dyn": "uncertain"}, "C2": {"ratio": 0.9}, "C3": {"dyn": "uncertain"}})
        c = self.h.run(self.h.config())
        self.assertEqual(c.stop_reason, "dynamic_failure_needs_diagnosis")
        # A later successful measurement (C2) proves nothing about C1.
        for cid in ("C1", "C3"):
            ev = self.candidate(c, "ISSUE-0001", 1, cid)["evaluation"]
            self.assertEqual((ev["status"], ev["failure_cause"]), ("dynamic_uncertain", "uncertain"))
        self.assertFalse((c.focus_root / "ISSUE-0001" / "R1" / "selection.json").exists())
        self.assertEqual(c.focus["active"], {"issue_id": "ISSUE-0001", "round": 1})
        self.assertEqual(c.history.merge_count(), 0)
        first_pass = list(self.h.evaluated)
        self.assertEqual(len(first_pass), 3)

        # Resume without (or with a partial / unrelated) diagnosis is refused
        # before legacy initialisation and before any model call.
        calls = dict(self.h.session_calls)
        for extra in ((), ("ISSUE-0001/R1/C1=candidate",), ("ISSUE-0001/R1/C2=candidate",
                                                           "ISSUE-0001/R1/C1=candidate",
                                                           "ISSUE-0001/R1/C3=candidate")):
            with self.assertRaisesRegex(RuntimeError, "diagnosis|names no unresolved"):
                TestCoordinator(self.h.config(resume=True, focus_resolutions=extra))._initialize()
        self.assertEqual(self.h.session_calls, calls)

        # C1 diagnosed as candidate-caused; C3 as infrastructure (re-evaluated).
        c3_commit = self.candidate(c, "ISSUE-0001", 1, "C3")["implementation"]["commit"]
        self.h.behaviours[c3_commit] = {"ratio": 0.85}
        c = self.h.run(self.h.config(resume=True, focus_resolutions=(
            "ISSUE-0001/R1/C1=candidate", "ISSUE-0001/r1/c3=Infrastructure")))
        self.assertEqual(self.h.session_calls, calls)
        self.assertEqual(self.h.evaluated, first_pass + [c3_commit])
        c1 = self.candidate(c, "ISSUE-0001", 1, "C1")["evaluation"]
        self.assertEqual((c1["status"], c1["failure_cause"]), ("dynamic_candidate_failure", "candidate"))
        self.assertEqual(c1["operator_resolution"]["verdict"], "candidate")
        c3 = self.candidate(c, "ISSUE-0001", 1, "C3")
        self.assertEqual(c3["evaluation"]["status"], "eligible")
        self.assertEqual(c3["superseded_evaluations"][0]["operator_resolution"]["verdict"],
                         "infrastructure")
        self.assertEqual(self.integration(c), c3_commit)
        self.assertEqual(c.history.merge_count(), 1)
        self.assertEqual(self.h.baseline_measurements, 1)

    def test_infrastructure_failure_stops_without_consuming_round(self):
        self.h.waves = [[10], [], []]
        self.h.default = {"ratio": 0.9}
        os.environ.pop(URL_ENV)
        c = self.h.run(self.h.config())
        self.assertEqual(c.stop_reason, "dynamic_infrastructure_failure")
        self.assertEqual(len(self.h.evaluated), 1)
        self.assertEqual(c.focus["active"], {"issue_id": "ISSUE-0001", "round": 1})
        self.assertEqual(c.stagnation.counter, 0)

    def test_quota_and_all_crashed_rounds_are_not_counted(self):
        self.h.waves = [[10], [], []]
        self.h.behaviour = self.by_candidate({"C2": {"action": "quota"}})
        c = self.h.run(self.h.config())
        self.assertEqual(c.stop_reason, "subscription_quota_exhausted")
        self.assertEqual(self.candidate(c, "ISSUE-0001", 1, "C2")["implementation"]["status"], "unfinished")
        self.assertEqual(c.stagnation.counter, 0)

    def test_all_crashed_round_is_not_consumed(self):
        self.h.waves = [[10], [], []]
        self.h.default = {"action": "crash"}
        c = self.h.run(self.h.config())
        self.assertEqual(c.stop_reason, "focus_round_all_crashed")
        self.assertEqual(self.candidate(c, "ISSUE-0001", 1, "C1")["implementation"]["status"], "unfinished")
        self.assertEqual(c.focus["active"], {"issue_id": "ISSUE-0001", "round": 1})
        self.assertEqual(c.agent_crashes, 3)

    def test_resume_after_stagnation_stop_does_not_start_another_issue(self):
        self.h.waves = [[1, 2, 3, 4], [], []]
        self.h.default = {"ratio": 1.01}
        c = self.h.run(self.h.config())
        self.assertEqual((c.stop_reason, len(c.focus["finished"])), ("stagnation", 3))
        calls, assigns = dict(self.h.session_calls), self.h.assign_calls
        c = self.h.run(self.h.config(resume=True))
        self.assertEqual((c.stop_reason, len(c.focus["finished"])), ("stagnation", 3))
        self.assertEqual((self.h.session_calls, self.h.assign_calls), (calls, assigns))

    def test_skip_recorded_in_focus_state_is_reconciled_on_resume(self):
        from coordination.backlog import BacklogStore
        self.h.waves = [[1], [], []]
        self.h.default = {"ratio": 1.01}
        with self._crash_once(BacklogStore, "mark_skipped"):
            with self.assertRaises(RuntimeError):
                self.h.run(self.h.config())
        self.assertEqual(H.current.focus["finished"][0]["outcome"], "skipped")
        calls = dict(self.h.session_calls)
        c = self.h.run(self.h.config(resume=True))
        self.assertEqual(self.status(c, "ISSUE-0001"), SKIPPED)
        self.assertEqual(self.h.session_calls, calls)
        self.assertNotEqual(c.stop_reason, "focus_state_error")
        skips = [e for e in c.history.events if e["event"] == "focus_issue_skipped"]
        self.assertEqual([(e["issue_id"], e["stagnation_counter"]) for e in skips],
                         [("ISSUE-0001", 1)])

    def test_reused_session_clock_is_cleared_before_dispatch(self):
        self.h.waves = [[10], [], []]
        c = TestCoordinator(self.h.config(programmer_timeout_sec=1, issue_timeout_sec=10 ** 6))
        c._initialize()
        self.addCleanup(c._shutdown)
        c._run_analyst_wave()
        c._open_round(c._assign(1, ""), 1)
        doc = json.loads((c._round_dir("ISSUE-0001", 1) / "round.json").read_text())
        c.active_round = doc
        for session in c.programmer_sessions.values():
            session.started_at = session.timeout_started_at = time.time() - 100
            original = session.run_candidate

            def delayed(spec, original=original):
                time.sleep(0.15)  # the stale clock would be read in this gap
                return original(spec)
            session.run_candidate = delayed
        c._implement(doc, ["C1", "C2", "C3"])
        self.assertEqual(
            {self.candidate(c, "ISSUE-0001", 1, k)["implementation"]["status"]
             for k in ("C1", "C2", "C3")}, {"committed"})

    def test_static_distributions_are_refreshed_after_merge(self):
        self.h.waves = [[10], [], []]
        self.h.default = {"ratio": 0.9, "static": 80.0}

        def measured(coord):
            at_start = self.integration(coord) == coord.baseline_commit
            value, total = (50.0, 100.0) if at_start else (20.0, 80.0)
            stats = {"ccn": {"threshold": 15, "mean": value, "median": value, "p90": value,
                             "p95": value, "p99": value, "max": value,
                             "over_threshold": 1, "cleared": False}}
            return total, {"ccn": {"penalty": total, "violations": 1, "worst": value}}, stats

        with patch.object(TestCoordinator, "_measure", measured):
            c = self.h.run(self.h.config())
        summary = json.loads((c.cfg.run_results_path / c.cfg.run_summary_filename).read_text())
        self.assertEqual(c.history.merge_count(), 1)
        self.assertEqual(summary["final_penalty"], 80.0)
        self.assertEqual(summary["metrics"]["baseline"]["ccn"]["mean"], 50.0)
        self.assertEqual(summary["metrics"]["final"]["ccn"]["mean"], 20.0)
        self.assertIn("80", summary["final_metric_breakdown"])

    def test_fresh_run_refuses_existing_focus_state(self):
        cfg = self.h.config()
        cfg.run_results_path.mkdir(parents=True)
        (cfg.run_results_path / "focus_state.json").write_text("{}")
        with self.assertRaisesRegex(RuntimeError, "already has focus state"):
            TestCoordinator(cfg)._initialize()


if __name__ == "__main__":
    unittest.main()
