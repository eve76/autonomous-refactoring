# Using the refactoring system with a new Git repository

[中文版本](README_PORTING_ZH.md) · [Main README](README.md)

To reduce static-analysis penalties in a new repository, supply the repository settings on the command line. To have agents propose several candidates for a performance issue and select one using measured results, connect a benchmark for that repository. The `ferretdb` and `mongodb-query` profiles default to `dynamic-focus`. Custom repositories default to `off`.

## 1. Run static refactoring from the command line

This example targets the `internal/parser` package in a Go repository. Start in the root of this package. Replace both absolute paths and the package name, check that the target checkout is clean, and verify that the build and test commands work from its root. The example uses the default Anthropic provider and requires its credentials and the Claude CLI. Run `bash scripts/setup.sh` once to install the package-local environment and analysis tools. [Environment and provider setup](README.md)

```bash
source ./activate_project.sh

python main.py \
  --repo /absolute/path/to/my-project \
  --work-root /absolute/path/to/refactoring-runs/my-project \
  --subdir internal/parser \
  --full-worktree \
  --language go \
  --baseline-ref HEAD \
  --dynamic-mode off \
  --dupl-binary "$(command -v dupl)" \
  --build-cmd 'go build ./internal/parser/...' \
  --test-cmd 'go test ./internal/parser/...'
```

- Static-only (`off`) and combined (`enforce`) default to one analyst and one programmer. Set `--analysts` and `--programmers` to override either pool.
- Put `--work-root` outside the target checkout to hold worktrees and results. `--subdir` defines the edit and measurement scope. `--full-worktree` gives builds and tests access to the rest of the repository, including files such as the top-level `go.mod`.
- Build and test commands run from the worktree root. For a multi-step build, put the steps in a repository script and pass the script as the command. To reproduce a run, replace `HEAD` with a fixed commit SHA. [Command-line entry point](main.py)
- Go uses Lizard, `gocognit`, and `dupl`. For C/C++, pass the duplicate detector with `--duplo-binary`. A positive duplication weight requires the corresponding tool. Java and Python currently lack cognitive-complexity measurement, so record which metrics were measured when comparing languages. [Static analysis](analysis/tools.py) · [Configuration checks](config.py)

## 2. Add dynamic-focus support

Choose a native benchmark that represents the workload of interest. For a parser, this might be `ns/op` for a fixed input. Identify the case names, inputs, units, and direction of improvement before connecting the four components below. The existing coordinator handles candidate generation, compares eligible candidates, and merges the winner.

| Component | Changes for the new repository |
|---|---|
| Repository profile | Add the profile to `PROFILE_NAMES` and give it its own entry in `get_production_profile()`. Specify the baseline, target directory, language, build and test commands, tools, and timeouts. Add the name to `FOCUS_PROFILES` and update the validation message. The new profile will then select focus by default. [Production profiles](production_profiles.py) · [Mode configuration](config.py) |
| Benchmark measurement | Implement the native benchmark command and output parser. Connect them to initial baseline measurement and candidate evaluation. Save raw results and match cases by stable identifiers, workload, and units. The existing focus protocol uses one warm-up followed by seven measured repetitions. Mark missing output or a changed workload as unavailable or incomparable. [Benchmark runner](dynamic_metrics/runner.py) · [Comparison examples](dynamic_metrics/compare.py) |
| Metrics and scoring | Register metric names, default weights, and the weight keys accepted by the CLI. Connect per-case ratios to the shared measurement path and the focus score. For elapsed time, divide the candidate mean by the baseline mean. A ratio below 1 indicates improvement. For throughput, convert to time per unit of work to preserve this direction. [Configuration](config.py) · [CLI](main.py) · [Shared dynamic penalty](analysis/penalty.py) · [Focus scoring](analysis/focus_score.py) |
| Baseline recovery and protected files | Implement loading and self-comparison of saved measurements, case labels, absolute means, and aggregation descriptions. Extend the file protection rules to cover the repository's tests, benchmark harness, and input data so candidates are scored on the same task. [Focus coordinator](coordination/dynamic_focus.py) · [Candidate gate](merge_gate/focus.py) |

## 3. Verify the port

1. **Check the baseline.** Compare a saved measurement with itself. Every case should match, each ratio should equal 1, and the dynamic score should equal 0.
2. **Check direction and failure handling.** Test the parser and score with fixtures for a faster candidate, a slower one, and a missing case. Faster timings should give a negative dynamic score and slower timings a positive one. A candidate missing a required case should be ineligible for merge.
3. **Check the next round and resume.** Run a round in a temporary repository. Confirm that only a merged winner advances the rolling baseline and that the next round and `--resume` both load its commit and measurement directory. [Configuration tests](tests/test_dynamic_focus_config.py) · [Scoring tests](tests/test_dynamic_focus_scoring.py) · [Gate tests](tests/test_dynamic_focus_gate.py) · [Coordinator tests](tests/test_dynamic_focus_coordinator.py)

Once a profile named `my-project` is registered and verified, run `python main.py --profile my-project --run-id my-project-focus-01` from the activated environment to start its dynamic-focus experiment.
