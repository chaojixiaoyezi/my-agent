#!/bin/sh
set -eu
exec "${PYTHON:-python3}" -I -B "$(dirname "$0")/measure.py" "$@"
