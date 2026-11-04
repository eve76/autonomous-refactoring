#!/usr/bin/env bash
# Source this script from any working directory after running scripts/setup.sh.
_refactoring_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
if [[ ! -x "${_refactoring_dir}/.venv/bin/python" ]]; then
    echo "Missing environment. Run: bash ${_refactoring_dir}/scripts/setup.sh" >&2
    unset _refactoring_dir
    return 1 2>/dev/null || exit 1
fi
source "${_refactoring_dir}/.venv/bin/activate"
export EXPERIMENT_PYTHON="${_refactoring_dir}/.venv/bin/python"
export PATH="${_refactoring_dir}/bin:${PATH}"
export BAZELISK_HOME="${BAZELISK_HOME:-${_refactoring_dir}/.cache/bazelisk}"
export EXPERIMENT_MONGODB_BAZEL_DISK_CACHE="${EXPERIMENT_MONGODB_BAZEL_DISK_CACHE:-${_refactoring_dir}/.cache/bazel-disk}"
export MPLCONFIGDIR="${MPLCONFIGDIR:-${_refactoring_dir}/.cache/matplotlib}"
export GOCACHE="${GOCACHE:-${_refactoring_dir}/.cache/go-build}"
export GOMODCACHE="${GOMODCACHE:-${_refactoring_dir}/.cache/go-mod}"
export PIP_CACHE_DIR="${PIP_CACHE_DIR:-${_refactoring_dir}/.cache/pip}"
mkdir -p "$BAZELISK_HOME" "$EXPERIMENT_MONGODB_BAZEL_DISK_CACHE" \
    "$MPLCONFIGDIR" "$GOCACHE" "$GOMODCACHE" "$PIP_CACHE_DIR"
unset _refactoring_dir
