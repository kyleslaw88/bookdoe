#!/usr/bin/env bash
# Bring bookdoe and openreads up with docker compose (Open Library mocked) and check
# /readyz, /api/v2/health and one search. Run from a clean checkout; tears everything down.
set -euo pipefail
cd "$(dirname "$0")/.."
export COMPOSE_PROJECT_NAME=bookdoe-smoke BOOKDOE_PORT=${BOOKDOE_PORT:-18795}
export BOOKDOE_CONFIG_DIR=$(mktemp -d) OPENREADS_DATA_DIR=$(mktemp -d)
export BOOKDOE_IMAGE=bookdoe:smoke OPENREADS_IMAGE=openreads:smoke PUID=$(id -u) PGID=$(id -g)
dc() { docker compose -f docker-compose.yml -f docker-compose.smoke.yml "$@"; }
trap 'dc logs --tail=50 || true; dc down -v || true; rm -rf "$BOOKDOE_CONFIG_DIR" "$OPENREADS_DATA_DIR"' EXIT
dc up -d --build --wait --wait-timeout 180
curl -fsS "http://localhost:$BOOKDOE_PORT/readyz" >/dev/null && echo "readyz ok"
dc exec -T openreads python3 -c "import urllib.request as u; print(u.urlopen('http://localhost:8790/api/v2/health').read().decode())"
dc exec -T openreads python3 -c "
import urllib.request as u, urllib.parse as p
b = u.urlopen('http://localhost:8790/api/v2/search?q=' + p.quote('smoke test')).read().decode()
assert 'Smoke Test Book' in b, b
print('search ok')"
