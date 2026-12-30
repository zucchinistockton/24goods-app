# shellcheck shell=bash
# How the dev box reaches production. Sourced by scripts/prod.sh and scripts/pull-prod-backups.sh so
# the two can never again disagree about the route (they did: the backup pull kept a hardcoded
# address and a credential that had stopped working, and failed every night without anyone seeing).
#
# The route lives with the other secrets, never in git - this repository is public, so it carries
# no address, port or credential. $PROD_SECRETS_DIR/prod-access.env (default /root/.secrets) holds
#   PROD_HOST, PROD_SSH_PORT, PROD_SSH_USER (default root),
#   PROD_SSH_KEY_FILE   a file name inside the secrets directory holding the SSH private key (preferred),
#   PROD_SSH_PW_FILE    or, without a key, one holding the SSH password (needs sshpass),
#   PROD_LXD_CONTAINER  set when SSH lands on the container host rather than inside the app container,
#   PROD_CONTAINER_CLI  that host's container manager: lxc (default) or incus.
# The file is read key by key and never sourced, so no value in it can execute. An environment
# variable of the same name still wins (the synthetic tests rely on that).
#
# Provides: SECRETS HOST PORT RUSER KEY_FILE PW_FILE LXD_CT CT_CLI SSH_OPTS, prod_access_check, rsh.

SECRETS="${PROD_SECRETS_DIR:-/root/.secrets}"
_prod_acc() {
  [[ -r "$SECRETS/prod-access.env" ]] && sed -n "s/^$1=//p" "$SECRETS/prod-access.env" | tail -1 | tr -d '\r'
  return 0
}
HOST="${PROD_HOST:-$(_prod_acc PROD_HOST)}"
PORT="${PROD_SSH_PORT:-$(_prod_acc PROD_SSH_PORT)}"
RUSER="${PROD_SSH_USER:-$(_prod_acc PROD_SSH_USER)}"
RUSER="${RUSER:-root}"
KEY_FILE="${PROD_SSH_KEY_FILE:-$(_prod_acc PROD_SSH_KEY_FILE)}"
KEY_FILE="${KEY_FILE:+$SECRETS/$KEY_FILE}"
PW_FILE="${PROD_SSH_PW_FILE:-$(_prod_acc PROD_SSH_PW_FILE)}"
PW_FILE="$SECRETS/${PW_FILE:-c4_ssh_pw}"
LXD_CT="${PROD_LXD_CONTAINER:-$(_prod_acc PROD_LXD_CONTAINER)}"
CT_CLI="${PROD_CONTAINER_CLI:-$(_prod_acc PROD_CONTAINER_CLI)}"
CT_CLI="${CT_CLI:-lxc}"
SSH_OPTS=(-p "$PORT" -o StrictHostKeyChecking=accept-new -o ServerAliveInterval=30 -o LogLevel=ERROR)

# Prints the problem and returns 1; each caller reports it in its own way.
prod_access_check() {
  if [[ -z "$HOST" || -z "$PORT" ]]; then
    echo "set PROD_HOST and PROD_SSH_PORT in $SECRETS/prod-access.env (or the environment)"
    return 1
  fi
  if [[ -n "$LXD_CT" && ! "$LXD_CT" =~ ^[A-Za-z0-9][A-Za-z0-9-]*$ ]]; then
    echo "PROD_LXD_CONTAINER is not a container name"
    return 1
  fi
  # it becomes a command name on the production host: only these two, never free text
  if [[ "$CT_CLI" != lxc && "$CT_CLI" != incus ]]; then
    echo "PROD_CONTAINER_CLI must be lxc or incus"
    return 1
  fi
  if [[ -n "$KEY_FILE" ]]; then
    [[ -r "$KEY_FILE" ]] || { echo "missing $KEY_FILE"; return 1; }
    return 0
  fi
  [[ -r "$PW_FILE" ]] || { echo "missing $PW_FILE"; return 1; }
  command -v sshpass >/dev/null || { echo "missing 'sshpass' (needed without PROD_SSH_KEY_FILE)"; return 1; }
}

# With a key there is no password fallback: BatchMode makes a refused key fail at once instead of
# waiting for a prompt under cron.
_prod_ssh() {
  if [[ -n "$KEY_FILE" ]]; then
    ssh -i "$KEY_FILE" -o IdentitiesOnly=yes -o BatchMode=yes "${SSH_OPTS[@]}" "$RUSER@$HOST" "$@"
  else
    sshpass -f "$PW_FILE" ssh "${SSH_OPTS[@]}" "$RUSER@$HOST" "$@"
  fi
}

# Runs one command string on production; stdin passes through (the GHCR token, tar streams). With
# PROD_LXD_CONTAINER set, SSH lands on the container host and the command runs inside the container
# through `lxc exec` / `incus exec` (same options): non-interactive so binary tar streams pass byte
# for byte and the exit status propagates, and the command is %q-quoted so the host shell hands the
# container exactly the one string every call site already passes.
rsh() {
  if [[ -n "$LXD_CT" ]]; then
    _prod_ssh "$CT_CLI exec $LXD_CT --mode=non-interactive -- bash -c $(printf '%q' "$*")"
  else
    _prod_ssh "$@"
  fi
}
