"""Coordinator for ``--dynamic-mode dynamic-focus``.

Protocol (fixed): three Analysts discover performance issues; for one issue
the Orchestrator assigns three distinct directions; three Programmers
implement them in parallel from the same baseline commit; the coordinator
evaluates the three commits serially (build, test, dynamic, static) without
merging, and merges at most the candidate with the lowest strictly improving
total score.  An issue gets at most three rounds.  Global stagnation counts
fully processed issues without an accepted candidate.

Lifecycle, budgets, quota handling, worktrees and summaries reuse the legacy
Coordinator.  Focus progress is persisted atomically under
``<run>/focus`` and ``<run>/focus_state.json`` before every action it
describes, so an interrupted run resumes without repeating finished work and
without a duplicate merge.
"""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
import time
from pathlib import Path

from agents.focus_sessions import (
    CANDIDATE_IDS,
    FocusAnalystSession,
    FocusOrchestrator,
    FocusProgrammerSession,
    validate_focus_assignment,
)
from agents.orchestrator import SubscriptionQuotaExhausted
from analysis import focus_score
from analysis.penalty import format_breakdown
from config import FOCUS_ROUNDS_PER_ISSUE, FOCUS_STAGNATION_LIMIT, parse_focus_resolution
from coordination import gate_attempts
from coordination import penalty_history as ph
from coordination.backlog import DONE, IN_PROGRESS, SKIPPED, TODO
from coordination.coordinator import Coordinator
from merge_gate.focus import (
    REEVALUATE_STATUSES,
    FocusCandidateGate,
    FocusIntegrityError,
    case_means,
)


FOCUS_ISSUE_SKIPPED = "focus_issue_skipped"
SKIP_REASON = "dynamic-focus: no eligible candidate in three rounds"
# Implementation statuses that require (re)running the candidate's session.
RERUN_STATUSES = ("running", "unfinished")


class FocusStateError(RuntimeError):
    """A critical focus record could not be persisted or read."""


def write_json_atomic(path: Path, payload) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
        try:
            with os.fdopen(fd, "w") as handle:
                json.dump(payload, handle, indent=2, sort_keys=True)
                handle.write("\n")
            os.replace(tmp, path)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
    except (OSError, TypeError, ValueError) as exc:
        raise FocusStateError(f"cannot persist {path}: {exc}") from exc


def read_json(path: Path):
    try:
        return json.loads(path.read_text())
    except FileNotFoundError:
        return None
    except (OSError, json.JSONDecodeError) as exc:
        raise FocusStateError(f"cannot read {path}: {exc}") from exc


