#!/usr/bin/env bash
# Supervise a MongoDB Query run across a Claude subscription quota pause.
# The Python coordinator remains the source of truth for resume safety.
set -Eeuo pipefail

readonly SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
readonly EXPERIMENT_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"
readonly RUN_ROOT="${EXPERIMENT_DIR}/production_runs/mongodb-query"
readonly RESULTS_ROOT="${RUN_ROOT}/results"
readonly WORKTREES_ROOT="${RUN_ROOT}/worktrees"
readonly REPO_ROOT="${MONGODB_REPO:-${EXPERIMENT_DIR}/repos/mongo}"
readonly BASELINE_COMMIT="fbb28cf8c44023d334a646fe496fb95d355dc6f0"
readonly MONITOR_INTERVAL_SEC="${MONITOR_INTERVAL_SEC:-120}"
readonly QUOTA_WAIT_SEC="${QUOTA_WAIT_SEC:-18300}"
readonly MIN_AVAILABLE_MEM_KB="${MIN_AVAILABLE_MEM_KB:-8388608}"
readonly MIN_FREE_DISK_KB="${MIN_FREE_DISK_KB:-104857600}"
readonly RESUME_PROVIDER="${RESUME_PROVIDER:-subscription}"

run_id=""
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
preflight_only=0
dry_run=0
resume_existing=0
resume_corrected_stagnation=0
resume_wall_timeout=0
resume_oom=0
child_pid=""

usage() {
    cat <<'EOF'
Usage: run_mongodb_subscription_loop.sh [options]

  --run-id ID                 Fresh run identifier
  --resume                    Resume a quota-paused run
  --resume-corrected-stagnation
                              Resume an audited stagnation correction at count 1
  --resume-wall-timeout         Resume a stopped run recorded as wall_timeout
  --resume-oom                  Resume a hard OOM kill with no recorded stop reason
  --dynamic-mode MODE         off, observe, enforce, or dynamic-focus (default: dynamic-focus)
  --dynamic-repetitions N     Override benchmark repetitions
  --dynamic-max-cv N          Override diagnostic coefficient-of-variation limit
  --dynamic-tolerance N       Override allowed dynamic regression tolerance
  --dynamic-weights JSON      Override dynamic metric weights as one JSON argument
  --preflight-only            Validate environment without starting a run
  --dry-run                   Print the exact fresh/resume command after preflight

Environment: MONGODB_REPO=/absolute/path/to/mongo,
RESUME_PROVIDER=subscription|openrouter, QUOTA_WAIT_SEC,
MONITOR_INTERVAL_SEC, MIN_AVAILABLE_MEM_KB, MIN_FREE_DISK_KB.
EOF
}
log() { printf '[%(%F %T %Z)T] %s\n' -1 "$*"; }
die() { log "ERROR: $*" >&2; exit 1; }

