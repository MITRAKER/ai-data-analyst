#!/usr/bin/env bash
# Starts a Postgres server for the integration tests (backend/tests/test_postgres_live.py).
# Like a database in the cloud, it only talks TLS with a certificate, here one
# from a small certificate authority (CA) that this script makes. So the tests
# check the import over a verified TLS connection, and that a server whose
# certificate the app can't verify is refused.
#
# CI runs it before the tests. To run the integration tests yourself (Docker
# must be running):
#   eval "$(scripts/test-postgres.sh start)"
#   cd backend && uv run pytest -m postgres
#   scripts/test-postgres.sh stop
#
# "start" prints the setting that the tests read, as an export line:
#   TEST_POSTGRES_URL  a superuser's connection, which the tests use to set up their
#                      data. It checks the server's certificate with the test CA.
#
# Usage: scripts/test-postgres.sh start|stop
set -euo pipefail

# Pinned by digest, so that every run uses the same image. TEST_POSTGRES_IMAGE
# may name a copy of it, such as one on a mirror.
image="${TEST_POSTGRES_IMAGE:-postgres:18-alpine@sha256:0115267ab5a509022df9319c77be365cef335adb71556c75f60f5360ee247e71}"
container="ai-data-analyst-test-postgres"
certs="${TMPDIR:-/tmp}/ai-data-analyst-test-postgres"

fail() {
  echo "test-postgres.sh: $*" >&2
  exit 1
}

make_certificates() {
  rm -rf "$certs"
  mkdir -p "$certs"
  # The CA, then a certificate for localhost and 127.0.0.1 that the CA signs.
  # They expire after 2 days: they only live for a test run.
  openssl req -x509 -newkey rsa:2048 -nodes -days 2 -subj "/CN=ai-data-analyst test CA" \
    -keyout "$certs/ca.key" -out "$certs/ca.crt" 2>/dev/null
  openssl req -newkey rsa:2048 -nodes -subj "/CN=localhost" \
    -keyout "$certs/server.key" -out "$certs/server.csr" 2>/dev/null
  printf 'subjectAltName=DNS:localhost,IP:127.0.0.1\n' >"$certs/server.ext"
  openssl x509 -req -days 2 -in "$certs/server.csr" -CA "$certs/ca.crt" -CAkey "$certs/ca.key" \
    -CAcreateserial -extfile "$certs/server.ext" -out "$certs/server.crt" 2>/dev/null
  # The container copies the key and makes it readable by Postgres alone.
  chmod 644 "$certs/server.key"
}

start() {
  command -v docker >/dev/null || fail "Docker is not installed."
  command -v openssl >/dev/null || fail "openssl is not installed."
  make_certificates
  # A new random password for every run, for a server that only this computer can reach.
  local password
  password="$(openssl rand -hex 16)"
  docker rm --force "$container" >/dev/null 2>&1 || true
  # "127.0.0.1::5432" publishes Postgres on a free port that only this computer
  # can reach. Postgres starts with TLS on, and refuses connections without it.
  docker run --detach --name "$container" --publish 127.0.0.1::5432 \
    --env POSTGRES_PASSWORD="$password" --env POSTGRES_HOST_AUTH_METHOD=scram-sha-256 \
    --volume "$certs:/certs:ro" --entrypoint sh "$image" -c '
      install -o postgres -g postgres -m 600 /certs/server.key /var/lib/postgresql/server.key
      install -o postgres -g postgres -m 644 /certs/server.crt /var/lib/postgresql/server.crt
      printf "local all all trust\nhostssl all all all scram-sha-256\n" > /var/lib/postgresql/hba.conf
      exec docker-entrypoint.sh postgres -c ssl=on \
        -c ssl_cert_file=/var/lib/postgresql/server.crt \
        -c ssl_key_file=/var/lib/postgresql/server.key \
        -c hba_file=/var/lib/postgresql/hba.conf' >/dev/null

  # Wait until the server answers on its TCP port (at most 60 seconds). The
  # image first runs a setup server without TCP, so this waits for the real one.
  local ready=""
  for _ in $(seq 1 60); do
    if docker exec "$container" pg_isready --quiet --host 127.0.0.1 --username postgres; then
      ready="yes"
      break
    fi
    sleep 1
  done
  if [ -z "$ready" ]; then
    docker logs "$container" >&2 || true
    fail "Postgres did not start within 60 seconds."
  fi
  local port
  port="$(docker port "$container" 5432/tcp | head -n 1 | sed 's/.*://')"
  local query="sslmode=verify-full&sslrootcert=$certs/ca.crt"
  echo "export TEST_POSTGRES_URL='postgresql://postgres:$password@localhost:$port/postgres?$query'"
}

stop() {
  docker rm --force "$container" >/dev/null 2>&1 || true
  rm -rf "$certs"
}

case "${1:-}" in
  start) start ;;
  stop) stop ;;
  *) fail "Usage: scripts/test-postgres.sh start|stop" ;;
esac
