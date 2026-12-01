#!/bin/sh
# Install: root:root 0755 at /opt/flop-cli/run-session.sh. Runs as flopcli via sudoers:
#   flop ALL=(flopcli) NOPASSWD: /opt/flop-cli/run-session.sh
# Usage: run-session.sh <offer-indexer-url> <flop session run options...>
# Network, keystore and --json are fixed here; callers cannot change them.
set -eu
[ "$(id -un)" = flopcli ] || { echo '{"ok":false,"code":"WRONG_USER"}'; exit 2; }
INDEXER="$1"; shift
case "$INDEXER" in https://*) ;; *) echo '{"ok":false,"code":"BAD_INDEXER"}'; exit 2 ;; esac
cd /opt/flop-cli
FLOP_KEY_PASSWORD="$(cat /opt/flop-cli/.ks-pass)" FLOP_INDEXER_URL="$INDEXER" \
  exec /opt/flop-cli/app/node_modules/.bin/flop --network testnet \
    --keystore /opt/flop-cli/scout-testnet.json --password-env FLOP_KEY_PASSWORD \
    session run "$@" --json
