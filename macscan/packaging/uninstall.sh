#!/bin/sh
# Removes macscan. Run with: sudo /usr/local/lib/macscan/uninstall.sh
# Your quarantine and settings in ~/.macscan are kept; delete that folder yourself if you want.
if [ "$(id -u)" -ne 0 ]; then
  echo "Please run with sudo: sudo $0" >&2
  exit 1
fi
rm -f /usr/local/bin/macscan
rm -rf /usr/local/lib/macscan
pkgutil --forget local.macscan >/dev/null 2>&1 || true
echo "macscan removed. Quarantined files (if any) are still in ~/.macscan/quarantine."
