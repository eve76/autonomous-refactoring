#!/usr/bin/env python3
"""Check local prerequisites without running agents, builds, tests or services."""
import argparse
import importlib
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from production_profiles import get_production_profile  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--profile", choices=("ferretdb", "mongodb-query"))
    parser.add_argument("--repo", type=Path)
    parser.add_argument("--baseline-ref", default="")
    parser.add_argument("--dynamic", action="store_true")
    args = parser.parse_args()
    failures = []

    def check(label, passed):
        print(f"{'PASS' if passed else 'FAIL'} {label}")
        if not passed:
            failures.append(label)

    check("Python 3.13", sys.version_info[:2] == (3, 13))
    for module in ("anthropic", "lizard", "matplotlib", "modified_cognitive_complexity"):
        try:
            importlib.import_module(module)
        except ImportError:
            check(f"import {module}", False)
        else:
            check(f"import {module}", True)
    for command in ("git", "jq", "lizard", "claude"):
        check(f"executable {command}", bool(shutil.which(command)))
    if args.profile:
        profile = get_production_profile(args.profile)
        repo = (args.repo or profile.repo_root).expanduser().resolve()
        tools = ("go", "gocognit", "dupl") if args.profile == "ferretdb" else ("bazel",)
        for command in tools:
            check(f"executable {command}", bool(shutil.which(command)))
        if args.profile == "mongodb-query":
            try:
                result = subprocess.run([profile.duplo_binary, "-h"], capture_output=True)
                check("installed Duplo runs on this host", b"Duplo" in result.stdout + result.stderr)
            except OSError:
                check("installed Duplo runs on this host", False)
        if args.dynamic and args.profile == "ferretdb":
            for command in ("docker", "task"):
                check(f"executable {command}", bool(shutil.which(command)))
            from main import load_project_dotenv
            from dynamic_metrics.ferretdb import FerretDBBenchmarkConfig, ferretdb_benchmark_availability
            load_project_dotenv()
            availability = ferretdb_benchmark_availability(FerretDBBenchmarkConfig(enabled=True))
            check("FerretDB benchmark URL configured (value hidden)", availability.available)
        if repo.is_dir() and shutil.which("git"):
            baseline = args.baseline_ref or profile.baseline_ref
            result = subprocess.run(["git", "-C", str(repo), "cat-file", "-e", f"{baseline}^{{commit}}"], capture_output=True)
            check("target repository contains requested baseline", result.returncode == 0)
            check("target analysis directory exists", (repo / profile.target_subdir).is_dir())
        else:
            check("target repository exists", False)
    elif args.repo or args.baseline_ref or args.dynamic:
        parser.error("--repo, --baseline-ref and --dynamic require --profile")
    print("Authentication, model access and native builds are checked when a real run starts.")
    return int(bool(failures))


if __name__ == "__main__":
    raise SystemExit(main())
