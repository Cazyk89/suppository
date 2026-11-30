#!/bin/bash
# Builds macscan-<version>.pkg, a standard macOS installer package.
# Must run on macOS (uses Apple's pkgbuild/productbuild).
#
# Installs:
#   /usr/local/lib/macscan/macscan.py
#   /usr/local/lib/macscan/signatures/hashes.txt
#   /usr/local/lib/macscan/uninstall.sh
#   /usr/local/bin/macscan            (launcher)
#
# Optional signing: set SIGN_IDENTITY="Developer ID Installer: Name (TEAMID)".
set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
SRC="$(dirname "$HERE")"
VERSION="$(sed -n 's/^VERSION = "\(.*\)"/\1/p' "$SRC/macscan.py")"
OUT="${OUT_DIR:-$SRC/dist}"
WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT

ROOT="$WORK/root"
mkdir -p "$ROOT/usr/local/lib/macscan/signatures" "$ROOT/usr/local/bin" "$OUT"

install -m 755 "$SRC/macscan.py" "$ROOT/usr/local/lib/macscan/macscan.py"
install -m 644 "$SRC/signatures/hashes.txt" "$ROOT/usr/local/lib/macscan/signatures/hashes.txt"
install -m 755 "$HERE/uninstall.sh" "$ROOT/usr/local/lib/macscan/uninstall.sh"
install -m 755 "$HERE/macscan-launcher.sh" "$ROOT/usr/local/bin/macscan"

# Don't ship Finder metadata or extended attributes.
find "$ROOT" -name .DS_Store -delete
xattr -rc "$ROOT" 2>/dev/null || true

pkgbuild \
  --root "$ROOT" \
  --identifier local.macscan \
  --version "$VERSION" \
  --install-location / \
  --scripts "$HERE/scripts" \
  --ownership recommended \
  "$WORK/macscan-component.pkg"

sed "s/@VERSION@/$VERSION/g" "$HERE/distribution.xml" > "$WORK/distribution.xml"

SIGN_ARGS=()
if [ -n "${SIGN_IDENTITY:-}" ]; then
  SIGN_ARGS=(--sign "$SIGN_IDENTITY")
fi

productbuild \
  --distribution "$WORK/distribution.xml" \
  --resources "$HERE/resources" \
  --package-path "$WORK" \
  ${SIGN_ARGS[@]+"${SIGN_ARGS[@]}"} \
  "$OUT/macscan-$VERSION.pkg"

echo "Built $OUT/macscan-$VERSION.pkg"
