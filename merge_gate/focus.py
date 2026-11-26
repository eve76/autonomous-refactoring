"""Candidate evaluation and selected-candidate merge for dynamic-focus.

Unlike :class:`merge_gate.gate.MergeGate.run`, evaluation here never
rebases, reverts, or merges.  Every candidate of a round is evaluated
against the same immutable baseline commit and the same saved rolling
dynamic measurement.  Only the coordinator's selected winner reaches
:meth:`FocusCandidateGate.merge_selected`.

The legacy gate helpers (dirty/scope/patch capture/build/test/static) are
reused unchanged; the legacy gate and dynamic runner are not modified.
"""

from __future__ import annotations

import fnmatch
import json
import math
import os
import shutil
import subprocess
import time
from pathlib import Path, PurePosixPath

from analysis import focus_score
from analysis.tools import StaticAnalysisError
from coordination import gate_attempts
from coordination import issue_history
from merge_gate.gate import MergeGate


# Tests and benchmark definitions must not change: the dynamic score would
# otherwise reward shrinking the measured workload.  FerretDB benchmarks and
# tests both live in ``*_test.go``; MongoDB Query uses ``*_test.cpp`` and
# ``*_bm.cpp``.
PROTECTED_PATTERNS = {
    "ferretdb": ("*_test.go",),
    "mongodb-query": ("*_test.cpp", "*_bm.cpp"),
}
# Directories (relative to the target subdirectory) that hold benchmark
# harnesses and their input data.  FerretDB's benchmarks run inside the
# separate ``integration/`` Go module, whose ``setup/`` and ``shareddata/``
# packages define the measured workload and data sets.
PROTECTED_DIRS = {
    "ferretdb": ("integration/",),
}

# Statuses after which a candidate is final and its patch is recorded in the
# issue history used by duplicate detection.  Infrastructure/uncertain
# dynamic failures are re-evaluated on resume and are therefore not final.
REEVALUATE_STATUSES = ("dynamic_infrastructure", "dynamic_uncertain")


class FocusIntegrityError(RuntimeError):
    """Repository or rolling-baseline state differs from the focus record."""


def protected_paths(profile: str, paths: list[str], target_subdir: str = ".") -> list[str]:
    patterns = PROTECTED_PATTERNS.get(profile, ())
    dirs = PROTECTED_DIRS.get(profile, ())
    prefix = "" if target_subdir in (".", "") else target_subdir.strip("/") + "/"

    def relative(path: str) -> str:
        return path[len(prefix):] if prefix and path.startswith(prefix) else path

    return sorted(
        path for path in paths
        if any(fnmatch.fnmatch(PurePosixPath(path).name, p) for p in patterns)
        or any(relative(path).startswith(d) for d in dirs)
    )


