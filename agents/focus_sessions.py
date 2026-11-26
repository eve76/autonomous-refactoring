"""Dynamic-focus role sessions and orchestrator decision point.

These subclasses keep the legacy sessions and prompts unchanged.  Focus
Programmers implement one assigned direction and commit; they never run
build, test, benchmark, or merge commands (evaluation owns those).
"""

from __future__ import annotations

import json
import re
import time
from collections.abc import Mapping
from typing import Any

from agents import PROMPT_DIR
from agents.agent_runner import spawn_claude_agent
from agents.analyst import AnalystSession
from agents.log_parser import extract_assistant_text, has_subscription_quota_error
from agents.orchestrator import Orchestrator
from agents.programmer import ProgrammerSession
from agents.provider import agent_subprocess_environment
from config import FOCUS_CANDIDATES_PER_ROUND


CANDIDATE_IDS = tuple(f"C{k}" for k in range(1, FOCUS_CANDIDATES_PER_ROUND + 1))

_CANDIDATE_RE = re.compile(
    r"^\s*(?:[-*]\s+)?(?:\*\*)?CANDIDATE:\s*(?P<id>C\d+)\s*-\s*"
    r"(?P<status>committed|abandoned)\s*-\s*(?P<mechanism>.*?)"
    r"(?:\s+-\s+(?P<summary>.*?))?(?:\*\*)?\s*$",
    re.MULTILINE | re.IGNORECASE,
)

_FOCUS_ASSIGNMENT_TOOL = {
    "name": "submit_focus_assignment",
    "description": (
        "Choose one performance issue and exactly three candidate directions "
        "with distinct optimization mechanisms."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "issue_id": {"type": "string"},
            "directions": {
                "type": "array",
                "minItems": 3,
                "maxItems": 3,
                "items": {
                    "type": "object",
                    "properties": {
                        "candidate_id": {"type": "string", "enum": list(CANDIDATE_IDS)},
                        "mechanism": {"type": "string"},
                        "description": {"type": "string"},
                    },
                    "required": ["candidate_id", "mechanism", "description"],
                    "additionalProperties": False,
                },
            },
            "reasoning": {"type": "string"},
        },
        "required": ["issue_id", "directions", "reasoning"],
        "additionalProperties": False,
    },
}


def _normalize(text: str) -> str:
    return " ".join(re.sub(r"[^a-z0-9]+", " ", str(text).lower()).split())


def validate_focus_assignment(
    payload: Any, allowed_issue_ids: set[str], fixed_issue_id: str = "",
) -> tuple[dict | None, str]:
    """Return ``(assignment, "")`` or ``(None, reason)``."""
    if isinstance(payload, str):
        try:
            payload = json.loads(payload)
        except json.JSONDecodeError:
            return None, "assignment is not structured JSON"
    if not isinstance(payload, Mapping):
        return None, "assignment is not an object"
    issue_id = str(payload.get("issue_id", "")).strip()
    if fixed_issue_id and issue_id != fixed_issue_id:
        return None, f"assignment must keep issue {fixed_issue_id}"
    if issue_id not in allowed_issue_ids:
        return None, f"issue {issue_id!r} is not assignable"
    directions = payload.get("directions")
    if not isinstance(directions, list) or len(directions) != len(CANDIDATE_IDS):
        return None, "assignment must contain exactly three directions"
    by_id: dict[str, dict] = {}
    for item in directions:
        if not isinstance(item, Mapping):
            return None, "direction is not an object"
        cid = str(item.get("candidate_id", "")).strip().upper()
        mechanism = str(item.get("mechanism", "")).strip()
        description = str(item.get("description", "")).strip()
        if cid not in CANDIDATE_IDS or cid in by_id:
            return None, "directions must use C1, C2 and C3 exactly once"
        if not mechanism or not description:
            return None, f"{cid} lacks a mechanism or description"
        by_id[cid] = {"candidate_id": cid, "mechanism": mechanism, "description": description}
    for field in ("mechanism", "description"):
        values = [_normalize(by_id[c][field]) for c in CANDIDATE_IDS]
        if len(set(values)) != len(values):
            return None, f"directions must have distinct {field}s"
    return {
        "issue_id": issue_id,
        "directions": [by_id[c] for c in CANDIDATE_IDS],
        "reasoning": str(payload.get("reasoning", "")),
    }, ""


class FocusOrchestrator(Orchestrator):
    def _tool_for_call(self, call_type: str) -> dict | None:
        if call_type == "focus_assignment":
            return _FOCUS_ASSIGNMENT_TOOL
        return super()._tool_for_call(call_type)

    def assign_focus(self, *, issues: list[dict], round_number: int,
                     fixed_issue_id: str, context: str, feedback: list[dict]) -> Any:
        template = (PROMPT_DIR / "orchestrator_focus_assignment.txt").read_text()
        user_msg = template.format(
            round_number=round_number,
            fixed_issue=fixed_issue_id or "(choose one issue below)",
            issues_json=json.dumps(issues, indent=1, sort_keys=True),
            context=context or "(none)",
            feedback_json=json.dumps(feedback, indent=1, sort_keys=True) if feedback else "(none: first round)",
        )
        return self._call(user_msg, "focus_assignment")


