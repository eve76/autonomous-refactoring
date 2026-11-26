"""Offline checks for dynamic-focus CLI, protocol validation and resume identity."""

import signal
import sys
import tempfile
import types
import unittest
from dataclasses import fields
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

if "anthropic" not in sys.modules:  # no client is constructed in these checks
    try:
        import anthropic  # noqa: F401
    except ImportError:
        fake = types.ModuleType("anthropic")
        fake.Anthropic = object
        sys.modules["anthropic"] = fake

import main as entrypoint  # noqa: E402
from agents.focus_sessions import FocusOrchestrator, validate_focus_assignment  # noqa: E402
from agents.orchestrator import Orchestrator  # noqa: E402
from config import Config  # noqa: E402
from coordination.coordinator import Coordinator  # noqa: E402
from coordination.dynamic_focus import FocusCoordinator  # noqa: E402
from coordination.run_state import RunState  # noqa: E402
from dynamic_metrics.runner import DynamicEvaluation  # noqa: E402


def parse(*argv):
    old = sys.argv
    try:
        sys.argv = ["main.py", *argv]
        return entrypoint.parse_args()
    finally:
        sys.argv = old


CUSTOM = ("--repo", "/tmp/focus-src", "--work-root", "/tmp/focus-work",
          "--build-cmd", "echo build", "--test-cmd", "echo test")
FOCUS = ("--profile", "ferretdb", "--dynamic-mode", "dynamic-focus")


def focus_config(root: Path, **overrides) -> Config:
    values = dict(repo_root=root / "repo", target_subdir=".", work_root=root / "work",
                  production_profile="ferretdb", dynamic_mode="dynamic-focus",
                  dynamic_tolerance=0.0, gate_timeout_sec=4 * 60 * 60, run_id="focus")
    values.update(overrides)
    return Config(**values)


