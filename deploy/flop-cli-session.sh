#!/bin/sh
# Install: root:root 0755 at /opt/flop-cli/run-session.sh. Runs as flopcli via sudoers:
#   flop ALL=(flopcli) NOPASSWD: /opt/flop-cli/run-session.sh
# Usage: run-session.sh <offer-indexer-url> <flop session run options...>
# Network, keystore and --json are fixed here; callers cannot change them.
# If --endpoint points to https://chat.flop.network/api/miner-session/<MINER>,
# rewrites --endpoint to https://chat.flop.network and activates relay-hook.mjs
# so channel-key signature paths stay canonical (/session/*).
set -eu
[ "$(id -un)" = flopcli ] || { echo '{"ok":false,"code":"WRONG_USER"}'; exit 2; }
INDEXER="$1"; shift
case "$INDEXER" in https://*) ;; *) echo '{"ok":false,"code":"BAD_INDEXER"}'; exit 2 ;; esac
cd /opt/flop-cli

RELAY_ORIGIN=""
RELAY_MINER=""
set -- "$@" --sentinel--
while [ "$1" != "--sentinel--" ]; do
  arg="$1"; shift
  if [ "$arg" = "--endpoint" ] && [ "$1" != "--sentinel--" ]; then
    ep="$1"; shift
    case "$ep" in
      https://chat.flop.network/api/miner-session/*)
        RELAY_ORIGIN="https://chat.flop.network"
        RELAY_MINER="${ep#https://chat.flop.network/api/miner-session/}"
        RELAY_MINER="${RELAY_MINER%%/}"
        set -- "$@" --endpoint "https://chat.flop.network"
        ;;
      *)
        set -- "$@" --endpoint "$ep"
        ;;
    esac
  else
    set -- "$@" "$arg"
  fi
done
shift # drop --sentinel--

if [ -n "$RELAY_ORIGIN" ] && [ -n "$RELAY_MINER" ]; then
  export FLOP_MINER_RELAY_ORIGIN="$RELAY_ORIGIN"
  export FLOP_MINER_RELAY_MINER="$RELAY_MINER"
  export NODE_OPTIONS="${NODE_OPTIONS:-} --import /opt/flop-cli/relay-hook.mjs"
fi

FLOP_KEY_PASSWORD="$(cat /opt/flop-cli/.ks-pass)" FLOP_INDEXER_URL="$INDEXER" \
  exec /opt/flop-cli/app/node_modules/.bin/flop --network testnet \
    --keystore /opt/flop-cli/scout-testnet.json --password-env FLOP_KEY_PASSWORD \
    session run "$@" --json