class FocusAnalystSession(AnalystSession):
    """Performance discovery; ``focus_metrics`` carries priority scenarios."""

    def _start(self) -> None:
        system_prompt = (PROMPT_DIR / "analyst_focus.txt").read_text()
        task_prompt = self._build_task_prompt(self.focus_metrics, self.candidate_leads)
        self.log_path = self._next_log_path()
        target = (
            self.worktree / self.cfg.target_subdir
            if self.cfg.target_subdir not in (".", "") else self.worktree
        )
        self.process = spawn_claude_agent(
            agent_id=self.analyst_id,
            cli_path=self.cfg.claude_cli,
            cwd=target,
            system_prompt=system_prompt,
            task_prompt=task_prompt,
            log_path=self.log_path,
            model=self.cfg.agent_model,
            extra_args=self.cfg.agent_cli_extra_args,
            env=agent_subprocess_environment(self.cfg),
        )
        self.started_at = time.time()
        if self.aborted:
            self.process.kill()

    def _build_task_prompt(self, focus_metrics, candidate_leads=None) -> str:
        target = (
            self.worktree / self.cfg.target_subdir
            if self.cfg.target_subdir not in (".", "") else self.worktree
        )
        priorities = "\n".join(f"  - {name}" for name in focus_metrics) or "  (all scenarios)"
        return (
            f"Investigate the source tree under {target} for runtime "
            "performance issues that affect the benchmark scenarios.\n\n"
            "PRIORITY SCENARIOS FOR THIS ANALYST (investigation priorities, "
            "not restrictions; shared code may be inspected freely):\n"
            f"{priorities}\n\n"
            f"BENCHMARK AND STATIC CONTEXT\n{self.metric_breakdown or '(none)'}\n\n"
            "Emit one ISSUE line per confirmed performance issue in the format "
            "of your system prompt, or exactly NO_ISSUES. Then stop."
        )


class FocusProgrammerSession(ProgrammerSession):
    """Implements one candidate direction from the round baseline."""

    def prepare_dispatch(self) -> None:
        """Called by the coordinator before the job is submitted, so neither
        the previous dispatch's clock nor its process can affect this one."""
        self.aborted = False
        self.process = None
        self.started_at = None
        self.timeout_started_at = None
        self.validation_at_timeout_start = 0.0

    def run_candidate(self, spec: dict) -> dict:
        # ``aborted`` is reset in prepare_dispatch, not here, so a kill that
        # arrives before the process starts is not lost.
        if self.aborted:
            return {"aborted": True, "returncode": None, "log_path": ""}
        self.issue_specs = [spec]
        self.assigned_issues = [spec["issue"]["id"]]
        self._start()
        if self.process is None:
            return {"status": "crashed", "returncode": None, "log_path": ""}
        if self.aborted:  # killed while the process was being spawned
            self.process.kill()
        returncode = self.process.process.wait()
        self.process.stdout_reader.join(timeout=5)
        outcome = {"returncode": returncode, "log_path": str(self.log_path or "")}
        if self.aborted:
            return {**outcome, "aborted": True}
        if (
            self.cfg.api_provider == "subscription"
            and self.log_path
            and has_subscription_quota_error(self.log_path)
        ):
            return {**outcome, "subscription_quota_exhausted": True}
        text = extract_assistant_text(self.log_path) if self.log_path else ""
        protocol = None
        for match in _CANDIDATE_RE.finditer(text):
            if match.group("id").upper() == spec["candidate_id"]:
                protocol = {
                    "reported_status": match.group("status").lower(),
                    "implemented_mechanism": match.group("mechanism").strip(),
                    "summary": (match.group("summary") or "").strip(),
                }
        outcome["protocol"] = protocol
        return outcome

    def _start(self) -> None:
        system_prompt = (PROMPT_DIR / "programmer_focus.txt").read_text()
        task_prompt = self._build_task_prompt(self.issue_specs)
        self.log_path = self._next_log_path()
        self.process = spawn_claude_agent(
            agent_id=self.programmer_id,
            cli_path=self.cfg.claude_cli,
            cwd=self.worktree,
            system_prompt=system_prompt,
            task_prompt=task_prompt,
            log_path=self.log_path,
            model=self.cfg.agent_model,
            extra_args=self.cfg.agent_cli_extra_args,
            env=agent_subprocess_environment(self.cfg),
        )
        self.started_at = time.time()
        self.timeout_started_at = self.started_at
        self.validation_at_timeout_start = 0.0

    def _build_task_prompt(self, issue_specs: list[dict]) -> str:
        spec = issue_specs[0]
        issue = spec["issue"]
        own = spec["direction"]
        others = [d for d in spec["all_directions"] if d["candidate_id"] != own["candidate_id"]]
        lines = [
            f"ISSUE {issue['id']}: {issue.get('file_path', '')}:{issue.get('line', '')}"
            f" - {issue.get('message', '')}",
            f"ROUND {spec['round']} of 3. YOUR CANDIDATE: {own['candidate_id']}.",
            f"BASELINE COMMIT: {spec['baseline_commit']} (your worktree is reset to it).",
            "",
            f"YOUR DIRECTION - mechanism: {own['mechanism']}",
            f"  {own['description']}",
            "",
            "OTHER CANDIDATES IN THIS ROUND (stay distinct from these):",
        ]
        lines += [f"  {d['candidate_id']}: {d['mechanism']} - {d['description']}" for d in others]
        lines += ["", "BENCHMARK CONTEXT", spec.get("context") or "  (none)", ""]
        if spec.get("feedback"):
            lines += [
                "PREVIOUS ROUND RESULTS FOR THIS ISSUE (do not repeat a failed design):",
                json.dumps(spec["feedback"], indent=1, sort_keys=True),
                "",
            ]
        lines += [
            "Implement your direction, then commit it to your current branch.",
            "Do not run build, test, benchmark, or merge commands.",
            "Finish with exactly one line:",
            f"  CANDIDATE: {own['candidate_id']} - committed - <mechanism actually implemented> - <one-line summary>",
            "or, if you cannot produce a useful change:",
            f"  CANDIDATE: {own['candidate_id']} - abandoned - <mechanism> - <reason>",
        ]
        return "\n".join(lines)
