#!/bin/sh
# Install: root:root 0755 at /opt/flop-cli/run-refund.sh. Runs as flopcli via sudoers:
#   flop ALL=(flopcli) NOPASSWD: /opt/flop-cli/run-session.sh, /opt/flop-cli/run-refund.sh
# Usage: run-refund.sh <0x-channel-id> [<0x-channel-id> ...]
set -eu
[ "$(id -un)" = flopcli ] || { echo '{"ok":false,"code":"WRONG_USER"}'; exit 2; }
for arg in "$@"; do
  case "$arg" in
    0x[0-9a-fA-F]*) [ "${#arg}" -eq 66 ] || { echo '{"ok":false,"code":"BAD_CHANNEL_ID"}'; exit 2; } ;;
    *) echo '{"ok":false,"code":"BAD_CHANNEL_ID"}'; exit 2 ;;
  esac
done
cd /opt/flop-cli
exec node /opt/flop-cli/refund-expired.mjs "$@"
