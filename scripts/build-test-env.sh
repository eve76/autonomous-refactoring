#!/usr/bin/env bash

set -Eeuo pipefail

ROOT="$(git rev-parse --show-toplevel)"
cd "$ROOT"

if [[ -f "$ROOT/.env.local" ]]; then
  # shellcheck disable=SC1091
  source "$ROOT/.env.local"
fi

export PATH="$ROOT/bin:$PATH"
export GOTOOLCHAIN="${GOTOOLCHAIN:-go1.25.7}"

POSTGRES_USER="${POSTGRES_USER:-pg-user}"
POSTGRES_PASSWORD="${POSTGRES_PASSWORD:-pg-pass}"
POSTGRES_DB="${POSTGRES_DB:-postgres}"

YSQL_USER="${YSQL_USER:-pg-user}"
YSQL_PASSWORD="${YSQL_PASSWORD:-pg-pass}"
YSQL_DB="${YSQL_DB:-yugabyte}"

MONGO_USER="${MONGO_USER:-username}"
MONGO_PASSWORD="${MONGO_PASSWORD:-password}"

WAIT_TIMEOUT="${WAIT_TIMEOUT:-300}"

echo "Repository: $ROOT"
echo "Go toolchain: $GOTOOLCHAIN"
echo

command -v go >/dev/null
command -v task >/dev/null
command -v docker >/dev/null

go version
task --version
docker version --format 'Docker client: {{.Client.Version}}'
docker compose version

wait_until() {
  local description="$1"
  shift

  local started
  started="$(date +%s)"

  echo
  echo "Waiting for $description"

  until "$@"; do
    local now
    now="$(date +%s)"

    if (( now - started >= WAIT_TIMEOUT )); then
      echo "Timed out waiting for $description after ${WAIT_TIMEOUT}s."
      return 1
    fi

    sleep 3
  done

  echo "$description is ready."
}

postgres_ready() {
  docker exec \
    -e "PGPASSWORD=$POSTGRES_PASSWORD" \
    ferretdb_postgres \
    pg_isready \
      -h 127.0.0.1 \
      -p 5432 \
      -U "$POSTGRES_USER" \
      -d "$POSTGRES_DB" \
      >/dev/null 2>&1
}

yugabyte_ready() {
  docker exec \
    -e "PGPASSWORD=$YSQL_PASSWORD" \
    ferretdb_yugabytedb \
    bash -lc \
    "ysqlsh \
      -h \"\$(hostname)\" \
      -p 5433 \
      -U '$YSQL_USER' \
      -d '$YSQL_DB' \
      -Atqc 'select 1;'" \
      2>/dev/null |
    grep -qx '1'
}

mongodb_ready() {
  docker compose exec -T mongodb \
    mongosh \
    'mongodb://127.0.0.1:37017/?directConnection=true' \
    --quiet \
    --eval 'db.runCommand({ping: 1}).ok' \
    2>/dev/null |
    grep -qx '1'
}

mongodb_secure_ready() {
  docker compose exec -T mongodb-secure \
    mongosh \
    "mongodb://${MONGO_USER}:${MONGO_PASSWORD}@127.0.0.1:47017/admin?directConnection=true" \
    --quiet \
    --eval 'db.runCommand({ping: 1}).ok' \
    2>/dev/null |
    grep -qx '1'
}

echo
echo "Pulling external images"
task env-pull

echo
echo "Building dependency images from the current repository"
docker compose build --pull --no-cache

echo
echo "Starting containers"
task env-up-detach

echo
docker compose ps

wait_until "PostgreSQL" postgres_ready
wait_until "YugabyteDB YSQL" yugabyte_ready
wait_until "MongoDB" mongodb_ready
wait_until "MongoDB Secure" mongodb_secure_ready

echo
echo "All database processes are reachable."
echo "Running env-setup exactly once."

set -o pipefail
task env-setup 2>&1 | tee env-setup.log
setup_status=${PIPESTATUS[0]}

if (( setup_status != 0 )); then
  echo
  echo "env-setup failed with exit code $setup_status."
  echo "Do not run env-setup again against this partially initialized state."
  echo "Clean the partially initialized Docker test environment before retrying."
  exit "$setup_status"
fi

echo
echo "Verifying PostgreSQL"
docker exec \
  -e "PGPASSWORD=$POSTGRES_PASSWORD" \
  ferretdb_postgres \
  psql \
    -h 127.0.0.1 \
    -p 5432 \
    -U "$POSTGRES_USER" \
    -d "$POSTGRES_DB" \
    -Atqc 'select version();'

echo
echo "Verifying YugabyteDB"
docker exec \
  -e "PGPASSWORD=$YSQL_PASSWORD" \
  ferretdb_yugabytedb \
  bash -lc \
  "ysqlsh \
    -h \"\$(hostname)\" \
    -p 5433 \
    -U '$YSQL_USER' \
    -d '$YSQL_DB' \
    -Atqc 'select version();'"

echo
echo "Verifying MongoDB Secure replica set"
docker compose exec -T mongodb-secure \
  mongosh \
  "mongodb://${MONGO_USER}:${MONGO_PASSWORD}@127.0.0.1:47017/admin?replicaSet=rs0" \
  --quiet \
  --eval '
    const status = rs.status();
    printjson({
      ok: status.ok,
      myState: status.myState,
      members: status.members.map(member => ({
        name: member.name,
        stateStr: member.stateStr,
        health: member.health
      }))
    });
  '

echo
echo "Final container state"
docker compose ps

echo
echo "Environment initialization completed successfully."
