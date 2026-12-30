#!/usr/bin/env bash
# Copy the encrypted backup generations production made by itself (deploy/backup.sh, nightly on c4)
# to this box - the newest, plus any older COMPLETE one still without a receipt - verify each against
# its own manifest, and only then record the OFFSITE_VERIFIED receipt on production. That receipt is what lets backup.sh prune a
# generation past its retention window, so while this pull fails, production keeps every
# generation and its disk fills up.
#
# Never runs or replaces the backup script on production (scripts/prod.sh backup does that); the
# receipt is its only write there. Route and credential: scripts/lib/prod-access.sh.
# Cron on the dev box, /etc/cron.d/kesiv-pull-backups (the path is the repo on THAT box; it moved
# with the 2026-12-17 dev-box migration, and the pull silently stopped until it was reinstalled):
# 45 20 * * * root cd /root/01project/24goods_web && scripts/pull-prod-backups.sh >> /root/kesiv-backups/pull.log 2>&1
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
# shellcheck source=scripts/lib/prod-access.sh
. "$ROOT/scripts/lib/prod-access.sh"
DEST="${PROD_LOCAL_BACKUPS:-/root/kesiv-backups}"
REMOTE="${PROD_REMOTE_DIR:-/opt/kesiv/backups}"
KEEP="${KEEP_SETS:-14}"
GEN_RE='^[0-9]{8}T[0-9]{6}Z-[0-9a-f]{8}$'

log() { echo "$(date -u +%FT%TZ) $*"; }
fail() { log "FAIL $*"; exit 1; }
msg=$(prod_access_check) || fail "$msg"
[[ "$KEEP" =~ ^[1-9][0-9]*$ ]] || fail "KEEP_SETS must be a positive integer"
mkdir -p "$DEST"; chmod 700 "$DEST"; umask 077
# One pull at a time (cron and a manual run must not publish the same generation twice).
exec 9>"$DEST/.pull.lock"
flock -n 9 || { log "another pull is running; nothing to do"; exit 0; }
# A pull killed outright (OOM, SIGKILL) skips its EXIT trap and leaves its staging directory. Only
# day-old ones are removed: prod.sh backup stages in the same directory and may be running now.
find "$DEST" -mindepth 1 -maxdepth 1 -type d -name '.partial-2*' -mmin +1440 -exec rm -rf -- {} +

# A generation counts only once its manifest verifies here: the copy goes to a private staging
# directory, is checked, and is moved into place in one rename. An interrupted or corrupt copy
# therefore never looks complete, and the next run starts it again (issue #54 F2).
verified() {
  [[ -s "$1/COMPLETE" && -s "$1/MANIFEST.sha256" ]] \
    && (cd "$1" && sha256sum --quiet --strict -c MANIFEST.sha256 >/dev/null 2>&1)
}
# A receipt lets production delete its copy, so ours must be the very set production wrote: the
# manifest verifies the members, and the manifest itself must match production's byte for byte (a
# shorter manifest would verify a copy that is missing members).
same_manifest() {
  local want
  want=$(rsh "sha256sum < $REMOTE/$1/MANIFEST.sha256") || return 1
  [[ -n "$want" && "$want" == "$(sha256sum < "$2/MANIFEST.sha256")" ]]
}
receipt() {
  rsh "umask 077; f=$REMOTE/$1/OFFSITE_VERIFIED; [ -s \$f ] || date -u +%FT%TZ > \$f"
}

# What production holds: every COMPLETE generation and which of them already carry a receipt.
listing=$(rsh "find $REMOTE -mindepth 2 -maxdepth 2 \\( -name COMPLETE -o -name OFFSITE_VERIFIED \\) -size +0 -printf '%f %h\\n'") \
  || fail "cannot reach production"
complete=(); declare -A receipted=()
while read -r kind dir; do
  g=${dir##*/}
  [[ "$g" =~ $GEN_RE ]] || continue
  case "$kind" in COMPLETE) complete+=("$g") ;; OFFSITE_VERIFIED) receipted[$g]=1 ;; esac
done <<<"$listing"
((${#complete[@]})) || fail "no complete backup generation found on production"
mapfile -t complete < <(printf '%s\n' "${complete[@]}" | sort)
newest=${complete[-1]}
# The newest generation first, then - oldest first - every other one still without a receipt: a night
# this pull missed (host down, credential rotated) is caught up on the next run. Without that, a
# missed generation never gets a receipt, so backup.sh can never prune it and the disk leaks.
todo=("$newest")
for g in "${complete[@]}"; do
  [[ "$g" == "$newest" || -n "${receipted[$g]:-}" ]] || todo+=("$g")
done

stage=""
trap '[[ -z "$stage" ]] || rm -rf -- "$stage"' EXIT
pull_one() {
  local gen=$1 out="$DEST/$1"
  if [[ -e "$out" ]] && verified "$out" && same_manifest "$gen" "$out"; then
    receipt "$gen" || { log "FAIL copy of $gen is verified but the receipt could not be written"; return 1; }
    log "ok already have $gen"
    return 0
  fi
  stage=$(mktemp -d "$DEST/.partial-$gen-XXXXXX")
  if ! rsh "tar -C $REMOTE -cf - $gen" | tar -xf - -C "$stage" --no-same-owner --no-same-permissions; then
    log "FAIL copy of $gen was interrupted"; return 1
  fi
  [[ "$(ls -A "$stage")" == "$gen" ]] || { log "FAIL unexpected content in the stream for $gen"; return 1; }
  verified "$stage/$gen" || { log "FAIL checksum mismatch for $gen"; return 1; }
  # the manifest itself crossed the same wire: it must be the very one production wrote
  same_manifest "$gen" "$stage/$gen" || { log "FAIL checksum mismatch for $gen"; return 1; }
  rm -f -- "$stage/$gen/OFFSITE_VERIFIED"  # a receipt describes production's copy, not this one
  # an older copy of the same generation that no longer verifies (errexit is off in here: check it)
  rm -rf -- "$out" || { log "FAIL cannot replace the old copy of $gen"; return 1; }
  mv -T -- "$stage/$gen" "$out" || { log "FAIL cannot publish $gen"; return 1; }
  rm -rf -- "$stage"; stage=""
  receipt "$gen" || { log "FAIL copied and verified $gen but the receipt could not be written"; return 1; }
  log "ok pulled $gen ($(du -sk "$out" | cut -f1) KiB, manifest sha256 $(sha256sum < "$out/MANIFEST.sha256" | cut -c1-16))"
}
# One bad generation must not stop the others (a corrupt old one would otherwise block every newer
# night); the exit status still reports it, so cron mail / the log shows the failure.
failed=0
for g in "${todo[@]}"; do
  pull_one "$g" || failed=1
  [[ -z "$stage" ]] || { rm -rf -- "$stage"; stage=""; }
done

# Keep the newest $KEEP generations here; every directory matching the name was verified before it
# was moved into place. A caught-up generation older than the newest $KEEP is dropped again right
# away - exactly as if it had been pulled on time and aged out - but it was verified first, so its
# receipt is true, and production then prunes it on its own schedule. Anything else (the pre-2026-12 plaintext sets, staging leftovers) is left
# alone - those are reviewed by hand, never deleted by a cron job.
find "$DEST" -mindepth 1 -maxdepth 1 -type d -printf '%f\n' | { grep -E "$GEN_RE" || true; } | sort \
  | head -n -"$KEEP" | while read -r old; do rm -rf -- "${DEST:?}/$old"; done
exit "$failed"
