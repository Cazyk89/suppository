#!/bin/sh
# Launcher installed as /usr/local/bin/macscan.
PY=""
for c in /usr/bin/python3 /opt/homebrew/bin/python3 /usr/local/bin/python3; do
  if [ -x "$c" ]; then PY="$c"; break; fi
done
if [ -z "$PY" ]; then
  echo "macscan needs python3. Install Apple's Command Line Tools with: xcode-select --install" >&2
  exit 127
fi
exec "$PY" /usr/local/lib/macscan/macscan.py "$@"
