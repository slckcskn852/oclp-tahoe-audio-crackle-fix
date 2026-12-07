#!/usr/bin/env bash
set -euo pipefail

UID_NUM="$(id -u)"
LABEL="com.local.audio-guard"

launchctl bootout "gui/${UID_NUM}/${LABEL}" 2>/dev/null || true
rm -f "${HOME}/Library/LaunchAgents/${LABEL}.plist"
rm -f "${HOME}/Library/Logs/audio-guard.log"
rm -f "${HOME}/Library/Logs/audio-guard.log.1"
rm -rf "${HOME}/Library/Application Support/AudioGuard"

echo "Uninstalled ${LABEL} and removed its files."
