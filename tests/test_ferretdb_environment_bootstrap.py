"""The FerretDB service setup runs only before a fresh dynamic experiment."""

import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from main import prepare_ferretdb_test_environment  # noqa: E402


def config(*, profile="ferretdb", mode="enforce", resume=False):
    validated = []
    return SimpleNamespace(
        production_profile=profile,
        dynamic_mode=mode,
        resume=resume,
        repo_root=Path("/tmp/ferretdb-bootstrap-test"),
        validate_for_run=lambda: validated.append(True),
    ), validated


def main():
    for profile, mode, resume in (
        ("ferretdb", "off", False),
        ("ferretdb", "enforce", True),
        ("mongodb-query", "enforce", False),
    ):
        cfg, validated = config(profile=profile, mode=mode, resume=resume)
        with patch("main.subprocess.run") as run:
            prepare_ferretdb_test_environment(cfg)
        assert not validated and not run.called

    cfg, validated = config()
    with patch("main.subprocess.run", return_value=subprocess.CompletedProcess([], 0)) as run:
        prepare_ferretdb_test_environment(cfg)
    assert validated == [True]
    args, kwargs = run.call_args
    assert args[0][0] == "bash"
    assert Path(args[0][1]) == ROOT / "scripts" / "build-test-env.sh"
    assert kwargs["cwd"] == cfg.repo_root

    cfg, _ = config()
    with patch("main.subprocess.run", return_value=subprocess.CompletedProcess([], 17)):
        try:
            prepare_ferretdb_test_environment(cfg)
        except SystemExit as exc:
            assert "exit code 17" in str(exc)
        else:
            raise AssertionError("failed Docker setup must stop the experiment")

    print("FerretDB environment bootstrap checks passed")


if __name__ == "__main__":
    main()
