"""Offline reconstruction checks for the MongoDB subscription supervisor."""

import json
import shlex
import subprocess
import tempfile
from pathlib import Path


EXP = Path(__file__).resolve().parent.parent
SCRIPT = EXP / "scripts" / "run_mongodb_subscription_loop.sh"
FAILURES: list[str] = []


def check(label: str, condition: bool, detail: str = "") -> None:
    print(f"  {'PASS' if condition else 'FAIL'}  {label}" + (f" [{detail}]" if detail else ""))
    if not condition:
        FAILURES.append(label)


source = SCRIPT.read_text(encoding="utf-8")
resume_helpers = source[
    source.index("require_matching_override() {"):source.index("report() {")
]
command_helpers = source[
    source.index("build_command() {"):source.index("run_experiment() {")
]

with tempfile.TemporaryDirectory() as td:
    summary = Path(td) / "run_summary.json"
    summary.write_text(json.dumps({"config": {
        "api_provider": "subscription",
        "dynamic_mode": "observe",
        "num_analysts": 3,
        "num_programmers": 3,
        "dynamic_repetitions": 9,
        "dynamic_max_cv": 0.2,
        "dynamic_tolerance": 0.03,
        "dynamic_weights": {"mongodb_real_time": 1.0},
        "orchestrator_model": "claude-opus-5",
        "agent_model": "claude-sonnet-4-5",
    }}), encoding="utf-8")
    setup = f'''set -Eeuo pipefail
die() {{ printf 'ERROR: %s\\n' "$*" >&2; exit 1; }}
SUMMARY_FILE={shlex.quote(str(summary))}
run_id=fixture
dynamic_mode=""
dynamic_repetitions=""
dynamic_max_cv=""
dynamic_tolerance=""
dynamic_weights=""
dynamic_mode_supplied=0
dynamic_repetitions_supplied=0
dynamic_max_cv_supplied=0
dynamic_tolerance_supplied=0
dynamic_weights_supplied=0
orchestrator_model=""
agent_model=""
'''
    command = setup + resume_helpers + command_helpers + '''
load_resume_settings
select_resume_models openrouter
build_command openrouter resume
printf '%s\\n' "${RUN_COMMAND[@]}"
'''
    expected = [
        "python", "main.py", "--profile", "mongodb-query", "--provider", "openrouter",
        "--run-id", "fixture", "--dynamic-mode", "observe", "--resume", "--analysts", "3", "--programmers", "3",
        "--dynamic-repetitions", "9", "--dynamic-max-cv", "0.2",
        "--dynamic-tolerance", "0.03", "--dynamic-weights", '{"mongodb_real_time":1.0}',
        "--orchestrator-model", "anthropic/claude-opus-5",
        "--agent-model", "anthropic/claude-sonnet-4-5",
    ]
    payload = json.loads(summary.read_text(encoding="utf-8"))
    for mode, repetitions, tolerance in (("observe", 9, 0.03), ("enforce", 7, 0.05), ("dynamic-focus", 7, 0)):
        payload["config"].update(dynamic_mode=mode, dynamic_repetitions=repetitions,
                                 dynamic_tolerance=tolerance)
        summary.write_text(json.dumps(payload), encoding="utf-8")
        for flag, value in (("--dynamic-mode", mode), ("--dynamic-repetitions", str(repetitions)),
                            ("--dynamic-tolerance", str(tolerance))):
            expected[expected.index(flag) + 1] = value
        completed = subprocess.run(["bash", "-c", command], text=True, capture_output=True)
        check(f"resume reconstructs {mode} policy and OpenRouter model slugs",
              completed.returncode == 0 and completed.stdout.splitlines() == expected,
              completed.stderr.strip())

    mismatch = setup.replace('dynamic_mode=""', 'dynamic_mode="off"').replace(
        "dynamic_mode_supplied=0", "dynamic_mode_supplied=1"
    ) + resume_helpers + "\nload_resume_settings\n"
    rejected = subprocess.run(["bash", "-c", mismatch], text=True, capture_output=True)
    check("resume rejects a conflicting explicit dynamic override",
          rejected.returncode != 0 and "differs from the persisted run policy" in rejected.stderr)

    missing_setup = setup.replace(
        shlex.quote(str(summary)), shlex.quote(str(Path(td) / "missing-summary.json"))
    )
    missing = subprocess.run(
        ["bash", "-c", missing_setup + resume_helpers + "\nload_resume_settings\n"],
        text=True, capture_output=True,
    )
    check("resume fails closed when its summary is missing",
          missing.returncode != 0 and "resume summary is missing" in missing.stderr)

    malformed_summary = Path(td) / "malformed-summary.json"
    malformed_summary.write_text("not JSON", encoding="utf-8")
    malformed_setup = setup.replace(
        shlex.quote(str(summary)), shlex.quote(str(malformed_summary))
    )
    malformed = subprocess.run(
        ["bash", "-c", malformed_setup + resume_helpers + "\nload_resume_settings\n"],
        text=True, capture_output=True,
    )
    check("resume fails closed when its summary is malformed",
          malformed.returncode != 0 and "lacks a safe subscription configuration" in malformed.stderr)

    invalid_model_summary = Path(td) / "invalid-model-summary.json"
    invalid_payload = json.loads(summary.read_text(encoding="utf-8"))
    invalid_payload["config"]["agent_model"] = "anthropic/claude-opus-5"
    invalid_model_summary.write_text(json.dumps(invalid_payload), encoding="utf-8")
    invalid_setup = setup.replace(
        shlex.quote(str(summary)), shlex.quote(str(invalid_model_summary))
    )
    invalid_model = subprocess.run(
        ["bash", "-c", invalid_setup + resume_helpers + "\nload_resume_settings\nselect_resume_models openrouter\n"],
        text=True, capture_output=True,
    )
    check("resume rejects a persisted model without a safe OpenRouter equivalent",
          invalid_model.returncode != 0 and "cannot construct an OpenRouter equivalent" in invalid_model.stderr)

print("\n" + "=" * 62)
print(f"FAILURES ({len(FAILURES)}): " + "; ".join(FAILURES) if FAILURES else "ALL CHECKS PASSED")
raise SystemExit(1 if FAILURES else 0)
