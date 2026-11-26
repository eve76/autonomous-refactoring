# Continuous Autonomous Refactoring

A standalone distribution of the unified refactoring runner. It coordinates
Analyst, Orchestrator and Programmer agents, measures static quality, and
validates candidate changes through a deterministic merge gate. Optional
native benchmarks contribute a dynamic performance penalty.

This package contains the implementation, prompts, configuration, tool installers and
verification tests. Historical experiment evidence and paper analysis scripts
are distributed separately. Fresh LLM runs produce new trajectories; they do
not replay the original accepted changes.

Using another repository? [Porting guide](README_PORTING.md) · [中文接入指南](README_PORTING_ZH.md)

## Supported environment

The verified platform is **Linux x86-64**, with **CPython 3.13**. Installation
was checked with Python 3.13.14. Duplo is built locally to match the host runtime libraries; the installer
also adapts three diagnostic log expressions for GCC 11 compatibility
(see `THIRD_PARTY.md`). Other operating
systems and architectures have not been verified with this package.

Install these prerequisites before setup:

| Tool | Required for |
| --- | --- |
| Bash, Git, `jq`, a C++20 compiler toolchain | Scripts, verification, native builds |
| Python 3.13 with `venv` and pip | Runner and analysis dependencies |
| Go | Go analysis tools, Go end-to-end test, FerretDB builds |
| Claude Code CLI, available as `claude` | All live providers; API mode also runs Analyst/Programmer through this CLI |
| Bazelisk, available as `bazel` | MongoDB Query builds and benchmarks |
| Docker with Compose, and Go Task (`task`) | Fresh FerretDB dynamic runs |

Use the target checkout's toolchain declarations. The pinned FerretDB baseline
declares Go 1.25 and toolchain `go1.25.7`; the pinned MongoDB baseline declares
Bazel `7.5.0-mongo_9ea3a8ad9f` in `.bazelversion`. Go tools may request a newer
Go toolchain through Go's normal automatic toolchain selection. GitHub, Python
package downloads and Go module downloads must be reachable during setup.

The CLI must support the flags used by the runner, including stream JSON,
`--json-schema`, `--bare` for API sessions and `--safe-mode` for subscription
sessions. The inspected CLI is Claude Code 2.1.318, which exposes these flags.
Check `claude --help` and `claude --version` on the host. Real provider
authentication and model access are prerequisites for live runs; offline tests
use a fake CLI instead.

## Install

Run commands from the root of this package:

```bash
bash scripts/setup.sh
source ./activate_project.sh
python -m pip check
python tests/run_all.py
```

If your Python executable has another location:

```bash
PYTHON_BIN=/absolute/path/to/python3.13 bash scripts/setup.sh
```

Setup creates `.venv/` inside this package, installs the pinned Python
dependencies from `requirements.txt`, builds Duplo v2.3.10 from checksum-verified sources,
and installs `gocognit@v1.2.1` and
`dupl@v1.1.0` into `.venv/bin`. It starts no agents or database services.
For a C++-only installation, `SKIP_GO_TOOLS=1 bash scripts/setup.sh` skips
the Go tools; the Go end-to-end test then remains unavailable.

Always source `activate_project.sh` before running commands. It sets
`EXPERIMENT_PYTHON`, adds package-local tools to `PATH`, and selects package-local
caches. It does not depend on another experiment directory. Existing explicit
cache environment overrides are respected. Recreate the environment after
moving the package; Python virtual environments contain absolute paths.

## Verify without model calls

```bash
source ./activate_project.sh
python tests/run_all.py
python tests/test_fake_cli_e2e.py
python tests/test_fake_cli_e2e.py --provider deepseek
python scripts/check_environment.py
```

`run_all.py` runs 23 verification suites using temporary repositories, fixtures
and stubbed provider/benchmark calls. The fake-CLI end-to-end test creates a
temporary Go repository, dispatches three Analysts and three Programmers,
executes real static analysis and Go builds/tests, checks accepted commits and
generated results, and verifies restoration of the original working tree.
Neither command needs model credentials or the FerretDB/MongoDB repositories.

The environment checker reports executable/import availability without sending
model requests or starting builds, benchmarks or database services. It does
not establish provider authentication or successful native builds.

## Prepare a target repository

Targets are separate Git repositories. Profiles accept an explicit `--repo`
path, so their checkouts can be placed anywhere. The default locations are
`repos/FerretDB` and `repos/mongo`, both excluded from version control.

The original workspace records these source remotes and default baselines:

