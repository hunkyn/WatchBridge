#!/bin/sh
set -eu
umask 077

mkdir -p "${WATCHBRIDGE_DATA_DIR:-/data}" "${WATCHBRIDGE_PROFILE_DIR:-/profile}" /tmp/watchbridge /tmp/.X11-unix

REMOTE_CONF=/tmp/watchbridge/remote.conf
if [ "${WATCHBRIDGE_REMOTE_VIEW:-0}" = "1" ]; then
    export DISPLAY="${DISPLAY:-:99}"
    cp /app/deploy/supervisor-remote.conf "$REMOTE_CONF"
else
    unset DISPLAY
    : > "$REMOTE_CONF"
fi

exec supervisord -n -c /app/deploy/supervisord.conf
