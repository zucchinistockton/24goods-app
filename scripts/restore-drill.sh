#!/usr/bin/env bash
# Isolated restore drill for ONE encrypted backup generation (issue #164, docs/operations-v6.md).
#
#   scripts/restore-drill.sh <generation directory> <age key file>
#
# Run it where the private age key lives: the owner's own computer, never production and never the
# dev box. Needs bash, age, docker, tar and sha256sum (Linux, macOS with coreutils, or WSL).
#
# It proves that the copy is intact, that the key opens every archive, and that the database really
# restores: into a throwaway PostgreSQL container without any network, removed at the end. Nothing
# decrypted is written to this computer's disk outside that container, and nothing contacts the shop,
# a payment gateway or a supplier. It only prints counts, never data.
set -euo pipefail
die() { printf 'FAIL %s\n' "$*" >&2; exit 1; }
ok() { printf 'ok   %s\n' "$*"; }
[[ $# -eq 2 ]] || { sed -n '2,13p' "$0" | sed 's/^# \{0,1\}//'; exit 1; }
SET=$1 KEY=$2
IMAGE=${DRILL_PG_IMAGE:-postgres:17-alpine}
for cmd in age docker tar sha256sum; do command -v "$cmd" >/dev/null || die "missing command: $cmd"; done
[[ -s "$SET/COMPLETE" && -s "$SET/MANIFEST.sha256" ]] || die "$SET is not a complete backup generation"
[[ -r "$KEY" ]] || die "cannot read the key file"

(cd "$SET" && sha256sum --quiet --strict -c MANIFEST.sha256) || die "a file does not match the manifest"
ok "every file matches the manifest"

for archive in "$SET"/*.tgz.age; do
  # listing reads the whole archive, so a truncated or damaged one fails here
  n=$(age -d -i "$KEY" "$archive" | tar -tzf - | wc -l) || die "cannot open $(basename "$archive") with this key"
  ((n > 0)) || die "$(basename "$archive") is empty"
  ok "$(basename "$archive") opens ($((n)) entries)"
done
[[ -e "$SET/vault-keys.tgz.age" ]] || die "the card-vault keys are missing from this generation"

NAME="goods24-restore-drill-$$"
trap 'docker rm -fv "$NAME" >/dev/null 2>&1 || true' EXIT
docker run -d --name "$NAME" --network none -e POSTGRES_HOST_AUTH_METHOD=trust "$IMAGE" >/dev/null \
  || die "could not start $IMAGE"
# the image starts a temporary server first: only the final one runs as PID 1
for _ in $(seq 60); do
  docker exec "$NAME" sh -c '[ "$(cat /proc/1/comm)" = postgres ] && pg_isready -q -U postgres' 2>/dev/null && break
  sleep 1
done
sql() { docker exec -i "$NAME" psql -U postgres -v ON_ERROR_STOP=1 -qAt -d "$1" -c "$2"; }
sql postgres 'CREATE DATABASE drill' || die "PostgreSQL did not start"
# the dump grants to and names these roles in its row-security policies
for role in app_owner app_api app_delivery app_procurement; do sql postgres "CREATE ROLE $role"; done
age -d -i "$KEY" "$SET/database.dump.age" \
  | docker exec -i "$NAME" pg_restore -U postgres -d drill --exit-on-error || die "the database did not restore"
want=$(tr -d '[:space:]' < "$SET/schema.txt")
have=$(sql drill 'SELECT version_num FROM alembic_version')
[[ -n "$want" && "$want" == "$have" ]] || die "restored schema is '$have', the backup says '$want'"
ok "database restored, schema $have"
for table in tenants users orders payments audit_log; do
  n=$(sql drill "SELECT count(*) FROM $table") || die "table $table is missing"
  ((n > 0)) || die "table $table is empty"
  ok "$table: $n rows"
done
forced=$(sql drill "SELECT count(*) FROM pg_class WHERE relkind='r' AND relforcerowsecurity")
((forced > 0)) || die "row-level security was not restored"
ok "row-level security is on for $forced tables"

at=$(date -u +%Y-%m-%dT%H:%M:%SZ)
printf '\nPASSED %s for %s\nRecord it from the dev box:  scripts/prod.sh record-restore-drill %s\n' \
  "$at" "$(basename "$SET")" "$at"
