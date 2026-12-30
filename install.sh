#!/bin/sh
# Installs or manages the proxy for the current user. No sudo. See: sh install.sh --help
if ! command -v python3 >/dev/null 2>&1; then
    echo "python3 was not found. RHEL 9 includes it as /usr/bin/python3." >&2
    exit 1
fi
exec python3 "$(dirname "$0")/install.py" "$@"
