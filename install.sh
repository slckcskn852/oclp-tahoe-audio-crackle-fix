#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
APP_SUPPORT_DIR="${HOME}/Library/Application Support/AudioGuard"
LAUNCH_AGENTS_DIR="${HOME}/Library/LaunchAgents"
LOG_DIR="${HOME}/Library/Logs"
PLIST_PATH="${LAUNCH_AGENTS_DIR}/com.local.audio-guard.plist"
HELPER_DEST="${APP_SUPPORT_DIR}/audio_guard.py"
LABEL="com.local.audio-guard"
UID_NUM="$(id -u)"

if [[ ! -x /usr/bin/python3 ]]; then
    echo "Error: /usr/bin/python3 not found. Install Apple Command Line Tools first (xcode-select --install)." >&2
    exit 1
fi

mkdir -p "${APP_SUPPORT_DIR}" "${LAUNCH_AGENTS_DIR}" "${LOG_DIR}"

cp "${SCRIPT_DIR}/audio_guard.py" "${HELPER_DEST}"
chmod +x "${HELPER_DEST}"

sed "s|__HOME__|${HOME}|g" "${SCRIPT_DIR}/com.local.audio-guard.plist.template" > "${PLIST_PATH}"
plutil -lint "${PLIST_PATH}" >/dev/null

launchctl bootout "gui/${UID_NUM}/${LABEL}" 2>/dev/null || true
launchctl bootstrap "gui/${UID_NUM}" "${PLIST_PATH}"

echo "Installed and started ${LABEL}."
echo "  Helper:      ${HELPER_DEST}"
echo "  LaunchAgent: ${PLIST_PATH}"
echo "  Log:         ${LOG_DIR}/audio-guard.log"
