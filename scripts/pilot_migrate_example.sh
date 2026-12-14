#!/bin/sh
# Copy-only example; inspect the source and destination before running.
set -eu
[ "$#" -eq 2 ] || { echo "usage: $0 SOURCE DESTINATION" >&2; exit 2; }
[ -d "$1" ] || exit 2
[ ! -e "$2" ] || { echo "destination exists" >&2; exit 2; }
mkdir -p "$2"
cp -R "$1"/. "$2"/
echo "Copy completed. Verify contents independently; source was not removed."