| Profile | Recorded source repository | Default baseline commit |
| --- | --- | --- |
| `ferretdb` | https://github.com/eve76/FerretDB-refactoring.git | `39afbdcafe3f00fc029e0e2b704640970bed8b4b` |
| `mongodb-query` | https://github.com/eve76/mongo-refactoring.git | `fbb28cf8c44023d334a646fe496fb95d355dc6f0` |

For example, when those repositories and commits are accessible to you:

```bash
mkdir -p repos
git clone https://github.com/eve76/FerretDB-refactoring.git repos/FerretDB
git -C repos/FerretDB fetch origin 39afbdcafe3f00fc029e0e2b704640970bed8b4b
git -C repos/FerretDB checkout -b reproduction-baseline 39afbdcafe3f00fc029e0e2b704640970bed8b4b

git clone https://github.com/eve76/mongo-refactoring.git repos/mongo
git -C repos/mongo fetch origin fbb28cf8c44023d334a646fe496fb95d355dc6f0
git -C repos/mongo checkout -b reproduction-baseline fbb28cf8c44023d334a646fe496fb95d355dc6f0
```

These baselines include project-specific changes; do not assume an upstream
release contains them. If a recorded commit is unavailable, obtain the matching
target checkout through the separate artifact distribution. To apply the method
to a different starting version deliberately, pass `--baseline-ref HEAD`; this
does not reproduce the original starting condition.

Use a clean checkout with a Git author identity configured. An author identity
must also be available to commits created in linked worktrees, for example
through your existing global Git configuration. Check `git var GIT_AUTHOR_IDENT`
inside a target checkout. Keep the target and experiment work directories
separate, and run only one coordinator on a given target repository at a time.

```bash
python scripts/check_environment.py --profile ferretdb --repo /path/to/FerretDB
python scripts/check_environment.py --profile mongodb-query --repo /path/to/mongo
```

## Configure a provider

```bash
cp .env.example .env
# Edit .env locally. Keep the credential file out of Git.
```

`main.py` loads this package's `.env`; existing exported variables take
precedence. Unused entries may remain blank.

| `--provider` | Credential | Default Orchestrator / agent model |
| --- | --- | --- |
| `anthropic` | `ANTHROPIC_API_KEY` | `claude-opus-5` / `claude-opus-5` |
| `deepseek` | `DEEPSEEK_API_KEY` | `deepseek-v4-pro` / `deepseek-v4-pro[1m]` |
| `openrouter` | `OPENROUTER_API_KEY` | `anthropic/claude-opus-5` / `anthropic/claude-opus-5` |
| `subscription` | Claude Code OAuth session | `claude-opus-5` / `claude-opus-5` |

These are configuration snapshots, not a live provider model catalog. If needed,
select account-accessible IDs with `--orchestrator-model` and `--agent-model`.
For subscription mode, authenticate through the CLI's supported login flow and
check `claude auth status --json`; the runner requires a Claude.ai OAuth session
with a supported Pro/Max subscription. API modes use the configured API key
and endpoint for the SDK Orchestrator and CLI agent subprocesses.

## Run static-only refactoring

```bash
source ./activate_project.sh
python main.py --profile ferretdb --repo /path/to/FerretDB \
  --provider deepseek --dynamic-mode off --run-id ferret_static_001

python main.py --profile mongodb-query --repo /path/to/mongo \
  --provider subscription --dynamic-mode off --run-id mongo_static_001
```

Use a new run ID for each fresh run. Results and worktrees default to
`production_runs/<profile>/`; override with `--work-root /path/to/work` when
needed. Target defaults and native commands are defined in
`production_profiles.py` and `scripts/production_validation.py`.

The MongoDB profile fixes edits/analysis and selected build/test targets to
`src/mongo/db/query/**`. Correctness tests exclude service-dependent integration
tests and benchmark targets. Bazel can compile transitive dependencies outside
Query. FerretDB uses its native short correctness tests with the development
build tag and race detection. Cold native builds, especially MongoDB, can take
substantial time and disk space; successful offline checks do not precompile them.

## Run with dynamic performance measurement

Provider selection is independent of `--dynamic-mode`:

| Mode | Behavior |
| --- | --- |
| `dynamic-focus` | Default for both production profiles. Each round evaluates up to three candidates for one performance issue. The eligible candidate with the lowest strictly improving score `0.1 × static penalty + dynamic score` wins. |
| `off` | Static-quality acceptance with build/tests; no performance benchmark |
| `observe` | Collect dynamic measurements while retaining static acceptance |
| `enforce` | Require static acceptance and a comparable joint quality/performance score improvement |

