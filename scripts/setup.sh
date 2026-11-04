#!/usr/bin/env bash
# Install into this package only. No model calls or database services are started.
set -Eeuo pipefail
package_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$package_dir"
python_bin="${PYTHON_BIN:-python3.13}"
command -v "$python_bin" >/dev/null || { echo "Install Python 3.13, or set PYTHON_BIN." >&2; exit 1; }
"$python_bin" -c 'import sys; assert sys.version_info[:2] == (3, 13), "Python 3.13 is required"'
if [[ ! -x .venv/bin/python ]]; then
    "$python_bin" -m venv .venv
fi
source ./activate_project.sh
python -m pip install -r requirements.txt
python scripts/install_duplo.py
if [[ "${SKIP_GO_TOOLS:-0}" != 1 ]]; then
    command -v go >/dev/null || { echo "Install Go, then rerun setup (or SKIP_GO_TOOLS=1 for C++ only)." >&2; exit 1; }
    GOBIN="$package_dir/.venv/bin" go install github.com/uudashr/gocognit/cmd/gocognit@v1.2.1
    GOBIN="$package_dir/.venv/bin" go install github.com/mibk/dupl@v1.1.0
fi
echo "Setup complete. Next: source ./activate_project.sh && python tests/run_all.py"