while (($#)); do
    case "$1" in
        --run-id) (($# >= 2)) || die "--run-id requires a value"; run_id="$2"; shift 2 ;;
        --resume) resume_existing=1; shift ;;
        --resume-corrected-stagnation) resume_existing=1; resume_corrected_stagnation=1; shift ;;
        --resume-wall-timeout) resume_existing=1; resume_wall_timeout=1; shift ;;
        --resume-oom) resume_existing=1; resume_oom=1; shift ;;
        --dynamic-mode) (($# >= 2)) || die "--dynamic-mode requires a value"; dynamic_mode="$2"; dynamic_mode_supplied=1; shift 2 ;;
        --dynamic-repetitions) (($# >= 2)) || die "--dynamic-repetitions requires a value"; dynamic_repetitions="$2"; dynamic_repetitions_supplied=1; shift 2 ;;
        --dynamic-max-cv) (($# >= 2)) || die "--dynamic-max-cv requires a value"; dynamic_max_cv="$2"; dynamic_max_cv_supplied=1; shift 2 ;;
        --dynamic-tolerance) (($# >= 2)) || die "--dynamic-tolerance requires a value"; dynamic_tolerance="$2"; dynamic_tolerance_supplied=1; shift 2 ;;
        --dynamic-weights) (($# >= 2)) || die "--dynamic-weights requires JSON"; dynamic_weights="$2"; dynamic_weights_supplied=1; shift 2 ;;
        --preflight-only) preflight_only=1; shift ;;
        --dry-run) dry_run=1; shift ;;
        -h|--help) usage; exit 0 ;;
        *) die "unknown argument: $1" ;;
    esac
done

[[ -z "$dynamic_mode" || "$dynamic_mode" =~ ^(off|observe|enforce|dynamic-focus)$ ]] || die "dynamic mode must be off, observe, enforce, or dynamic-focus"
for number in "$MONITOR_INTERVAL_SEC" "$QUOTA_WAIT_SEC" "$MIN_AVAILABLE_MEM_KB" "$MIN_FREE_DISK_KB"; do
    [[ "$number" =~ ^[1-9][0-9]*$ ]] || die "invalid positive integer setting: $number"
done
[[ "$RESUME_PROVIDER" =~ ^(subscription|openrouter)$ ]] || die "RESUME_PROVIDER must be subscription or openrouter"
(( ! resume_corrected_stagnation )) || [[ "$RESUME_PROVIDER" == subscription ]] || die "corrected stagnation resume requires subscription"
(( resume_corrected_stagnation + resume_wall_timeout + resume_oom <= 1 )) || die "choose one explicit resume reason"
[[ -z "$dynamic_repetitions" || "$dynamic_repetitions" =~ ^[1-9][0-9]*$ ]] || die "dynamic repetitions must be positive"
[[ -z "$dynamic_max_cv" || "$dynamic_max_cv" =~ ^[0-9]+([.][0-9]+)?$ ]] || die "dynamic max CV must be non-negative"
[[ -z "$dynamic_tolerance" || "$dynamic_tolerance" =~ ^[0-9]+([.][0-9]+)?$ ]] || die "dynamic tolerance must be non-negative"

if [[ -z "$run_id" ]]; then run_id="mongodb_query_${dynamic_mode:-dynamic-focus}_opus5_$(date +%Y%m%d_%H%M%S)_auto"; fi
[[ "$run_id" =~ ^[A-Za-z0-9][A-Za-z0-9._-]*$ ]] || die "unsafe run ID"
mkdir -p "$RUN_ROOT" "$RESULTS_ROOT" "$WORKTREES_ROOT"
exec 9>"${RUN_ROOT}/supervisor.lock"
flock -n 9 || die "another MongoDB supervisor holds the lock"

cd "$EXPERIMENT_DIR"
# Required activation keeps Python and project tools in the same environment.
source ./activate_project.sh
readonly RESULTS_DIR="${RESULTS_ROOT}/${run_id}"
readonly STATE_FILE="${RESULTS_DIR}/run_state.json"
readonly SUMMARY_FILE="${RESULTS_DIR}/run_summary.json"
readonly INTEGRATION_BRANCH="refactor/${run_id}"

require() { command -v "$1" >/dev/null 2>&1 || die "required command unavailable: $1"; }
check_python() {
    [[ -n "${EXPERIMENT_PYTHON:-}" ]] || die "activate_project.sh did not set EXPERIMENT_PYTHON"
    [[ "$(readlink -f "$(command -v python)")" == "$(readlink -f "$EXPERIMENT_PYTHON")" ]] || die "python is not the activated experiment interpreter"
    python -c 'from production_profiles import get_production_profile as p; assert p("mongodb-query").serialize_merge_gate'
}
check_subscription() {
    # Reuse the transport preflight that the coordinator calls. It invokes
    # Claude with the subscription child's sanitized environment, so inherited
    # API gateway keys and routing variables cannot affect this OAuth check.
    python -c 'from pathlib import Path; from config import Config; from agents.provider import validate_subscription_auth; validate_subscription_auth(Config(repo_root=Path("."), target_subdir=".", work_root=Path("."), api_provider="subscription"))' \
        >/dev/null 2>/dev/null \
        || die "Claude Code Claude.ai/OAuth subscription authentication is required"
}
check_openrouter() { [[ -n "${OPENROUTER_API_KEY:-}" ]] || die "OPENROUTER_API_KEY is required for OpenRouter resume"; }
check_resources() {
    local mem disk
    mem="$(awk '/^MemAvailable:/ {print $2}' /proc/meminfo)"
    disk="$(df -Pk "$RUN_ROOT" | awk 'NR == 2 {print $4}')"
    ((mem >= MIN_AVAILABLE_MEM_KB)) || die "available memory ${mem} KiB is below ${MIN_AVAILABLE_MEM_KB} KiB"
    ((disk >= MIN_FREE_DISK_KB)) || die "free disk ${disk} KiB is below ${MIN_FREE_DISK_KB} KiB"
}
check_repo() {
    git -C "$REPO_ROOT" diff --quiet -- && git -C "$REPO_ROOT" diff --cached --quiet -- || die "MongoDB checkout has tracked changes"
    local path
    while IFS= read -r path; do
        case "$path" in
            .venv|.venv/*|experiment_logs|experiment_logs/*|MODULE.bazel.lock|activate_mongo_env.sh) ;;
            *) die "MongoDB checkout has unsupported untracked path: $path" ;;
        esac
    done < <(git -C "$REPO_ROOT" ls-files --others --exclude-standard)
    git -C "$REPO_ROOT" cat-file -e "${BASELINE_COMMIT}^{commit}" || die "MongoDB baseline is unavailable"
}
check_fresh() {
    [[ ! -e "$RESULTS_DIR" && ! -e "${WORKTREES_ROOT}/${run_id}" ]] || die "fresh run path exists"
    ! git -C "$REPO_ROOT" show-ref --verify --quiet "refs/heads/${INTEGRATION_BRANCH}" || die "fresh integration branch exists"
    if [[ -d "${RUN_ROOT}/bazel_disk_cache" ]]; then
        [[ -z "$(find "${RUN_ROOT}/bazel_disk_cache" -mindepth 1 -print -quit)" ]] || die "MongoDB Bazel disk cache is not empty"
    fi
}
check_resume() {
    local provider="$1"
    [[ -s "$STATE_FILE" ]] || die "resume state is missing"
    if ((resume_corrected_stagnation)); then
        [[ -s "${RESULTS_DIR}/stagnation_resume_correction.json" ]] || die "audited stagnation correction is missing"
        jq -e --arg id "$run_id" '.run_id == $id and .stop_reason == "stagnation" and .stagnation_counter == 1 and (.optimization_fingerprint|type == "string" and length > 0) and (.optimization_core_fingerprint|type == "string" and length > 0)' "$STATE_FILE" >/dev/null || die "run state is not eligible for corrected stagnation resume"
    elif ((resume_wall_timeout)); then
        jq -e --arg id "$run_id" '.run_id == $id and .stop_reason == "wall_timeout" and (.optimization_fingerprint|type == "string" and length > 0) and (.optimization_core_fingerprint|type == "string" and length > 0)' "$STATE_FILE" >/dev/null || die "run state is not eligible for wall-timeout resume"
    elif ((resume_oom)); then
        jq -e --arg id "$run_id" '.run_id == $id and .stop_reason == "" and .baseline_build_status == "passed" and (.optimization_fingerprint|type == "string" and length > 0) and (.optimization_core_fingerprint|type == "string" and length > 0)' "$STATE_FILE" >/dev/null || die "run state is not eligible for hard-OOM resume"
    else
        jq -e --arg id "$run_id" '.run_id == $id and .stop_reason == "subscription_quota_exhausted" and (.optimization_fingerprint|type == "string" and length > 0) and (.optimization_core_fingerprint|type == "string" and length > 0)' "$STATE_FILE" >/dev/null || die "run state is not eligible for safe quota resume"
    fi
    git -C "$REPO_ROOT" show-ref --verify --quiet "refs/heads/${INTEGRATION_BRANCH}" || die "integration branch is missing"
    [[ ! -d "${WORKTREES_ROOT}/${run_id}" || -z "$(find "${WORKTREES_ROOT}/${run_id}" -mindepth 1 -print -quit)" ]] || die "run worktrees remain before resume"
    check_repo; check_resources
    [[ "$provider" == subscription ]] && check_subscription || check_openrouter
}
cleanup_resume_scratch() {
    local scratch="${RESULTS_DIR}/baseline-bazel-output"
    [[ -e "$scratch" || -L "$scratch" ]] || return 0
    [[ ! -L "$RESULTS_DIR" && ! -L "$scratch" && -d "$scratch" ]] \
        || die "unsafe baseline Bazel output-base path: $scratch"
    local canonical_results canonical_scratch
    canonical_results="$(realpath -e -- "$RESULTS_DIR")"
    canonical_scratch="$(realpath -e -- "$scratch")"
    [[ "$canonical_scratch" == "${canonical_results}/baseline-bazel-output" ]] \
        || die "baseline Bazel output base escapes the run results directory"
    jq -e '.baseline_build_status == "passed"' "$STATE_FILE" >/dev/null \
        || die "refusing to clean baseline output before a passed baseline build"
    log "removing read-only baseline Bazel scratch before resume: $scratch"
    chmod -R u+rwX -- "$scratch" || die "could not make baseline Bazel scratch writable"
    rm -rf -- "$scratch" || die "could not remove baseline Bazel scratch"
    [[ ! -e "$scratch" ]] || die "baseline Bazel scratch still exists after cleanup"
}
require_matching_override() {
    local supplied="$1" persisted="$2" label="$3"
    [[ "$supplied" == "$persisted" ]] || die "$label override differs from the persisted run policy"
}
require_matching_numeric_override() {
    local supplied="$1" persisted="$2" label="$3"
    jq -en --argjson supplied "$supplied" --argjson persisted "$persisted" '$supplied == $persisted' >/dev/null \
        || die "$label override differs from the persisted run policy"
}
openrouter_equivalent_model() {
    local subscription_model="$1"
    [[ "$subscription_model" =~ ^[A-Za-z0-9._-]+$ ]] \
        || die "cannot construct an OpenRouter equivalent for persisted model ${subscription_model@Q}"
    printf 'anthropic/%s' "$subscription_model"
}
load_resume_settings() {
    [[ -s "$SUMMARY_FILE" ]] || die "resume summary is missing: $SUMMARY_FILE"
    jq -e '.config | (.api_provider == "subscription") and ((.dynamic_mode == "off") or (.dynamic_mode == "observe") or (.dynamic_mode == "enforce") or (.dynamic_mode == "dynamic-focus")) and (.dynamic_repetitions | type == "number") and (.dynamic_max_cv | type == "number") and (.dynamic_tolerance | type == "number") and (.dynamic_weights | type == "object") and (.orchestrator_model | type == "string" and length > 0) and (.agent_model | type == "string" and length > 0)' "$SUMMARY_FILE" >/dev/null \
        || die "resume summary lacks a safe subscription configuration"
    local persisted_mode persisted_repetitions persisted_max_cv persisted_tolerance persisted_weights
    persisted_mode="$(jq -er '.config.dynamic_mode' "$SUMMARY_FILE")"
    persisted_repetitions="$(jq -er '.config.dynamic_repetitions' "$SUMMARY_FILE")"
    persisted_max_cv="$(jq -er '.config.dynamic_max_cv' "$SUMMARY_FILE")"
    persisted_tolerance="$(jq -er '.config.dynamic_tolerance' "$SUMMARY_FILE")"
    # jq prints 1.0 as 1, which changes the JSON number type and therefore
    # the strict resume fingerprint. Python preserves the persisted float.
    persisted_weights="$(python -c 'import json,sys; print(json.dumps(json.load(sys.stdin)["config"]["dynamic_weights"], separators=(",", ":")))' < "$SUMMARY_FILE")"
    ((dynamic_mode_supplied)) && require_matching_override "$dynamic_mode" "$persisted_mode" "dynamic mode"
    ((dynamic_repetitions_supplied)) && require_matching_numeric_override "$dynamic_repetitions" "$persisted_repetitions" "dynamic repetitions"
    ((dynamic_max_cv_supplied)) && require_matching_numeric_override "$dynamic_max_cv" "$persisted_max_cv" "dynamic max CV"
    ((dynamic_tolerance_supplied)) && require_matching_numeric_override "$dynamic_tolerance" "$persisted_tolerance" "dynamic tolerance"
    if ((dynamic_weights_supplied)); then
        jq -e --argjson supplied "$dynamic_weights" --argjson persisted "$persisted_weights" '$supplied == $persisted' >/dev/null \
            || die "dynamic weights override differs from the persisted run policy"
    fi
    dynamic_mode="$persisted_mode"
    dynamic_repetitions="$persisted_repetitions"
    dynamic_max_cv="$persisted_max_cv"
    dynamic_tolerance="$persisted_tolerance"
    dynamic_weights="$persisted_weights"
    orchestrator_model="$(jq -er '.config.orchestrator_model' "$SUMMARY_FILE")"
    agent_model="$(jq -er '.config.agent_model' "$SUMMARY_FILE")"
    num_analysts="$(jq -er '.config.num_analysts' "$SUMMARY_FILE")"
    num_programmers="$(jq -er '.config.num_programmers' "$SUMMARY_FILE")"
}
select_resume_models() {
    local provider="$1"
    if [[ "$provider" == openrouter ]]; then
        orchestrator_model="$(openrouter_equivalent_model "$orchestrator_model")"
        agent_model="$(openrouter_equivalent_model "$agent_model")"
    fi
}
report() {
    local phase="$1" state="not-yet-written"
    [[ -s "$STATE_FILE" ]] && state="$(jq -r '"merges=" + (.merges|tostring) + " stop=" + (.stop_reason // "")' "$STATE_FILE" 2>/dev/null || printf unreadable)"
    log "$phase pid=${child_pid:-none} ${state}"
}
terminate_child() { [[ -n "$child_pid" ]] && kill -TERM "$child_pid" 2>/dev/null || true; exit 143; }
trap terminate_child TERM INT HUP

build_command() {
    local provider="$1" mode="$2"
    RUN_COMMAND=(python main.py --profile mongodb-query --provider "$provider" --run-id "$run_id" --dynamic-mode "$dynamic_mode")
    if [[ "$mode" == resume ]]; then
        RUN_COMMAND+=(--resume --analysts "$num_analysts" --programmers "$num_programmers")
    fi
    [[ -n "$dynamic_repetitions" ]] && RUN_COMMAND+=(--dynamic-repetitions "$dynamic_repetitions")
    [[ -n "$dynamic_max_cv" ]] && RUN_COMMAND+=(--dynamic-max-cv "$dynamic_max_cv")
    [[ -n "$dynamic_tolerance" ]] && RUN_COMMAND+=(--dynamic-tolerance "$dynamic_tolerance")
    [[ -n "$dynamic_weights" ]] && RUN_COMMAND+=(--dynamic-weights "$dynamic_weights")
    [[ -n "$orchestrator_model" ]] && RUN_COMMAND+=(--orchestrator-model "$orchestrator_model")
    [[ -n "$agent_model" ]] && RUN_COMMAND+=(--agent-model "$agent_model")
    return 0
}
print_command() {
    local item
    printf 'command:'
    for item in "${RUN_COMMAND[@]}"; do printf ' %q' "$item"; done
    printf '\n'
}
run_experiment() {
    local provider="$1" mode="$2"
    build_command "$provider" "$mode"
    if [[ "$mode" == resume ]]; then
        cleanup_resume_scratch
    fi
    log "launching MongoDB Query provider=${provider} dynamic_mode=${dynamic_mode} mode=${mode}"
    "${RUN_COMMAND[@]}" & child_pid=$!
    while kill -0 "$child_pid" 2>/dev/null; do report monitor; sleep "$MONITOR_INTERVAL_SEC"; done
    local rc=0; wait "$child_pid" || rc=$?; child_pid=""; report "exited rc=${rc}"; return "$rc"
}

for command in python jq git claude flock awk df find realpath chmod rm; do require "$command"; done
check_python; check_repo
if ((resume_existing)); then
    load_resume_settings
    select_resume_models "$RESUME_PROVIDER"
    check_resume "$RESUME_PROVIDER"
else
    dynamic_mode="${dynamic_mode:-dynamic-focus}"
    check_subscription; check_resources; check_fresh
fi
current_provider=subscription; mode=fresh
if ((resume_existing)); then current_provider="$RESUME_PROVIDER"; mode=resume; fi
if ((preflight_only)); then log "preflight passed"; exit 0; fi
if ((dry_run)); then
    build_command "$current_provider" "$mode"
    print_command
    log "dry run passed; no experiment started"
    exit 0
fi
while true; do
    rc=0; run_experiment "$current_provider" "$mode" || rc=$?
    ((rc == 0)) || die "experiment process exited with code ${rc}; inspect its error before retrying"
    [[ -s "$STATE_FILE" ]] || die "experiment exited without run state"
    stop_reason="$(jq -r '.stop_reason // ""' "$STATE_FILE")"
    case "$stop_reason" in
        subscription_quota_exhausted)
            [[ "$current_provider" == subscription ]] || die "OpenRouter run reported a subscription quota pause"
            log "subscription quota pause; waiting ${QUOTA_WAIT_SEC}s"; sleep "$QUOTA_WAIT_SEC"
            current_provider="$RESUME_PROVIDER"
            load_resume_settings
            select_resume_models "$current_provider"
            resume_corrected_stagnation=0
            resume_wall_timeout=0
            resume_oom=0
            check_resume "$current_provider"; mode=resume ;;
        stagnation|penalty_zero|no_actionable_work|token_budget_*|cost_budget_*) log "completed: ${stop_reason}"; exit 0 ;;
        *) die "experiment stopped with ${stop_reason:-no terminal reason} (rc=${rc})" ;;
    esac
done