class FocusCandidateGate(MergeGate):
    def __init__(self, *args, profile: str, **kwargs):
        super().__init__(*args, **kwargs)
        self.profile = profile

    # -- evaluation ----------------------------------------------------

    def evaluate_candidate(
        self,
        *,
        candidate_id: str,
        round_number: int,
        baseline_commit: str,
        candidate_commit: str,
        static_before: float,
        artifact_dir: Path,
    ) -> dict:
        """Evaluate one pinned candidate; never mutate integration state."""
        result: dict = {
            "candidate_id": candidate_id,
            "round": round_number,
            "baseline_commit": baseline_commit,
            "candidate_commit": candidate_commit,
            "static_before": float(static_before),
            "total_before": focus_score.total_before(static_before),
            "eligible": False,
            "status": "",
            "reason": "",
            "failure_cause": "",
            "started_at": time.time(),
        }
        integration = self._rev_parse(self.repo_root, self.integration_branch)
        if integration != baseline_commit:
            raise FocusIntegrityError(
                f"integration branch is {integration[:12]!r}, expected round "
                f"baseline {baseline_commit[:12]!r}"
            )
        try:
            self._evaluate_into(result, artifact_dir)
        finally:
            result["finished_at"] = time.time()
        if result["status"] not in REEVALUATE_STATUSES:
            self._record_history(result)
        return result

    def _evaluate_into(self, result: dict, artifact_dir: Path) -> None:
        baseline = result["baseline_commit"]
        commit = result["candidate_commit"]

        def stop(status: str, reason: str, cause: str = "candidate") -> None:
            result.update(status=status, reason=reason, failure_cause=cause)

        if self._rev_parse(self.worktree, "HEAD") != commit:
            return stop("invalid_commit", "worktree is not at the pinned candidate commit")
        if commit == baseline or self._git(
            ["merge-base", "--is-ancestor", baseline, commit]
        ) != 0:
            return stop("invalid_commit", "candidate does not descend from the round baseline")
        if self._is_dirty():
            return stop("invalid_commit", "candidate worktree has uncommitted changes")
        out_of_scope = self._out_of_scope_paths()
        if out_of_scope:
            return stop("out_of_scope", "changed paths outside target: " + ", ".join(out_of_scope[:5]))

        self._capture_patch_and_check_duplicate()
        meta = dict(self._patch_metadata)
        result["patch"] = meta
        if not meta.get("patch_id"):
            return stop("empty_diff", "candidate has no effective diff")
        protected = protected_paths(
            self.profile, meta.get("changed_files", []), self.target_subdir,
        )
        if protected:
            return stop(
                "protected_path",
                "tests or benchmark definitions changed: " + ", ".join(protected[:5]),
            )
        if self._is_duplicate(meta["patch_id"], commit, result["candidate_id"], result["round"]):
            return stop("duplicate_patch", "patch duplicates an earlier candidate of this issue")

        build = self._build()
        result["build"] = {"returncode": build.returncode, "timed_out": build.timed_out}
        if build.returncode != 0:
            return stop("build_timeout" if build.timed_out else "build_failed",
                        f"build exited {build.returncode}")
        test = self._test()
        result["test"] = {"returncode": test.returncode, "timed_out": test.timed_out}
        if test.returncode != 0:
            return stop("test_timeout" if test.timed_out else "test_failed",
                        f"tests exited {test.returncode}")

        infra = self._dynamic_precheck(baseline)
        if infra:
            return stop("dynamic_infrastructure", infra, cause="infrastructure")
        try:
            evaluation = self._dynamic_runner().evaluate(
                self.repo_root, self.worktree, artifact_dir,
            )
        except Exception as exc:
            result["dynamic_evaluation"] = None
            return stop("dynamic_uncertain",
                        f"dynamic evaluator raised {type(exc).__name__}", cause="uncertain")
        result["dynamic_evaluation"] = evaluation.safe_dict()
        result["dynamic_measured"] = bool(evaluation.available and evaluation.candidate_available)
        if not evaluation.available or not evaluation.candidate_available:
            return stop("dynamic_uncertain",
                        evaluation.reason or "candidate benchmark run incomplete",
                        cause="uncertain")
        if not evaluation.comparable:
            return stop("dynamic_candidate_failure",
                        evaluation.reason or "benchmark cases are not comparable")
        try:
            dynamic, breakdown = focus_score.dynamic_score(
                self.profile,
                focus_score.comparison_ratios(self.profile, evaluation.comparison),
                dict(self.dynamic_config.get("dynamic_weights", {})),
            )
        except focus_score.FocusScoreError as exc:
            return stop("dynamic_candidate_failure", str(exc))
        result["dynamic_score"] = dynamic
        result["dynamic_breakdown"] = breakdown
        result["case_means"] = case_means(self.profile, evaluation.comparison, side="candidate")

        try:
            static_after = self._compute_penalty(self._worktree_target())
        except (StaticAnalysisError, OSError, ValueError) as exc:
            return stop("static_unavailable", f"static analysis failed: {type(exc).__name__}")
        result["static_after"] = static_after
        total = focus_score.total_after(static_after, dynamic)
        result["total_after"] = total
        if not math.isfinite(total):
            return stop("not_finite", "total score is not finite")
        if total < result["total_before"]:
            result.update(status="eligible", eligible=True)
        else:
            stop("not_improved", "T_after is not strictly below T_before")

    def _dynamic_runner(self):
        if self.dynamic_evaluator is None:
            from dynamic_metrics.runner import DynamicBenchmarkRunner
            self.dynamic_evaluator = DynamicBenchmarkRunner(self.dynamic_config)
        return self.dynamic_evaluator

    def _dynamic_precheck(self, baseline_commit: str) -> str:
        """Return a reason when shared benchmark infrastructure is missing.

        Every check is about shared state that no candidate can change, so a
        failure here is a confirmed infrastructure failure.  No benchmark is
        run and the baseline is never re-measured.
        """
        state_path = Path(str(self.dynamic_config.get("dynamic_baseline_state_path", "")))
        try:
            state = json.loads(state_path.read_text())
        except (OSError, json.JSONDecodeError):
            return "rolling dynamic baseline pointer is unreadable"
        if state.get("commit") != baseline_commit:
            return "rolling dynamic baseline pointer does not match the round baseline"
        if not Path(str(state.get("measurement_dir", ""))).is_dir():
            return "saved baseline measurement directory is missing"
        if self.profile == "ferretdb":
            name = str(self.dynamic_config.get("dynamic_ferretdb_url_env", ""))
            if not os.environ.get(name):
                return f"FerretDB benchmark environment variable {name} is not set"
        elif self.profile == "mongodb-query":
            binary = str(self.dynamic_config.get("dynamic_bazel_binary", "bazel"))
            if shutil.which(binary) is None:
                return f"benchmark build tool {binary!r} is not available"
        return ""

    def _is_duplicate(self, patch_id: str, commit: str, candidate_id: str,
                      round_number: int) -> bool:
        if self.issue_history_dir is None or not self.issue_id:
            return False
        path = issue_history.history_path(self.issue_history_dir, self.issue_id)

        def same_slot(record: dict) -> bool:
            # Only a resumed re-evaluation of this very slot is exempt; the
            # same commit or patch in another slot or round is a duplicate.
            return (record.get("candidate_id") == candidate_id
                    and record.get("round") == round_number
                    and record.get("commit_hash") == commit)

        return any(
            record.get("patch_id") == patch_id
            and not same_slot(record)
            and record.get("outcome") not in (
                gate_attempts.FF_RACE, gate_attempts.FF_RACE_EXHAUSTED,
            )
            for record in issue_history.load(path)
        )

    def _record_history(self, result: dict) -> None:
        meta = result.get("patch") or {}
        if self.issue_history_dir is None or not self.issue_id or not meta.get("patch_id"):
            return
        issue_history.append(
            issue_history.history_path(self.issue_history_dir, self.issue_id),
            {
                "issue_id": self.issue_id,
                "agent": self.agent_id,
                "outcome": f"focus_{result['status']}",
                "candidate_id": result["candidate_id"],
                "round": result["round"],
                "reason": result.get("reason", ""),
                "patch_id": meta.get("patch_id", ""),
                "patch_file": meta.get("patch_file", ""),
                "base_commit": result["baseline_commit"],
                "commit_hash": result["candidate_commit"],
                "strategy": meta.get("strategy", ""),
                "changed_files": meta.get("changed_files", []),
                "dynamic_score": result.get("dynamic_score"),
                "static_after": result.get("static_after"),
                "total_after": result.get("total_after"),
            },
        )

    # -- merge of the selected winner ------------------------------------

    def merge_selected(self, *, baseline_commit: str, candidate_commit: str,
                       evaluation) -> str:
        """Fast-forward and promote idempotently under the dynamic merge lock.

        Returns ``merged``, ``promoted`` (Git already advanced) or
        ``already_promoted``.  Any other state raises without changes.
        """
        self._check_evaluation_identity(baseline_commit, candidate_commit, evaluation)
        with self._dynamic_merge_lock():
            integration = self._rev_parse(self.repo_root, self.integration_branch)
            pointer = self._pointer_commit()
            if integration == baseline_commit and pointer == baseline_commit:
                if self._rev_parse(self.repo_root, candidate_commit) != candidate_commit:
                    raise FocusIntegrityError("selected candidate commit is missing")
                self._git(["checkout", self.integration_branch], cwd=self.repo_root)
                if self._git(["merge", "--ff-only", candidate_commit], cwd=self.repo_root) != 0:
                    raise FocusIntegrityError("fast-forward of the selected candidate failed")
                self._promote(evaluation)
                return "merged"
            if integration == candidate_commit and pointer == baseline_commit:
                self._promote(evaluation)
                return "promoted"
            if integration == candidate_commit and pointer == candidate_commit:
                return "already_promoted"
            raise FocusIntegrityError(
                f"unexpected merge state: integration={integration[:12]!r} "
                f"pointer={pointer[:12]!r} baseline={baseline_commit[:12]!r} "
                f"candidate={candidate_commit[:12]!r}"
            )

    def _check_evaluation_identity(self, baseline_commit: str, candidate_commit: str,
                                   evaluation) -> None:
        """Fail closed before any Git change if the measurement is not the
        complete, comparable measurement of exactly this candidate."""
        problems = []
        if evaluation.profile != self.profile:
            problems.append(f"profile {evaluation.profile!r} != {self.profile!r}")
        if evaluation.baseline_commit != baseline_commit:
            problems.append("measured baseline commit differs from the round baseline")
        if evaluation.candidate_commit != candidate_commit:
            problems.append("measured candidate commit differs from the selected commit")
        if not (evaluation.available and evaluation.comparable
                and evaluation.candidate_available):
            problems.append("measurement is not available and comparable")
        if not evaluation.candidate_artifact_dir:
            problems.append("measurement has no candidate artifact directory")
        if problems:
            raise FocusIntegrityError("merge refused: " + "; ".join(problems))

    def _promote(self, evaluation) -> None:
        promote = getattr(self._dynamic_runner(), "promote_candidate", None)
        if promote is None:
            raise FocusIntegrityError("dynamic runner cannot promote candidates")
        promote(evaluation)

    def _pointer_commit(self) -> str:
        state_path = Path(str(self.dynamic_config.get("dynamic_baseline_state_path", "")))
        try:
            return str(json.loads(state_path.read_text()).get("commit", ""))
        except (OSError, json.JSONDecodeError) as exc:
            raise FocusIntegrityError("rolling dynamic baseline pointer is unreadable") from exc

    @staticmethod
    def _rev_parse(cwd: Path, ref: str) -> str:
        out = subprocess.run(
            ["git", "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}"],
            cwd=str(cwd), capture_output=True, text=True,
        )
        return out.stdout.strip() if out.returncode == 0 else ""


def case_label(profile: str, key: dict) -> str:
    if profile == "ferretdb":
        return str(key.get("case_name", ""))
    parts = [str(key.get("target", "")), str(key.get("run_name", ""))]
    if key.get("workload_label"):
        parts.append(str(key["workload_label"]))
    return ":".join(parts)


def case_means(profile: str, comparison: dict | None, side: str) -> dict[str, dict]:
    """Absolute per-case means of one side of a runner comparison dict.

    MongoDB values are the native aggregate ``real_time`` (Google Benchmark
    aggregate JSON); individual repetition samples are not stored there.
    """
    means: dict[str, dict] = {}
    for case in (comparison or {}).get("comparisons", []):
        if not isinstance(case, dict) or case.get("status") != "available":
            continue
        label = case_label(profile, case.get("key") or {})
        if profile == "ferretdb":
            means[label] = {
                "ns_per_op": case.get(f"{side}_ns_per_op_mean"),
                "bytes_per_op": case.get(f"{side}_bytes_per_op_mean"),
            }
        else:
            metric = case.get(side) or {}
            means[label] = {"real_time_ns": metric.get("real_time_ns")}
    return means