class ConfigTests(unittest.TestCase):
    def setUp(self):
        self.addCleanup(signal.signal, signal.SIGTERM, signal.getsignal(signal.SIGTERM))
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def test_all_modes_parse_and_legacy_defaults_are_unchanged(self):
        for mode in ("off", "observe", "enforce"):
            cfg = parse(*CUSTOM, "--dynamic-mode", mode)
            self.assertEqual((cfg.dynamic_mode, cfg.dynamic_tolerance, cfg.dynamic_repetitions,
                              cfg.min_merge_gain, cfg.stagnation_limit), (mode, 0.05, 7, 10.0, 3))
        cfg = parse(*CUSTOM, "--dynamic-mode", "enforce", "--dynamic-tolerance", "0.1")
        self.assertEqual(cfg.dynamic_tolerance, 0.1)
        focus = parse(*FOCUS)
        self.assertEqual((focus.dynamic_mode, focus.dynamic_tolerance, focus.dynamic_repetitions,
                          focus.stagnation_limit, focus.num_analysts, focus.num_programmers),
                         ("dynamic-focus", 0.0, 7, 3, 3, 3))
        self.assertEqual(parse(*FOCUS, "--dynamic-tolerance", "0").dynamic_tolerance, 0.0)

    def test_worker_pool_defaults_and_independent_overrides(self):
        for mode, count in (("off", 1), ("enforce", 1), ("observe", 3), ("dynamic-focus", 3)):
            args = ("--profile", "ferretdb", "--dynamic-mode", mode)
            cfg = parse(*args)
            self.assertEqual((cfg.num_analysts, cfg.num_programmers), (count, count))
            if mode != "dynamic-focus":
                cfg = parse(*args, "--analysts", "2")
                self.assertEqual((cfg.num_analysts, cfg.num_programmers), (2, count))
                cfg = parse(*args, "--programmers", "4")
                self.assertEqual((cfg.num_analysts, cfg.num_programmers), (count, 4))

    def test_default_mode_by_profile(self):
        for profile in ("ferretdb", "mongodb-query"):
            implicit = parse("--profile", profile)
            explicit = parse("--profile", profile, "--dynamic-mode", "dynamic-focus")
            self.assertEqual(implicit.dynamic_mode, "dynamic-focus")
            self.assertEqual(implicit.focus_protocol(), explicit.focus_protocol())
            self.assertEqual(parse("--profile", profile, "--dynamic-mode", "off").dynamic_tolerance, 0.05)
        self.assertEqual(parse(*CUSTOM).dynamic_mode, "off")

    def test_conflicting_focus_settings_are_rejected(self):
        for extra in (("--dynamic-tolerance", "0.05"), ("--dynamic-repetitions", "5"),
                      ("--min-merge-gain", "10"), ("--stagnation-limit", "4"),
                      ("--analysts", "2"), ("--programmers", "4")):
            with self.assertRaises(SystemExit, msg=extra):
                parse(*FOCUS, *extra)
        with self.assertRaises(SystemExit):
            parse(*CUSTOM, "--dynamic-mode", "dynamic-focus")
        with self.assertRaises(ValueError):
            focus_config(self.root, num_programmers=2).validate_focus_protocol()
        resolve = ("--focus-resolve", "ISSUE-0001/R1/C1=candidate")
        self.assertEqual(parse(*FOCUS, "--resume", "--run-id", "x", *resolve).focus_resolutions,
                         ("ISSUE-0001/R1/C1=candidate",))
        for argv in ((*FOCUS, *resolve),  # not a resume
                     (*CUSTOM, "--dynamic-mode", "enforce", "--resume", *resolve),
                     (*FOCUS, "--resume", "--focus-resolve", "ISSUE-0001/R1/C4=candidate"),
                     (*FOCUS, "--resume", "--focus-resolve", "ISSUE-0001/R4/C1=candidate"),
                     (*FOCUS, "--resume", "--focus-resolve", "ISSUE-0001/R1/C1=maybe")):
            with self.assertRaises(SystemExit, msg=argv):
                parse(*argv)

    def test_focus_fingerprint_binds_protocol_and_legacy_payload_has_no_focus_block(self):
        legacy = Coordinator(focus_config(self.root, dynamic_mode="enforce",
                                          dynamic_tolerance=0.05), orchestrator=object())
        self.assertNotIn("dynamic_focus", legacy._optimization_fingerprint_payload())
        cfg = focus_config(self.root)
        focus = FocusCoordinator(cfg, orchestrator=object())
        payload = focus._optimization_fingerprint_payload()
        self.assertEqual(payload["dynamic_focus"], cfg.focus_protocol())
        self.assertEqual(payload["dynamic_mode"], "dynamic-focus")
        legacy_state = RunState(api_provider=cfg.api_provider,
                                orchestrator_model=cfg.orchestrator_model,
                                agent_model=cfg.agent_model,
                                optimization_fingerprint=legacy._optimization_fingerprint())
        with self.assertRaises(RuntimeError):
            focus._validate_resume_configuration(legacy_state)

    def test_resume_without_focus_state_is_rejected(self):
        cfg = focus_config(self.root, resume=True)
        with self.assertRaisesRegex(RuntimeError, "missing"):
            FocusCoordinator(cfg, orchestrator=object())._initialize()

    def test_legacy_evaluation_serialization_is_unchanged(self):
        expected = {
            "profile", "available", "comparable", "dynamic_penalty", "breakdown", "reason",
            "artifact_dir", "comparison", "candidate_available", "baseline_commit",
            "candidate_commit", "baseline_artifact_dir", "candidate_artifact_dir", "diagnostics",
        }
        self.assertEqual({f.name for f in fields(DynamicEvaluation)}, expected)
        self.assertEqual(set(DynamicEvaluation("ferretdb", True, True).safe_dict()), expected)

    def test_orchestrator_tool_mapping(self):
        legacy = Orchestrator.__new__(Orchestrator)
        focus = FocusOrchestrator.__new__(FocusOrchestrator)
        for call in ("assignment", "stuck_evaluation", "unknown"):
            self.assertIs(legacy._tool_for_call(call), focus._tool_for_call(call))
        self.assertEqual(legacy._tool_for_call("assignment")["name"], "submit_assignment")
        self.assertIsNone(legacy._tool_for_call("focus_assignment"))
        self.assertEqual(focus._tool_for_call("focus_assignment")["name"],
                         "submit_focus_assignment")

    def test_assignment_validation(self):
        good = {"issue_id": "ISSUE-0001", "reasoning": "r", "directions": [
            {"candidate_id": "C1", "mechanism": "cache parsed filter", "description": "a"},
            {"candidate_id": "C2", "mechanism": "avoid per-document allocation", "description": "b"},
            {"candidate_id": "C3", "mechanism": "batch index lookups", "description": "c"}]}
        assignment, error = validate_focus_assignment(good, {"ISSUE-0001"})
        self.assertEqual(error, "")
        self.assertEqual([d["candidate_id"] for d in assignment["directions"]], ["C1", "C2", "C3"])
        reworded = {**good, "directions": [dict(d) for d in good["directions"]]}
        reworded["directions"][2]["mechanism"] = "Cache  parsed-filter"
        bad_cases = [
            ({**good, "issue_id": "ISSUE-9"}, {"ISSUE-0001"}, ""),
            ({**good, "directions": good["directions"][:2]}, {"ISSUE-0001"}, ""),
            (reworded, {"ISSUE-0001"}, ""),
            (good, {"ISSUE-0001", "ISSUE-0002"}, "ISSUE-0002"),
            ("not json", {"ISSUE-0001"}, ""),
        ]
        for payload, allowed, fixed in bad_cases:
            self.assertIsNone(validate_focus_assignment(payload, allowed, fixed)[0])


if __name__ == "__main__":
    unittest.main()
