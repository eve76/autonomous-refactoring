# Scope and execution

MongoDB changes and explicitly selected build, test, and benchmark targets must
remain within `src/mongo/db/query/**`. Transitive build dependencies may lie
outside that directory. Do not run integration tests requiring an external
MongoDB service unless explicitly requested.

Before running this package, source `./activate_project.sh` and use `python`
or `$EXPERIMENT_PYTHON` from that environment. Do not use another experiment's
virtual environment. Run offline verification with `python tests/run_all.py`.

Keep credentials, target checkouts, generated worktrees, results and caches out
of the published source package. Model/provider selection and dynamic mode
are independent options; preserve the static/dynamic acceptance rules.