For MongoDB Query, the runner discovers eligible native benchmark targets
within Query and runs the selected canonical-query benchmark cases. It does
not need an external MongoDB service:

```bash
python main.py --profile mongodb-query --repo /path/to/mongo \
  --provider deepseek --dynamic-mode enforce --run-id mongo_dynamic_001
```

FerretDB dynamic runs require Docker/Compose, Task, and a dedicated test database.
Before a fresh dynamic run, `main.py` automatically invokes
`scripts/build-test-env.sh` inside the target checkout. That script pulls/builds
images, starts the target project's test service stack and initializes it.
Use an isolated test environment with the ports/container names available.
It is skipped for static mode and for resume; existing services must remain
usable when resuming. Set `FERRETDB_BENCHMARK_POSTGRESQL_URL` in `.env` to match
the PostgreSQL test instance prepared by that script. A URL is required but is
not included in serialized run configuration.

```bash
python scripts/check_environment.py --profile ferretdb \
  --repo /path/to/FerretDB --dynamic
python main.py --profile ferretdb --repo /path/to/FerretDB \
  --provider deepseek --dynamic-mode enforce --run-id ferret_dynamic_001
```

Dynamic-focus fixes seven repetitions and zero tolerance. Observe and enforce default to seven repetitions and tolerance `0.05`.
Accepted commits advance the rolling benchmark baseline. Enforce mode requires
`static_after + dynamic_penalty < static_before`; unavailable or incomparable
measurements fail acceptance. This is a quality/performance trade-off rule,
not a guarantee that every performance metric improves. Policy options include
`--dynamic-repetitions`, `--dynamic-tolerance`, `--dynamic-max-cv` and
`--dynamic-weights`; use `python main.py --help` for exact arguments.

## Resume and resource limits

Stop through the coordinator's normal interrupt handling, then confirm its
processes have exited before starting another run. To continue a retained run,
repeat the original repository, provider, models, dynamic policy and work root,
use the same run ID and add `--resume`. For older static-only and combined runs that used three agents per role, also pass `--analysts 3 --programmers 3`. Supply the original model IDs if their defaults have changed.

```bash
python main.py --profile mongodb-query --repo /path/to/mongo \
  --provider deepseek --dynamic-mode enforce --run-id mongo_dynamic_001 --resume
```

Keep the run directory and its target Git branches. Resume checks persisted
configuration and fingerprints; do not bypass a mismatch by editing state.
Run state from the separately maintained historical runners is outside this
standalone package's tested resume workflow.

DeepSeek defaults to a **300 CNY estimated cost ceiling**; set
`--max-run-cost-cny` explicitly when desired. Subscription mode uses token
ceilings, not billed-cost ceilings. `--max-run-input-tokens` and
`--max-run-output-tokens` close new dispatches at the configured totals.
In-flight work can finish after a ceiling, so these are not exact hard billing
limits. Price estimates use the snapshot in `coordination/model_pricing.py`.

Static-only and combined runs default to one Analyst and one Programmer. Observe defaults to three of each. Set `--analysts` and `--programmers` to override either pool in these modes. Dynamic-focus fixes both counts at three. MongoDB serializes complete
merge gates. The optional Linux quota supervisor is
`scripts/run_mongodb_subscription_loop.sh`; use `--help` before use and export
`MONGODB_REPO=/absolute/path/to/mongo` for a non-default checkout. It also
requires `flock` and the standard Linux process/resource utilities.

## Outputs and publication boundary

Each run writes `production_runs/<profile>/results/<run-id>/`, including
configuration/summary, state, penalty history, gate attempts, issue patches,
usage records and optional benchmark artifacts. Accepted changes remain on
`refactor/<run-id>`. The runner restores the original target checkout after a
normal shutdown. No target branch is pushed unless `--push-run-branch` is given.

Upload the source files in this package, including `tests/`, `prompts/`,
`scripts/`, `.env.example`, `.gitignore`, `AGENTS.md`, `requirements.txt`, and
`bin/README.md` with the tool installer and third-party notice. Exclude `.venv/`, `.cache/`, `.env`,
`repos/`, `production_runs/` and the installed `bin/duplo`, as specified in `.gitignore`.

## Verification boundary

The package is validated through fresh-environment dependency installation,
`pip check`, all offline suites, source relocation into a path containing
spaces, fake-CLI end-to-end runs and local prerequisite checks for both target
profiles. These checks do not establish live provider availability, successful
complete FerretDB/MongoDB native builds, or fresh database benchmark results.
Those depend on the target sources, host toolchains/services and account access.

Third-party tool provenance is recorded in [THIRD_PARTY.md](THIRD_PARTY.md).
