"""Exercise the CLI, activation and native-command paths after relocating source."""
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def main():
    with tempfile.TemporaryDirectory(prefix="standalone relocation ") as temporary:
        relocated = Path(temporary) / "source with spaces"
        shutil.copytree(ROOT, relocated, ignore=shutil.ignore_patterns(
            ".venv", ".cache", "__pycache__", ".env", ".git", "production_runs", "repos", "duplo",
        ))
        env = {k: v for k, v in os.environ.items() if k not in {
            "BAZELISK_HOME", "EXPERIMENT_MONGODB_BAZEL_DISK_CACHE", "MPLCONFIGDIR",
            "GOCACHE", "GOMODCACHE", "PIP_CACHE_DIR", "PYTHONPATH",
        }}
        cli = subprocess.run([sys.executable, str(relocated / "main.py"), "--help"], cwd=temporary,
                             env=env, capture_output=True, text=True)
        assert cli.returncode == 0, cli.stderr
        assert "--profile" in cli.stdout and "--dynamic-mode" in cli.stdout
        code = "from production_profiles import get_production_profile as p; import json; print(json.dumps([str(p(n).repo_root) for n in ('ferretdb','mongodb-query')]))"
        profiles = subprocess.run([sys.executable, "-c", code], cwd=relocated, env=env,
                                  capture_output=True, text=True, check=True)
        assert json.loads(profiles.stdout) == [str(relocated / "repos/FerretDB"), str(relocated / "repos/mongo")]
        # Stub only activation's environment, so no old environment or target checkout is available.
        binaries = relocated / ".venv/bin"
        binaries.mkdir(parents=True)
        (binaries / "python").symlink_to(sys.executable)
        (binaries / "activate").write_text(":\n")
        script = 'source "$1/activate_project.sh"; python -c \'import os; print(os.environ["GOCACHE"]); print(os.environ["EXPERIMENT_MONGODB_BAZEL_DISK_CACHE"])\''
        activated = subprocess.run(["bash", "-e", "-c", script, "bash", str(relocated)], cwd=temporary,
                                   env=env, capture_output=True, text=True, check=True)
        assert activated.stdout.splitlines() == [str(relocated / ".cache/go-build"), str(relocated / ".cache/bazel-disk")]
        # Ask the real validation command builder for its defaults; it does not start Bazel.
        spec = importlib.util.spec_from_file_location("relocated_validation", relocated / "scripts/production_validation.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        old_cache = os.environ.pop("EXPERIMENT_MONGODB_BAZEL_DISK_CACHE", None)
        try:
            from unittest.mock import patch
            with patch.object(module.shutil, "which", return_value="/usr/bin/bazel"):
                command = module._command("mongodb-query", "test")
            assert f"--disk_cache={relocated / '.cache/bazel-disk'}" in command
            assert command[-1] == "//src/mongo/db/query/..."
        finally:
            if old_cache is not None:
                os.environ["EXPERIMENT_MONGODB_BAZEL_DISK_CACHE"] = old_cache
    print("Relocated standalone CLI, activation and scope checks passed")


if __name__ == "__main__":
    main()
