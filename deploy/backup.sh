#!/usr/bin/env bash
# Explicit maintenance action. Encrypted whole-set backup; never invoked by application code.
# Requires age, docker, flock, sha256sum, tar. Public recipients live outside Git.
set -euo pipefail
umask 077
BK=${BACKUP_DIR:-/opt/kesiv/backups}
D=${DEPLOY_DIR:-/opt/kesiv/deploy}
RECIPIENTS=${BACKUP_RECIPIENTS:-/opt/kesiv/backup-recipients.txt}
VAULT_RECIPIENTS=${BACKUP_VAULT_RECIPIENTS:-/opt/kesiv/backup-vault-recipients.txt}
# the buyer-credential private key (upstream_direct) has its OWN recipients: whoever can restore card
# secrets must not automatically be able to open buyers' account sessions
CRED_RECIPIENTS=${BACKUP_CRED_RECIPIENTS:-/opt/kesiv/backup-cred-recipients.txt}
GATEWAY_STATE=${BACKUP_GATEWAY_STATE:-required} # required | disabled (only when no real USDT gateway)
# `procurement` and `bepusdt` are profile-gated (docs/production.md): without these, compose does
# not know those services, so the resume below would leave two of the fenced writers down.
export COMPOSE_PROFILES=${BACKUP_COMPOSE_PROFILES:-procurement,usdt}
for cmd in age docker flock sha256sum tar; do command -v "$cmd" >/dev/null; done
[[ -s "$RECIPIENTS" && -s "$VAULT_RECIPIENTS" && -f "$D/.env" ]]
[[ "$GATEWAY_STATE" == required || "$GATEWAY_STATE" == disabled ]]
mkdir -p "$BK"; chmod 700 "$BK"
exec 9>"$BK/.backup.lock"
flock -n 9 || { echo 'backup already running' >&2; exit 75; }
TS=$(date -u +%Y%m%dT%H%M%SZ)-$(od -An -N4 -tx1 /dev/urandom | tr -d ' \n')
STAGE=$(mktemp -d "$BK/.partial-$TS-XXXXXX")
DC=(docker compose -f "$D/docker-compose.yml" -f "$D/docker-compose.prod.yml" --env-file "$D/.env")
RUNNING=()
RESUME_FAILED=0
resume() {
  if ((${#RUNNING[@]})); then
    # `up -d --no-deps`, never `start`: `start` pulls in each service's depends_on, so the writers
    # could only come back once the `migrate` one-shot had succeeded. On 2026-12-18 it could not
    # (the app_owner password had gone stale in the 12-17 credential rotation), and api, delivery
    # and procurement stayed down for an hour because a BACKUP could not finish. A backup must
    # never be able to stop the shop: --no-deps brings back exactly what was fenced, and whether
    # the schema is migratable is a deploy's business, not a backup's.
    "${DC[@]}" up -d --no-deps --wait --wait-timeout 180 "${RUNNING[@]}" >/dev/null \
      || RESUME_FAILED=1
    RUNNING=()
  fi
}
cleanup() { resume; rm -rf -- "$STAGE"; }
trap cleanup EXIT
# The writers are only safe to fence once we know they can come back. The resume runs the same
# image with the same env file as `migrate`, against the same roles, so a credential the rotation
# left behind is found HERE - with everything still serving - instead of after the dump, when the
# shop is already down. `alembic current` reads one row and changes nothing.
if ! db_check=$("${DC[@]}" run --rm --no-deps --entrypoint alembic migrate current 2>&1); then
  printf 'database not reachable with the migrate credential: NOT fencing the writers\n%s\n' \
    "$db_check" >&2
  exit 1
fi
# Issue #257: on 2027-01-01 a backup stopped the api seconds after a buyer had pressed "Pay", and the
# payment never happened. Wait while somebody is paying, but not for ever: a backup that never runs
# is worse. PAYING_SQL is the same text in scripts/prod.sh (scripts/test_backup_v6.py compares them).
PAYING_SQL="SELECT count(*) FROM orders o WHERE o.status = 'pending_payment' AND o.expires_at > now()
  AND (o.created_at > now() - interval '5 minutes' OR EXISTS (SELECT 1 FROM payment_attempts a
    WHERE a.local_ref IN (o.order_no, (SELECT c.checkout_no FROM checkouts c WHERE c.id = o.checkout_id))
      AND a.status IN ('preparing', 'ready', 'unknown') AND a.created_at > now() - interval '6 minutes'))"
PAYING_WAIT=${BACKUP_PAYING_WAIT:-900} # seconds; 0 = do not look
PAYING_STEP=${BACKUP_PAYING_STEP:-15}
waited=0
while ((waited < PAYING_WAIT)); do
  # an answer that is not a number (an old schema, a database error) must never stop a backup
  paying=$("${DC[@]}" exec -T postgres psql -U postgres -d goods24 -Atc "$PAYING_SQL" 2>/dev/null) || paying=
  [[ "$paying" =~ ^[1-9][0-9]*$ ]] || break
  ((waited)) || echo "a buyer is paying right now ($paying): waiting up to ${PAYING_WAIT}s before the writers stop" >&2
  sleep "$PAYING_STEP"; waited=$((waited + PAYING_STEP))
done
((waited < PAYING_WAIT || PAYING_WAIT == 0)) || echo 'still a payment in progress: going on' >&2
# Fencing writers gives a consistent PG/media/provider capture. Preserve stopped services.
mapfile -t ACTIVE < <("${DC[@]}" ps --status running --services)
for svc in api delivery procurement bepusdt; do
  for active in "${ACTIVE[@]}"; do [[ "$active" != "$svc" ]] || RUNNING+=("$svc"); done
done
if ((${#RUNNING[@]})); then "${DC[@]}" stop -t 45 "${RUNNING[@]}" >/dev/null; fi
"${DC[@]}" exec -T postgres pg_dump -U postgres -Fc goods24 | age -R "$RECIPIENTS" > "$STAGE/database.dump.age"
# No live SQLite copy: gateway was cleanly stopped above, and all WAL/SHM files are included.
archive_volume() {
  docker volume inspect "$1" >/dev/null
  # DAC_READ_SEARCH is the one capability this needs and the weakest that works: the uploads
  # volume belongs to the app's uid with mode 750, so `--cap-drop ALL` left even root unable to
  # traverse it and the whole backup died on `tar: can't change directory to '/data'` (c4,
  # 2026-12-12). It grants read/traverse only - no write bypass - and the mount is :ro with no
  # network, a read-only rootfs and no-new-privileges. Running as the volume's uid instead would
  # have to guess that uid per volume and breaks the moment a container is rebuilt.
  docker run --rm --network none --read-only --cap-drop ALL --cap-add DAC_READ_SEARCH \
    --security-opt no-new-privileges \
    --memory 128m --pids-limit 64 -v "$1:/data:ro" --entrypoint tar postgres:17-alpine -C /data -czf - .
}
archive_volume goods24_uploads | age -R "$RECIPIENTS" > "$STAGE/uploads.tgz.age"
if [[ "$GATEWAY_STATE" == required ]]; then
  archive_volume goods24_bepusdt_data | age -R "$RECIPIENTS" > "$STAGE/bepusdt.tgz.age"
fi
# Vault private KEKs (and the buyer-credential private key of upstream_direct) use a separate
# recovery recipient/access policy.
tar -C "$D" --exclude=secrets/vault_private_keys.json --exclude=secrets/cred_private_keys.json \
  -czf - .env env secrets docker-compose.yml docker-compose.prod.yml \
  | age -R "$RECIPIENTS" > "$STAGE/config.tgz.age"
tar -C "$D" -czf - secrets/vault_private_keys.json | age -R "$VAULT_RECIPIENTS" > "$STAGE/vault-keys.tgz.age"
if [[ -f "$D/secrets/cred_private_keys.json" ]]; then
  if [[ ! -s "$CRED_RECIPIENTS" ]]; then
    echo "WARNING: $CRED_RECIPIENTS missing: the credential key is sealed to the VAULT recipients" >&2
    CRED_RECIPIENTS=$VAULT_RECIPIENTS
  fi
  tar -C "$D" -czf - secrets/cred_private_keys.json | age -R "$CRED_RECIPIENTS" > "$STAGE/cred-keys.tgz.age"
fi
"${DC[@]}" exec -T postgres psql -U postgres -d goods24 -Atc 'SELECT version_num FROM alembic_version' > "$STAGE/schema.txt"
"${DC[@]}" images --format json > "$STAGE/images.json"
printf 'format=24goods-backup-v2\ncreated_at=%s\ngateway_state=%s\nconsistency=writers-fenced\n' "$(date -u +%FT%TZ)" "$GATEWAY_STATE" > "$STAGE/metadata.txt"
resume
((RESUME_FAILED == 0)) || { echo 'writer restart failed; backup not published' >&2; exit 1; }
(cd "$STAGE" && sha256sum -- *.age schema.txt images.json metadata.txt > MANIFEST.sha256 && sha256sum -c MANIFEST.sha256 >/dev/null)
# Final marker is inside the atomic directory rename; partial sets are never complete.
printf '%s\n' "$TS" > "$STAGE/COMPLETE"
sync -f "$STAGE"
mv "$STAGE" "$BK/$TS"
STAGE=$(mktemp -d "$BK/.cleanup-$TS-XXXXXX")
echo "backup complete: $TS (encrypted; offsite/restore verification still required)"
# Retention, added 2026-12-12 (issue #164). The rule stays "require an offsite receipt", but
# keeping every generation forever is not an option on c4: the root filesystem sits at ~88 % and a
# nightly generation is ~16 MB, so unbounded growth fills the disk in months. So prune only what is
# provably safe to lose - a generation that is COMPLETE, carries the OFFSITE_VERIFIED receipt
# `scripts/prod.sh backup` writes after copying and checksumming the set onto another host, and is
# older than KEEP_DAYS - and never drop below KEEP_MIN generations, verified or not.
KEEP_DAYS=${BACKUP_KEEP_DAYS:-14}
KEEP_MIN=${BACKUP_KEEP_MIN:-3}
mapfile -t GENS < <(find "$BK" -mindepth 2 -maxdepth 2 -name COMPLETE -printf '%h\n' | sort)
kept=${#GENS[@]}
for gen in "${GENS[@]}"; do          # oldest first: the timestamp prefix sorts chronologically
  ((kept > KEEP_MIN)) || break
  [[ -f "$gen/OFFSITE_VERIFIED" ]] || continue
  [[ -n $(find "$gen/COMPLETE" -mtime +"$KEEP_DAYS" -print -quit) ]] || continue
  rm -rf -- "$gen" && kept=$((kept - 1)) \
    && echo "pruned $(basename "$gen"): offsite-verified and older than $KEEP_DAYS days"
done
# A crashed run can leave a staging directory behind; it is never a complete set.
find "$BK" -mindepth 1 -maxdepth 1 -type d -name '.partial-*' -mtime +1 -exec rm -rf -- {} +
find "$BK" -mindepth 1 -maxdepth 1 -type d -name '.cleanup-*' -mtime +1 -exec rm -rf -- {} +
