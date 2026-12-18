#!/bin/sh
set -eu
PUID="${PUID:-99}"
PGID="${PGID:-100}"
UMASK="${UMASK:-002}"
umask "$UMASK"
# uvicorn trusts X-Forwarded-* only from these peers (never "*"): the reverse proxies listed in
# BOOKDOE_TRUSTED_PROXIES, else loopback only. An explicit FORWARDED_ALLOW_IPS wins.
export FORWARDED_ALLOW_IPS="${FORWARDED_ALLOW_IPS:-${BOOKDOE_TRUSTED_PROXIES:-127.0.0.1}}"
if [ "$(id -u)" = "0" ]; then
  groupmod -o -g "$PGID" bookdoe 2>/dev/null || true
  usermod -o -u "$PUID" bookdoe 2>/dev/null || true
  mkdir -p /config
  chown -R "$PUID:$PGID" /config
  # First start without BOOKDOE_SECRET_KEY: generate one into the config volume
  # (never into the image) as the application user, so the file is owned by it.
  gosu "$PUID:$PGID" python -m app.cli ensure-secret || true
  exec gosu "$PUID:$PGID" "$@"
fi
python -m app.cli ensure-secret || true
exec "$@"