class FocusCoordinator(Coordinator):
    programmer_session_cls = FocusProgrammerSession
    analyst_session_cls = FocusAnalystSession

    def __init__(self, cfg, orchestrator=None, *, dynamic_runner=None, gate_factory=None):
        super().__init__(
            cfg, orchestrator if orchestrator is not None else FocusOrchestrator(cfg),
        )
        self.focus: dict | None = None
        self.dynamic_runner = dynamic_runner
        self.gate_factory = gate_factory
        self.focus_terminations: dict[str, str] = {}
        self.active_round: dict | None = None

    # -- paths -----------------------------------------------------------

    @property
    def focus_state_path(self) -> Path:
        return self.cfg.run_results_path / "focus_state.json"

    @property
    def focus_root(self) -> Path:
        return self.cfg.run_results_path / "focus"

    def _round_dir(self, issue_id: str, round_number: int) -> Path:
        return self.focus_root / issue_id / f"R{round_number}"

    def _candidate_path(self, issue_id: str, round_number: int, cid: str) -> Path:
        return self._round_dir(issue_id, round_number) / f"{cid}.json"

    @staticmethod
    def _slot(cid: str) -> str:
        return f"PROG_{int(cid[1:])}"

    def _ref_name(self, issue_id: str, round_number: int, cid: str) -> str:
        return f"refs/focus/{self.cfg.run_id}/{issue_id}/R{round_number}/{cid}"

    # -- persistence -----------------------------------------------------

    def _save_focus(self) -> None:
        write_json_atomic(self.focus_state_path, self.focus)

    def _load_candidate(self, issue_id: str, round_number: int, cid: str) -> dict | None:
        return read_json(self._candidate_path(issue_id, round_number, cid))

    def _save_candidate(self, record: dict) -> None:
        write_json_atomic(
            self._candidate_path(record["issue_id"], record["round"], record["candidate_id"]),
            record,
        )

    def _append_candidate_log(self, record: dict) -> None:
        path = self.cfg.run_results_path / "focus_candidates.jsonl"
        try:
            with path.open("a") as handle:
                handle.write(json.dumps(record, sort_keys=True) + "\n")
        except (OSError, TypeError, ValueError) as exc:
            raise FocusStateError(f"cannot append {path}: {exc}") from exc

    # -- lifecycle -------------------------------------------------------

    def _initialize(self) -> None:
        # Focus state is restored before legacy initialisation can reset
        # worktrees or return the active issue to TODO.
        if self.cfg.resume:
            self.focus = read_json(self.focus_state_path)
            if not isinstance(self.focus, dict):
                raise RuntimeError(
                    f"cannot resume dynamic-focus run: missing {self.focus_state_path}"
                )
            if self.focus.get("protocol") != self.cfg.focus_protocol():
                raise RuntimeError("cannot resume dynamic-focus run with a different protocol")
        else:
            if self.focus_state_path.exists():
                raise RuntimeError(
                    f"run {self.cfg.run_id!r} already has focus state; use a new "
                    "--run-id or pass --resume"
                )
            self.focus = {
                "version": 1,
                "protocol": self.cfg.focus_protocol(),
                "references": [],
                "finished": [],
                "active": None,
                "pending_merge": None,
                "no_progress": 0,
                "evaluation_counter": 0,
            }
            self.cfg.run_results_path.mkdir(parents=True, exist_ok=True)
            self._save_focus()
        # Refuse an undiagnosed resume before legacy initialisation changes
        # anything; the diagnoses are applied once worktrees exist.
        resolutions = self._check_resolutions()
        super()._initialize()
        if not self.focus["references"]:
            self._record_initial_baseline()
        self._reconcile_finished()
        self.stagnation.limit = FOCUS_STAGNATION_LIMIT
        self.stagnation.counter = self._trailing_skips()
        self._apply_resolutions(resolutions)
        reference = self.focus["references"][-1]
        integration = FocusCandidateGate._rev_parse(self.cfg.repo_root, self.cfg.integration_branch)
        if integration != reference["commit"]:
            raise FocusIntegrityError(
                "integration branch does not match the current focus reference"
            )

    def _recover_backlog_after_resume(self) -> None:
        keep = set()
        for key in ("active", "pending_merge"):
            if (self.focus or {}).get(key):
                keep.add(self.focus[key]["issue_id"])
        recovered = 0
        for iid, item in self.backlog.snapshot().items.items():
            if item.status == IN_PROGRESS and iid not in keep:
                self.backlog.return_to_todo(iid)
                recovered += 1
        for iid in keep:
            self.backlog.mark_in_progress(iid, "FOCUS")
        self.backlog.persist()
        if recovered:
            print(f"[focus] returned {recovered} interrupted issue(s) to TODO")

    def _reconcile_finished(self) -> None:
        """Re-apply finished outcomes whose backlog or history update was
        interrupted: focus state is always written first, so it wins."""
        items = self.backlog.snapshot().items
        recorded = {
            e.get("issue_id") for e in self.history.events
            if e.get("event") == FOCUS_ISSUE_SKIPPED
        }
        changed, streak = False, 0
        for entry in self.focus["finished"]:
            iid = entry["issue_id"]
            status = items[iid].status if iid in items else None
            if entry["outcome"] == "accepted":
                streak = 0
                if status not in (None, DONE):
                    self.backlog.mark_done(iid)
                    changed = True
                continue
            streak += 1
            if status not in (None, DONE, SKIPPED):
                self.backlog.mark_skipped(iid, SKIP_REASON)
                changed = True
            if iid not in recorded:
                self.history.record(
                    FOCUS_ISSUE_SKIPPED, penalty=self.current_penalty, issue_id=iid,
                    stagnation_counter=streak, reconciled_on_resume=True,
                )
        if changed:
            self.backlog.persist()
            print("[focus] reconciled backlog with finished focus outcomes")

    def _unresolved_uncertain(self) -> list[tuple[str, int, str]]:
        active = self.focus.get("active")
        if not active:
            return []
        found = []
        for cid in CANDIDATE_IDS:
            record = self._load_candidate(active["issue_id"], active["round"], cid) or {}
            ev = record.get("evaluation") or {}
            if ev.get("status") == "dynamic_uncertain" and not ev.get("operator_resolution"):
                found.append((active["issue_id"], active["round"], cid))
        return found

    def _check_resolutions(self) -> dict[tuple[str, int, str], str]:
        """Match operator diagnoses (--focus-resolve) to uncertain dynamic
        failures.  Nothing is inferred: a resume that still has an
        undiagnosed uncertain failure is refused before any model call."""
        requested: dict[tuple[str, int, str], str] = {}
        for raw in self.cfg.focus_resolutions:
            key, verdict = parse_focus_resolution(raw)
            requested[key] = verdict
        unresolved = self._unresolved_uncertain()
        unknown = sorted(set(requested) - set(unresolved))
        if unknown:
            raise RuntimeError(
                "--focus-resolve names no unresolved uncertain dynamic failure: "
                + ", ".join(f"{i}/R{r}/{c}" for i, r, c in unknown)
            )
        missing = [k for k in unresolved if k not in requested]
        if missing:
            raise RuntimeError(
                "uncertain dynamic failure(s) need a diagnosis before resuming; pass "
                + " ".join(f"--focus-resolve {i}/R{r}/{c}=candidate|infrastructure"
                           for i, r, c in missing)
            )
        return requested

    def _apply_resolutions(self, requested: dict[tuple[str, int, str], str]) -> None:
        for (issue_id, round_number, cid), verdict in sorted(requested.items()):
            record = self._load_candidate(issue_id, round_number, cid)
            ev = record["evaluation"]
            ev["operator_resolution"] = {"verdict": verdict, "at": time.time()}
            if verdict == "candidate":
                ev.update(
                    status="dynamic_candidate_failure",
                    failure_cause="candidate",
                    reason=ev["reason"] + " (operator diagnosis: candidate-caused)",
                )
                # History first: a crash before the save only repeats the
                # diagnosis request, never loses the duplicate-check record.
                self._make_gate(self._slot(cid), issue_id)._record_history(ev)
            # "infrastructure" keeps dynamic_uncertain, which is re-evaluated;
            # the old result is kept under superseded_evaluations.
            self._save_candidate(record)
            print(f"[focus] {issue_id}/R{round_number}/{cid}: operator diagnosis {verdict}")

    def _initialize_dynamic_baseline(self) -> None:
        # A merge interrupted after the Git fast-forward must be completed
        # before the base method looks for a baseline at HEAD; otherwise it
        # would re-measure the merged commit.
        if self.focus.get("pending_merge"):
            self._complete_pending_merge()
        super()._initialize_dynamic_baseline()

    def _record_initial_baseline(self) -> None:
        state = read_json(self.cfg.dynamic_baseline_state_path) or {}
        commit = str(state.get("commit", ""))
        measurement_dir = str(state.get("measurement_dir", ""))
        if not commit or not measurement_dir:
            raise FocusStateError("initial dynamic baseline pointer is missing")
        comparison = self._self_comparison(Path(measurement_dir), commit, state)
        self_score, _ = focus_score.dynamic_score(
            self.cfg.production_profile,
            focus_score.comparison_ratios(self.cfg.production_profile, comparison),
            self.cfg.dynamic_weights,
        )
        means = case_means(self.cfg.production_profile, comparison, side="baseline")
        baseline = {
            "commit": commit,
            "profile": self.cfg.production_profile,
            "measurement": {
                "repetitions": state.get("repetitions"),
                "warmup": "one native warm-up run before the formal repetitions",
                "targets": state.get("targets", []),
                "native_artifacts": measurement_dir,
                "aggregation": (
                    "Google Benchmark aggregate JSON; individual repetition "
                    "samples are not stored"
                    if self.cfg.production_profile == "mongodb-query"
                    else "arithmetic mean of native go test samples"
                ),
            },
            "case_means": means,
            "static_penalty": self.current_penalty,
            "static_breakdown": self.metric_breakdown,
            "self_dynamic_score": self_score,
            "total_before": focus_score.total_before(self.current_penalty, self_score),
            "recorded_at": time.time(),
        }
        path = self.focus_root / "baseline.json"
        if not path.exists():
            write_json_atomic(path, baseline)
        self.focus["references"].append({
            "commit": commit,
            "measurement_dir": measurement_dir,
            "static_penalty": self.current_penalty,
            "case_means": means,
            "source": "initial",
        })
        self._save_focus()

    def _self_comparison(self, measurement_dir: Path, commit: str, state: dict) -> dict:
        """Compare the saved baseline with itself: D(S|S) == 0, no re-run."""
        from dynamic_metrics.compare import compare_ferretdb_metrics, compare_mongodb_real_time
        from dynamic_metrics.ferretdb import parse_ferretdb_benchmark_text

        runner = self._runner()
        if self.cfg.production_profile == "mongodb-query":
            targets = tuple(str(t) for t in state.get("targets", ()))
            measured = runner._load_mongo_measurement(measurement_dir, targets, commit, "baseline")
            return compare_mongodb_real_time(measured, measured).to_dict()
        log = measurement_dir / "run_logs" / "run.log"
        measured = parse_ferretdb_benchmark_text(
            log.read_text(), source_output=str(log), run_id="baseline",
        )
        return compare_ferretdb_metrics(measured, measured).to_dict()

    def _shutdown(self) -> None:
        # Record unfinished candidates (with evidence) before the base
        # shutdown removes their worktrees.  Pinned refs are never removed.
        for slot in list(self.programmer_futures):
            try:
                self.programmer_sessions[slot].kill()
            except Exception:
                pass
        for slot, future in list(self.programmer_futures.items()):
            try:
                future.result(timeout=60)
            except Exception:
                pass
            try:
                self._finish_candidate(slot, future)
            except Exception as exc:
                print(f"[focus] could not record unfinished {slot}: {exc}")
            self.programmer_futures.pop(slot, None)
        if self.stop_reason == "" and self.stagnation.should_stop():
            self.stop_reason = "stagnation"
        super()._shutdown()

    # -- resume identity and summary --------------------------------------

    def _optimization_fingerprint_payload(self) -> dict:
        payload = super()._optimization_fingerprint_payload()
        payload["dynamic_focus"] = self.cfg.focus_protocol()
        return payload

    def _extend_summary(self, summary: dict) -> None:
        # Legacy gate-log counts do not apply: focus mode never writes
        # gate_attempts.jsonl.  Report them as not applicable, not as zero.
        for key in gate_attempts.summarize([]):
            summary["failures"][key] = None
        summary["dynamic_benchmarks"]["attempts"] = None
        summary["dynamic_benchmarks"]["attempts_source"] = "dynamic_focus"
        summary["dynamic_focus"] = self._focus_summary()

    def _focus_summary(self) -> dict:
        implementation: dict[str, int] = {}
        evaluation: dict[str, int] = {}
        rounds = 0
        for round_file in sorted(self.focus_root.glob("*/R*/round.json")):
            rounds += 1
            for cid in CANDIDATE_IDS:
                record = read_json(round_file.parent / f"{cid}.json") or {}
                status = (record.get("implementation") or {}).get("status", "not_started")
                implementation[status] = implementation.get(status, 0) + 1
                ev = record.get("evaluation")
                if ev:
                    evaluation[ev["status"]] = evaluation.get(ev["status"], 0) + 1
        focus = self.focus or {}
        finished = focus.get("finished", [])
        references = focus.get("references", [])
        return {
            "protocol": self.cfg.focus_protocol(),
            "issues_accepted": sum(1 for f in finished if f["outcome"] == "accepted"),
            "issues_skipped": sum(1 for f in finished if f["outcome"] == "skipped"),
            "finished_issues": finished,
            "rounds": rounds,
            "candidates_by_implementation_status": implementation,
            "candidates_by_evaluation_status": evaluation,
            "candidates_evaluated": sum(evaluation.values()),
            "candidates_eligible": evaluation.get("eligible", 0),
            "merges": self.history.merge_count(),
            "stagnation_counter": self.stagnation.counter,
            "original_reference": references[0] if references else None,
            "final_reference": references[-1] if references else None,
            "active": focus.get("active"),
            "pending_merge": focus.get("pending_merge"),
            "records": str(self.focus_root),
        }

    # -- main loop -------------------------------------------------------

    def _main_loop(self) -> None:
        try:
            self._focus_loop()
        except FocusStateError as exc:
            self.stop_reason = "focus_state_error"
            print(f"[focus] critical state error, stopping safely: {exc}")
        except FocusIntegrityError as exc:
            self.stop_reason = "focus_integrity_error"
            print(f"[focus] repository state mismatch, stopping: {exc}")

    def _focus_loop(self) -> None:
        while self.stop_reason == "":
            if self.stagnation.counter >= FOCUS_STAGNATION_LIMIT:
                # Also reached when a resumed run had already stopped here.
                self.stop_reason = "stagnation"
                return
            self._drain_queue()
            active = self.focus["active"]
            if active is None:
                if not self._todo_issue_ids():
                    self._run_analyst_wave()
                    if self.stop_reason:
                        return
                    if not self._todo_issue_ids():
                        if self.empty_analyst_scans >= self.cfg.empty_scan_limit:
                            self.stop_reason = "no_actionable_work"
                        continue
                assignment = self._assign(1, "")
                if assignment is not None:
                    self._open_round(assignment, 1)
                continue
            round_doc = read_json(
                self._round_dir(active["issue_id"], active["round"]) / "round.json"
            )
            if round_doc is None:
                assignment = self._assign(active["round"], active["issue_id"])
                if assignment is not None:
                    self._open_round(assignment, active["round"])
                continue
            self._run_round(round_doc)

    def _dispatch_allowed(self) -> bool:
        """Legacy budget/quota semantics: close new dispatch, then stop."""
        self._drain_queue()
        if self.subscription_quota_closed:
            self.stop_reason = "subscription_quota_exhausted"
            return False
        if self._check_token_budget():
            if not self.stop_reason:
                self.stop_reason = "budget_dispatch_closed"
            return False
        return True

    def _todo_issue_ids(self) -> list[str]:
        return sorted(
            iid for iid, item in self.backlog.snapshot().items.items()
            if item.status == TODO
        )

    def _issue_view(self, iid: str) -> dict:
        item = self.backlog.snapshot().items[iid]
        return {
            "id": iid, "file_path": item.file_path, "line": item.line,
            "severity": item.severity, "message": item.message,
        }

    def _agent_context(self) -> str:
        reference = self.focus["references"][-1]
        lines = [
            f"Current baseline commit: {reference['commit']}",
            f"Current static penalty P_static(S): {reference['static_penalty']}",
            f"T_before = 0.1 * P_static(S) = "
            f"{focus_score.total_before(reference['static_penalty'])}",
            "Benchmark cases and current baseline means:",
        ]
        for case, means in sorted(reference.get("case_means", {}).items()):
            lines.append(f"  {case}: " + ", ".join(f"{k}={v}" for k, v in sorted(means.items())))
        if self.metric_breakdown:
            lines += ["Static penalty breakdown:", self.metric_breakdown]
        return "\n".join(lines)

    # -- discovery -------------------------------------------------------

    def _run_analyst_wave(self) -> None:
        if not self._dispatch_allowed():
            return
        scenarios = sorted(self.focus["references"][-1].get("case_means", {}))
        context = self._agent_context()
        analysts = sorted(self.analyst_sessions)
        for index, aid in enumerate(analysts):
            session = self.analyst_sessions[aid]
            session.prepare_dispatch()
            self.analyst_futures[aid] = self.analyst_pool.submit(
                session.run, scenarios[index::len(analysts)], context, [],
            )
        while self.analyst_futures:
            self._reap_finished_futures()
            self._check_analyst_timeouts()
            self._check_token_budget()
            if self.analyst_futures:
                time.sleep(self.cfg.backlog_drain_interval_sec)
        self._drain_queue()
        if self.subscription_quota_closed:
            self.stop_reason = "subscription_quota_exhausted"

    # -- assignment ------------------------------------------------------

    def _feedback(self, issue_id: str, up_to_round: int) -> list[dict]:
        feedback = []
        for r in range(1, up_to_round):
            for cid in CANDIDATE_IDS:
                record = self._load_candidate(issue_id, r, cid)
                if not record:
                    continue
                impl = record.get("implementation") or {}
                ev = record.get("evaluation") or {}
                feedback.append({
                    "round": r,
                    "candidate_id": cid,
                    "assigned_mechanism": record["assigned"]["mechanism"],
                    "implemented_mechanism": (impl.get("protocol") or {}).get("implemented_mechanism"),
                    "implementation_status": impl.get("status"),
                    "evaluation_status": ev.get("status"),
                    "reason": ev.get("reason") or impl.get("reason"),
                    "dynamic_score": ev.get("dynamic_score"),
                    "static_after": ev.get("static_after"),
                    "total_after": ev.get("total_after"),
                    "total_before": ev.get("total_before"),
                    "log_path": impl.get("log_path"),
                })
        return feedback

    def _assign(self, round_number: int, fixed_issue_id: str) -> dict | None:
        if not self._dispatch_allowed():
            return None
        ids = [fixed_issue_id] if fixed_issue_id else self._todo_issue_ids()[
            : max(1, self.cfg.orchestrator_backlog_top_k)
        ]
        payload, error = None, ""
        try:
            payload = self.orchestrator.assign_focus(
                issues=[self._issue_view(i) for i in ids],
                round_number=round_number,
                fixed_issue_id=fixed_issue_id,
                context=self._agent_context(),
                feedback=self._feedback(fixed_issue_id, round_number) if fixed_issue_id else [],
            )
        except SubscriptionQuotaExhausted as exc:
            self.subscription_quota_closed = True
            self.stop_reason = "subscription_quota_exhausted"
            print(f"[focus] {exc}")
            return None
        except Exception as exc:
            error = f"orchestrator call failed: {type(exc).__name__}: {exc}"
        assignment = None
        if not error:
            assignment, error = validate_focus_assignment(payload, set(ids), fixed_issue_id)
        if assignment is None:
            self.focus["no_progress"] = int(self.focus.get("no_progress", 0)) + 1
            self._save_focus()
            print(f"[focus] invalid assignment ({error}); no round started")
            if self.focus["no_progress"] >= self.cfg.orchestrator_no_progress_limit:
                self.stop_reason = "orchestrator_no_progress"
            return None
        self.focus["no_progress"] = 0
        return assignment

    def _open_round(self, assignment: dict, round_number: int) -> None:
        issue_id = assignment["issue_id"]
        reference = self.focus["references"][-1]
        integration = FocusCandidateGate._rev_parse(self.cfg.repo_root, self.cfg.integration_branch)
        if integration != reference["commit"]:
            raise FocusIntegrityError("integration branch moved outside the focus protocol")
        round_dir = self._round_dir(issue_id, round_number)
        if any(round_dir.glob("C*.json")):
            raise FocusStateError(f"{round_dir} already has candidate records")
        static_before = float(reference["static_penalty"])
        write_json_atomic(round_dir / "round.json", {
            "issue_id": issue_id,
            "round": round_number,
            "issue": self._issue_view(issue_id),
            "baseline_commit": reference["commit"],
            "baseline_measurement_dir": reference["measurement_dir"],
            "static_before": static_before,
            "total_before": focus_score.total_before(static_before),
            "directions": assignment["directions"],
            "reasoning": assignment["reasoning"],
            "feedback": self._feedback(issue_id, round_number),
            "context": self._agent_context(),
            "created_at": time.time(),
        })
        self.focus["active"] = {"issue_id": issue_id, "round": round_number}
        self._save_focus()
        self.backlog.mark_in_progress(issue_id, "FOCUS")
        self.backlog.persist()
        print(f"[focus] {issue_id} round {round_number}: " + "; ".join(
            f"{d['candidate_id']}={d['mechanism']}" for d in assignment["directions"]
        ))

    # -- one round -------------------------------------------------------

    def _run_round(self, round_doc: dict) -> None:
        self.active_round = round_doc
        issue_id, round_number = round_doc["issue_id"], round_doc["round"]
        records = {c: self._load_candidate(issue_id, round_number, c) for c in CANDIDATE_IDS}
        pending = [
            c for c, rec in records.items()
            if rec is None or rec["implementation"]["status"] in RERUN_STATUSES
        ]
        if pending:
            if not self._dispatch_allowed():
                return
            self._implement(round_doc, pending)
            records = {c: self._load_candidate(issue_id, round_number, c) for c in CANDIDATE_IDS}
            statuses = [rec["implementation"]["status"] for rec in records.values()]
            if any(s in RERUN_STATUSES for s in statuses):
                if self.subscription_quota_closed:
                    self.stop_reason = "subscription_quota_exhausted"
                elif not self.stop_reason:
                    self.stop_reason = "focus_unfinished_candidates"
                return
            if all(s == "crashed" for s in statuses):
                # No candidate produced evidence: do not consume the round.
                for rec in records.values():
                    rec["implementation"]["status"] = "unfinished"
                    self._save_candidate(rec)
                self.stop_reason = "focus_round_all_crashed"
                return
        self._evaluate_round(round_doc, records)
        if self.stop_reason:
            return
        self._select(round_doc, records)

    # -- implementation --------------------------------------------------

    def _git(self, cwd: Path, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run(["git", *args], cwd=str(cwd), capture_output=True, text=True)

    def _reset_slot(self, slot: str, commit: str) -> Path:
        worktree = self.programmer_worktrees[slot]
        for args in (("reset", "--hard", commit), ("clean", "-fd")):
            if self._git(worktree, *args).returncode != 0:
                raise FocusIntegrityError(f"cannot reset {slot} worktree to {commit[:12]}")
        return worktree

    def _implement(self, round_doc: dict, pending: list[str]) -> None:
        issue_id, round_number = round_doc["issue_id"], round_doc["round"]
        directions = {d["candidate_id"]: d for d in round_doc["directions"]}
        for cid in pending:
            slot = self._slot(cid)
            previous = self._load_candidate(issue_id, round_number, cid) or {}
            self._reset_slot(slot, round_doc["baseline_commit"])
            record = {
                "candidate_id": cid,
                "slot": slot,
                "issue_id": issue_id,
                "round": round_number,
                "baseline_commit": round_doc["baseline_commit"],
                "assigned": directions[cid],
                "implementation": {
                    "status": "running",
                    "started_at": time.time(),
                    "previous_attempts": (
                        (previous.get("implementation") or {}).get("previous_attempts", [])
                        + ([previous["implementation"]] if previous.get("implementation") else [])
                    ),
                },
                "evaluation": None,
            }
            self._save_candidate(record)
            spec = {
                "issue": round_doc["issue"],
                "round": round_number,
                "candidate_id": cid,
                "baseline_commit": round_doc["baseline_commit"],
                "direction": directions[cid],
                "all_directions": round_doc["directions"],
                "feedback": round_doc.get("feedback", []),
                "context": round_doc.get("context", ""),
            }
            session = self.programmer_sessions[slot]
            session.prepare_dispatch()
            self.focus_terminations.pop(slot, None)
            self.last_stuck_eval.pop(slot, None)
            self.programmer_futures[slot] = self.programmer_pool.submit(
                session.run_candidate, spec,
            )
        while self.programmer_futures:
            for slot, future in list(self.programmer_futures.items()):
                if future.done():
                    self._finish_candidate(slot, future)
                    self.programmer_futures.pop(slot, None)
            if not self.programmer_futures:
                break
            # A ceiling closes future dispatch only; running work finishes.
            self._check_token_budget()
            if not self.subscription_quota_closed:
                self._check_candidates_stuck(round_doc)
            time.sleep(self.cfg.backlog_drain_interval_sec)

    def _check_candidates_stuck(self, round_doc: dict) -> None:
        """Legacy two-tier timeouts with candidate-specific consequences."""
        now = time.time()
        soft = []
        for slot in list(self.programmer_futures):
            if slot in self.focus_terminations:
                continue
            session = self.programmer_sessions[slot]
            runtime = session.runtime_sec()
            if runtime > self.cfg.programmer_timeout_sec:
                self._terminate_candidate(slot, "timeout")
            elif (runtime > self.cfg.issue_timeout_sec
                  and now - self.last_stuck_eval.get(slot, 0.0) >= self.cfg.stuck_eval_interval_sec):
                soft.append((slot, session))
        if not soft:
            return
        for slot, _ in soft:
            self.last_stuck_eval[slot] = now
        payload = [{
            "programmer_id": slot,
            "runtime_sec": session.runtime_sec(),
            "edits_made": session.edits_made(),
            "gate_invocations": 0,
            "assigned_issues": [f"{round_doc['issue_id']}/R{round_doc['round']}/C{slot[-1]}"],
            "recent_log": session.tail_log(),
        } for slot, session in soft]
        try:
            decision = self.orchestrator.evaluate_stuck(
                stuck=payload, stagnation=self.stagnation.counter,
                hard_timeout_sec=self.cfg.programmer_timeout_sec,
            )
        except SubscriptionQuotaExhausted as exc:
            self.subscription_quota_closed = True
            print(f"[focus] {exc}")
            return
        except Exception as exc:
            print(f"[focus] stuck-candidate evaluation failed: {exc}")
            return
        soft_slots = {slot for slot, _ in soft}
        for slot in decision.terminate:
            if slot in soft_slots:
                self._terminate_candidate(slot, "terminated_stuck")
        # The verdict may only end candidates; issue skips and global
        # stagnation are decided by the round protocol alone.
        log = self._round_dir(round_doc["issue_id"], round_doc["round"]) / "stuck_evaluations.jsonl"
        try:
            with log.open("a") as handle:
                handle.write(json.dumps({
                    "timestamp": now,
                    "candidates": sorted(soft_slots),
                    "terminate": decision.terminate,
                    "keep": decision.keep,
                    "ignored_infeasible_issues": decision.infeasible_issues,
                    "reasoning": decision.reasoning,
                }, sort_keys=True) + "\n")
        except OSError as exc:
            print(f"[focus] could not record stuck verdict: {exc}")

    def _terminate_candidate(self, slot: str, status: str) -> None:
        self.focus_terminations[slot] = status
        session = self.programmer_sessions[slot]
        session.kill()
        self.history.record(
            ph.TIMEOUT_KILL if status == "timeout" else ph.STUCK_TERMINATE,
            penalty=self.current_penalty,
            agent=slot,
            runtime_sec=round(session.runtime_sec(), 1),
            stagnation_counter=self.stagnation.counter,
        )
        print(f"[focus] terminated {slot} candidate ({status})")

    def _save_evidence_patch(self, worktree: Path, baseline: str, path: Path) -> str:
        committed = self._git(worktree, "diff", "--binary", f"{baseline}..HEAD").stdout
        # Include new files; the worktree is reset or removed afterwards.
        self._git(worktree, "add", "-A", "--intent-to-add")
        uncommitted = self._git(worktree, "diff", "--binary", "HEAD").stdout
        if not committed and not uncommitted:
            return ""
        try:
            path.write_text(
                "# committed changes since the round baseline\n" + committed
                + "\n# uncommitted changes\n" + uncommitted
            )
        except OSError:
            return ""
        return str(path)

    def _finish_candidate(self, slot: str, future) -> None:
        round_doc = self.active_round
        cid = f"C{slot.split('_')[-1]}"
        record = self._load_candidate(round_doc["issue_id"], round_doc["round"], cid)
        if record is None or record["implementation"]["status"] not in RERUN_STATUSES:
            return
        try:
            outcome = future.result(timeout=0) or {}
        except Exception as exc:
            outcome = {"exception": f"{type(exc).__name__}: {exc}"}
        worktree = self.programmer_worktrees[slot]
        baseline = round_doc["baseline_commit"]
        commit = FocusCandidateGate._rev_parse(worktree, "HEAD")
        impl = record["implementation"]
        impl.update({
            "finished_at": time.time(),
            "returncode": outcome.get("returncode"),
            "log_path": outcome.get("log_path", ""),
            "protocol": outcome.get("protocol"),
            "commit": commit,
        })
        terminated = self.focus_terminations.pop(slot, None)
        self.last_stuck_eval.pop(slot, None)
        evidence = self._candidate_path(round_doc["issue_id"], round_doc["round"], cid).with_suffix(".evidence.patch")
        if terminated:
            impl["status"] = terminated
            impl["evidence_patch"] = self._save_evidence_patch(worktree, baseline, evidence)
        elif outcome.get("aborted") or outcome.get("subscription_quota_exhausted"):
            if outcome.get("subscription_quota_exhausted"):
                self.subscription_quota_closed = True
            impl["status"] = "unfinished"
            impl["evidence_patch"] = self._save_evidence_patch(worktree, baseline, evidence)
        elif "exception" in outcome or outcome.get("returncode") not in (0, None):
            self.agent_crashes += 1
            impl["status"] = "crashed"
            impl["reason"] = outcome.get("exception") or f"agent exited {outcome.get('returncode')}"
        else:
            impl.update(self._classify_commit(worktree, baseline, commit, outcome.get("protocol")))
            if impl["status"] == "committed":
                ref = self._ref_name(round_doc["issue_id"], round_doc["round"], cid)
                if self._git(self.cfg.repo_root, "update-ref", ref, commit).returncode != 0:
                    raise FocusStateError(f"cannot pin candidate commit at {ref}")
                impl["ref"] = ref
        self._save_candidate(record)

    def _classify_commit(self, worktree: Path, baseline: str, commit: str, protocol) -> dict:
        """The coordinator verifies the commit itself; claims are recorded only."""
        if protocol and protocol.get("reported_status") == "abandoned":
            return {"status": "abandoned", "reason": protocol.get("summary", "")}
        if not commit or commit == baseline:
            return {"status": "no_commit", "reason": "no commit on top of the baseline"}
        if self._git(worktree, "merge-base", "--is-ancestor", baseline, commit).returncode != 0:
            return {"status": "invalid_commit", "reason": "commit does not descend from the baseline"}
        if self._git(worktree, "status", "--porcelain", "--untracked-files=no").stdout.strip():
            return {"status": "invalid_commit", "reason": "uncommitted tracked changes remain"}
        return {
            "status": "committed",
            "protocol_missing": protocol is None,
        }

    # -- evaluation ------------------------------------------------------

    def _dynamic_config(self) -> dict:
        return {
            "dynamic_mode": self.cfg.dynamic_mode,
            "dynamic_repetitions": self.cfg.dynamic_repetitions,
            "dynamic_max_cv": self.cfg.dynamic_max_cv,
            "dynamic_tolerance": self.cfg.dynamic_tolerance,
            "dynamic_weights": self.cfg.dynamic_weights,
            "dynamic_ferretdb_url_env": self.cfg.dynamic_ferretdb_url_env,
            "dynamic_bazel_binary": self.cfg.dynamic_bazel_binary,
            "dynamic_timeout_sec": self.cfg.dynamic_timeout_sec,
            "production_profile": self.cfg.production_profile,
            "dynamic_baseline_state_path": str(self.cfg.dynamic_baseline_state_path),
        }

    def _runner(self):
        if self.dynamic_runner is None:
            from dynamic_metrics.runner import DynamicBenchmarkRunner
            self.dynamic_runner = DynamicBenchmarkRunner(self._dynamic_config())
        return self.dynamic_runner

    def _make_gate(self, slot: str, issue_id: str):
        kwargs = dict(
            worktree=self.programmer_worktrees[slot],
            repo_root=self.cfg.repo_root,
            target_subdir=self.cfg.target_subdir,
            thresholds=self.cfg.thresholds,
            build_cmd=self.cfg.build_cmd,
            test_cmd=self.cfg.test_cmd,
            integration_branch=self.cfg.integration_branch,
            duplo_binary=self.cfg.duplo_binary,
            duplo_min_block_lines=self.cfg.duplo_min_block_lines,
            dupl_binary=self.cfg.dupl_binary,
            dupl_threshold_tokens=self.cfg.dupl_threshold_tokens,
            lizard_binary=self.cfg.lizard_binary,
            gocognit_binary=self.cfg.gocognit_binary,
            lizard_language=self.cfg.lizard_language,
            weights=self.cfg.weights,
            agent_id=slot,
            exclude_dirs=list(self.cfg.exclude_dirs),
            issue_id=issue_id,
            allowed_untracked_paths=self.cfg.gate_allowed_untracked_paths,
            issue_history_dir=self.cfg.issue_history_dir,
            build_timeout_sec=self.cfg.build_timeout_sec,
            test_timeout_sec=self.cfg.test_timeout_sec,
            dynamic_config=self._dynamic_config(),
            dynamic_evaluator=self._runner(),
            profile=self.cfg.production_profile,
        )
        factory = self.gate_factory or FocusCandidateGate
        return factory(**kwargs)

    def _shutdown_benchmark_build_server(self, worktree: Path) -> None:
        if self.cfg.production_profile == "mongodb-query":
            from merge_gate.cli import _shutdown_mongodb_bazel
            _shutdown_mongodb_bazel(worktree)

    def _evaluate_round(self, round_doc: dict, records: dict) -> None:
        issue_id, round_number = round_doc["issue_id"], round_doc["round"]
        for cid in CANDIDATE_IDS:
            record = records[cid]
            if record["implementation"]["status"] != "committed":
                continue
            ev = record.get("evaluation")
            if ev and ev["status"] not in REEVALUATE_STATUSES:
                continue  # completed evaluations are reused, never repeated
            if self.stop_reason:
                return  # e.g. SIGTERM: stop between candidates
            slot = self._slot(cid)
            commit = record["implementation"]["commit"]
            pinned = FocusCandidateGate._rev_parse(self.cfg.repo_root, record["implementation"]["ref"])
            if pinned != commit:
                raise FocusIntegrityError(f"pinned ref of {issue_id}/R{round_number}/{cid} changed")
            worktree = self._reset_slot(slot, commit)
            self.focus["evaluation_counter"] = int(self.focus.get("evaluation_counter", 0)) + 1
            index = self.focus["evaluation_counter"]
            self._save_focus()
            artifact_dir = (
                self.cfg.run_results_path / "benchmarks" / "focus" / issue_id
                / f"R{round_number}" / cid / f"evaluation-{index:04d}"
            )
            try:
                result = self._make_gate(slot, issue_id).evaluate_candidate(
                    candidate_id=cid,
                    round_number=round_number,
                    baseline_commit=round_doc["baseline_commit"],
                    candidate_commit=commit,
                    static_before=round_doc["static_before"],
                    artifact_dir=artifact_dir,
                )
            finally:
                self._shutdown_benchmark_build_server(worktree)
            result["evaluation_index"] = index
            if ev:
                record.setdefault("superseded_evaluations", []).append(ev)
            record["evaluation"] = result
            self._save_candidate(record)
            self._append_candidate_log({"issue_id": issue_id, **result})
            if result["status"] == "dynamic_infrastructure":
                self.stop_reason = "dynamic_infrastructure_failure"
                print(f"[focus] confirmed benchmark infrastructure failure: {result['reason']}")
                return
        self._classify_uncertain(round_doc, records)

    def _classify_uncertain(self, round_doc: dict, records: dict) -> None:
        """A dynamic failure without a confirmed cause is never attributed
        automatically: the run stops and the operator records a diagnosis
        with --focus-resolve on resume."""
        unresolved = [
            cid for cid in CANDIDATE_IDS
            if (records[cid].get("evaluation") or {}).get("status") == "dynamic_uncertain"
        ]
        if unresolved:
            self.stop_reason = "dynamic_failure_needs_diagnosis"
            print(
                f"[focus] dynamic failure of {', '.join(unresolved)} has no confirmed "
                "cause; evidence preserved, stopping for diagnosis"
            )

    # -- selection, merge, and issue completion ----------------------------

    def _select(self, round_doc: dict, records: dict) -> None:
        issue_id, round_number = round_doc["issue_id"], round_doc["round"]
        evaluations = [r["evaluation"] for r in records.values() if r.get("evaluation")]
        winner = focus_score.select_winner(evaluations)
        ranking = sorted(
            (e for e in evaluations if e.get("eligible")),
            key=lambda e: (e["total_after"], e["candidate_id"]),
        )
        selection = {
            "issue_id": issue_id,
            "round": round_number,
            "total_before": round_doc["total_before"],
            "winner": winner["candidate_id"] if winner else None,
            "ranking": [
                {"candidate_id": e["candidate_id"], "total_after": e["total_after"]}
                for e in ranking
            ],
            "candidates": {
                cid: {
                    "implementation_status": rec["implementation"]["status"],
                    "evaluation_status": (rec.get("evaluation") or {}).get("status"),
                }
                for cid, rec in records.items()
            },
            "created_at": time.time(),
        }
        write_json_atomic(self._round_dir(issue_id, round_number) / "selection.json", selection)
        if winner is not None:
            self.focus["pending_merge"] = {
                "issue_id": issue_id,
                "round": round_number,
                "candidate_id": winner["candidate_id"],
                "baseline_commit": winner["baseline_commit"],
                "candidate_commit": winner["candidate_commit"],
            }
            self._save_focus()
            self._complete_pending_merge()
            return
        if round_number < FOCUS_ROUNDS_PER_ISSUE:
            self.focus["active"] = {"issue_id": issue_id, "round": round_number + 1}
            self._save_focus()
            print(f"[focus] {issue_id} round {round_number}: no eligible candidate")
            return
        self._finish_issue_skipped(issue_id)

    def _complete_pending_merge(self) -> None:
        from dynamic_metrics.runner import DynamicEvaluation

        pending = self.focus["pending_merge"]
        issue_id, cid = pending["issue_id"], pending["candidate_id"]
        record = self._load_candidate(issue_id, pending["round"], cid)
        if record is None or not record.get("evaluation"):
            raise FocusStateError("pending merge has no candidate evaluation record")
        ev = record["evaluation"]
        if (ev.get("status") != "eligible"
                or ev.get("candidate_commit") != pending["candidate_commit"]
                or ev.get("baseline_commit") != pending["baseline_commit"]
                or (record.get("implementation") or {}).get("commit") != pending["candidate_commit"]):
            raise FocusIntegrityError("pending merge does not match the selected candidate record")
        evaluation = DynamicEvaluation(**ev["dynamic_evaluation"])
        state = self._make_gate(self._slot(cid), issue_id).merge_selected(
            baseline_commit=pending["baseline_commit"],
            candidate_commit=pending["candidate_commit"],
            evaluation=evaluation,
        )
        commit = pending["candidate_commit"]
        key = f"focus:{commit}"
        if not any(e.get("event") == ph.MERGE and e.get("gate_key") == key for e in self.history.events):
            self.history.record(
                ph.MERGE,
                penalty=ev["static_after"],
                issue_id=issue_id,
                agent=self._slot(cid),
                gate_key=key,
                commit_hash=commit,
                candidate_id=cid,
                round=pending["round"],
                total_before=ev["total_before"],
                total_after=ev["total_after"],
                dynamic_score=ev["dynamic_score"],
                stagnation_counter=0,
            )
        if self.focus["references"][-1]["commit"] != commit:
            self.focus["references"].append({
                "commit": commit,
                "measurement_dir": evaluation.candidate_artifact_dir,
                "static_penalty": ev["static_after"],
                "case_means": ev.get("case_means", {}),
                "source": f"{issue_id}/R{pending['round']}/{cid}",
            })
        if not any(f["issue_id"] == issue_id for f in self.focus["finished"]):
            self.focus["finished"].append({
                "issue_id": issue_id, "outcome": "accepted", "round": pending["round"],
                "candidate_id": cid, "commit": commit,
            })
        self.backlog.mark_done(issue_id)
        self.backlog.persist()
        self.current_penalty = ev["static_after"]
        self._refresh_static_metrics(ev["static_after"])
        self.state.merges = self.history.merge_count()
        self.stagnation.counter = 0
        self.focus["active"] = None
        self.focus["pending_merge"] = None
        self._save_focus()
        self._save_state()
        print(f"[focus] merged {issue_id} {cid} ({state}): T {ev['total_before']} -> {ev['total_after']}")

    def _refresh_static_metrics(self, scored: float) -> None:
        """Re-measure the accepted integration commit so the breakdown and
        distributions (summary, next-round context) describe accepted code.
        The scored penalty stays the one used for selection."""
        measured, breakdown, stats = self._measure()
        self.metric_breakdown = format_breakdown(breakdown)
        self.metric_stats = stats
        if abs(float(measured) - float(scored)) > 1e-9:
            print(f"[focus] warning: re-measured static penalty {measured} differs "
                  f"from the scored candidate penalty {scored}")

    def _finish_issue_skipped(self, issue_id: str) -> None:
        self.focus["finished"].append({
            "issue_id": issue_id, "outcome": "skipped", "rounds": FOCUS_ROUNDS_PER_ISSUE,
        })
        self.focus["active"] = None
        self._save_focus()
        self.backlog.mark_skipped(issue_id, SKIP_REASON)
        self.backlog.persist()
        self.stagnation.counter = self._trailing_skips()
        self.history.record(
            FOCUS_ISSUE_SKIPPED, penalty=self.current_penalty,
            issue_id=issue_id, stagnation_counter=self.stagnation.counter,
        )
        self._save_state()
        print(f"[focus] {issue_id} skipped after three rounds; stagnation={self.stagnation.counter}")
        if self.stagnation.counter >= FOCUS_STAGNATION_LIMIT:
            self.stop_reason = "stagnation"

    def _trailing_skips(self) -> int:
        count = 0
        for item in reversed((self.focus or {}).get("finished", [])):
            if item["outcome"] != "skipped":
                break
            count += 1
        return count
