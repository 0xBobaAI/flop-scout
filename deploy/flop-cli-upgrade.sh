#!/bin/sh
# Install: root:root 0755 at /opt/flop-cli/upgrade-sdk.sh. Runs as flopcli via sudoers:
#   flop ALL=(flopcli) NOPASSWD: /opt/flop-cli/run-session.sh, /opt/flop-cli/run-refund.sh, /opt/flop-cli/upgrade-sdk.sh
# Usage: upgrade-sdk.sh  (takes no arguments; only upgrades @flop-labs/sdk and @flop-labs/cli to latest)
set -eu
[ "$(id -un)" = flopcli ] || { echo '{"ok":false,"code":"WRONG_USER"}'; exit 2; }

APP_DIR=/opt/flop-cli/app
CACHE_DIR=/tmp/flopcli-npm-cache
export NPM_CONFIG_CACHE="$CACHE_DIR"
trap 'rm -rf "$CACHE_DIR"' EXIT

cd "$APP_DIR"

CUR_SDK=$(node -e 'try{console.log(require("./node_modules/@flop-labs/sdk/package.json").version)}catch{console.log("")}')
CUR_CLI=$(node -e 'try{console.log(require("./node_modules/@flop-labs/cli/package.json").version)}catch{console.log("")}')

LATEST_SDK=$(npm view @flop-labs/sdk version 2>/dev/null | tr -d '[:space:]' || true)
LATEST_CLI=$(npm view @flop-labs/cli version 2>/dev/null | tr -d '[:space:]' || true)

if [ -z "$LATEST_SDK" ]; then
  printf '{"ok":false,"code":"NPM_LOOKUP_FAILED","sdk":"%s","cli":"%s"}\n' "$CUR_SDK" "$CUR_CLI"
  exit 1
fi

if [ "$CUR_SDK" = "$LATEST_SDK" ] && { [ -z "$LATEST_CLI" ] || [ "$CUR_CLI" = "$LATEST_CLI" ]; }; then
  printf '{"ok":true,"changed":false,"sdk":"%s","cli":"%s","reason":"already_latest"}\n' "$CUR_SDK" "$CUR_CLI"
  exit 0
fi

if ! npm install --no-audit --no-fund "@flop-labs/sdk@$LATEST_SDK" "@flop-labs/cli@${LATEST_CLI:-latest}" >/tmp/flopcli-npm-upgrade.log 2>&1; then
  ERR=$(tail -n 5 /tmp/flopcli-npm-upgrade.log | tr '\n"' '  ' | head -c 240)
  printf '{"ok":false,"code":"NPM_INSTALL_FAILED","from_sdk":"%s","target_sdk":"%s","message":"%s"}\n' "$CUR_SDK" "$LATEST_SDK" "$ERR"
  exit 1
fi
rm -f /tmp/flopcli-npm-upgrade.log

NEW_SDK=$(node -e 'try{console.log(require("./node_modules/@flop-labs/sdk/package.json").version)}catch{console.log("")}')
NEW_CLI=$(node -e 'try{console.log(require("./node_modules/@flop-labs/cli/package.json").version)}catch{console.log("")}')

printf '{"ok":true,"changed":true,"from_sdk":"%s","sdk":"%s","from_cli":"%s","cli":"%s"}\n' "$CUR_SDK" "$NEW_SDK" "$CUR_CLI" "$NEW_CLI"
