#!/bin/sh
# Install: root:root 0755 at /opt/flop-cli/run-session.sh. Runs as flopcli via sudoers:
#   flop ALL=(flopcli) NOPASSWD: /opt/flop-cli/run-session.sh, /opt/flop-cli/run-refund.sh
# Usage: run-session.sh <offer-indexer-url> <direct-run options...>
# Network and keystore are fixed inside /opt/flop-cli/direct-run.mjs; callers cannot change them.
set -eu
[ "$(id -un)" = flopcli ] || { echo '{"ok":false,"code":"WRONG_USER"}'; exit 2; }
INDEXER="$1"; shift
case "$INDEXER" in https://*) ;; *) echo '{"ok":false,"code":"BAD_INDEXER"}'; exit 2 ;; esac
cd /opt/flop-cli
exec node /opt/flop-cli/direct-run.mjs --indexer "$INDEXER" "$@"
