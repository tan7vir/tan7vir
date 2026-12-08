#!/bin/bash
# Copy usage/ to ~/Library/Application Support/tan7vir-usage/app and install the LaunchAgent.
# It runs `export.py --machine mac --loc` every day at 05:30 (the Mac clock is Asia/Dhaka).
# Use --kickstart to run it once now.
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
SUPPORT="${HOME}/Library/Application Support/tan7vir-usage"
APP="${SUPPORT}/app"
LOG="${HOME}/Library/Logs/tan7vir-usage.log"
LABEL="com.tan7vir.usage"
PLIST="${HOME}/Library/LaunchAgents/${LABEL}.plist"

mkdir -p "${APP}" "${HOME}/Library/LaunchAgents" "${HOME}/Library/Logs"
rm -rf "${APP}"
mkdir -p "${APP}"
(cd "${HERE}" && tar --exclude='__pycache__' --exclude='tests' --exclude='mac' --exclude='windows' -cf - .) | (cd "${APP}" && tar -xf -)

sed -e "s|__APP__|${APP}|g" -e "s|__LOG__|${LOG}|g" "${HERE}/mac/com.tan7vir.usage.plist.template" > "${PLIST}"
plutil -lint "${PLIST}" >/dev/null

DOMAIN="gui/$(id -u)"
launchctl bootout "${DOMAIN}/${LABEL}" 2>/dev/null || true
launchctl bootstrap "${DOMAIN}" "${PLIST}"
echo "Installed ${LABEL}: every day at 05:30. Log: ${LOG}"

if [ "${1:-}" = "--kickstart" ]; then
  launchctl kickstart -k "${DOMAIN}/${LABEL}"
  echo "Started one run now."
fi
