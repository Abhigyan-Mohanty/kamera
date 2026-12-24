#!/usr/bin/env bash
# Installs Kamera for the current user: a private venv, a `kamera` command
# and an app-menu entry. Re-run any time to update. Use --uninstall to remove.
set -euo pipefail
APP_DIR="${XDG_DATA_HOME:-$HOME/.local/share}/kamera"
BIN="$HOME/.local/bin/kamera"
DESKTOP="${XDG_DATA_HOME:-$HOME/.local/share}/applications/kamera.desktop"
ICON="${XDG_DATA_HOME:-$HOME/.local/share}/icons/hicolor/scalable/apps/kamera.svg"
SRC="$(cd "$(dirname "$0")" && pwd)"

if [[ "${1:-}" == "--uninstall" ]]; then
  rm -rf "$APP_DIR" "$BIN" "$DESKTOP" "$ICON"
  echo "Kamera removed (your photos and videos were left alone)."
  exit 0
fi

# The pixel work is a small Rust library. Without a Rust toolchain Kamera still runs, on numpy.
CARGO="${CARGO:-$HOME/.cargo/bin/cargo}"
[[ -x "$CARGO" ]] || CARGO="$(command -v cargo || true)"
LIB="$SRC/kamera/libkamera_core.so"
if [[ -n "$CARGO" ]] && (cd "$SRC/native" && "$CARGO" build --release --locked); then
  # Replace the file rather than write into it: a running Kamera may have it mapped.
  cp "$SRC/native/target/release/libkamera_core.so" "$LIB.new" && mv -f "$LIB.new" "$LIB"
elif [[ -f "$LIB" ]]; then
  echo "  ⚠ Could not build the Rust library; using the one built earlier."
else
  echo "  ⚠ Could not build the Rust library (get Rust from https://rustup.rs); filters will use numpy, which is slower."
fi

echo "→ Creating environment in $APP_DIR"
mkdir -p "$APP_DIR" "$(dirname "$BIN")" "$(dirname "$DESKTOP")" "$(dirname "$ICON")"
if command -v uv >/dev/null 2>&1; then
  uv venv -q --allow-existing "$APP_DIR/venv"
  uv pip install -q --reinstall-package kamera --refresh-package kamera --python "$APP_DIR/venv/bin/python" "$SRC"
else
  python3 -m venv "$APP_DIR/venv"
  "$APP_DIR/venv/bin/pip" install -q --upgrade pip
  "$APP_DIR/venv/bin/pip" install -q "$SRC"
fi

# Qt's X11 plugin needs libxcb-cursor0, which many distros don't ship by default.
# If it's missing, fetch just that library into Kamera's own folder (no sudo).
if ! ldconfig -p 2>/dev/null | grep -q "libxcb-cursor.so.0"; then
  echo "→ libxcb-cursor0 is missing (Qt needs it on X11)"
  fetched=0
  if command -v apt-get >/dev/null 2>&1 && command -v dpkg-deb >/dev/null 2>&1; then
    tmp="$(mktemp -d)"
    if (cd "$tmp" && apt-get download -q libxcb-cursor0 >/dev/null 2>&1); then
      dpkg-deb -x "$tmp"/libxcb-cursor0_*.deb "$tmp/x"
      mkdir -p "$APP_DIR/lib"
      cp -a "$tmp"/x/usr/lib/*/libxcb-cursor.so.0* "$APP_DIR/lib/" && fetched=1
    fi
    rm -rf "$tmp"
  fi
  if [[ $fetched == 1 ]]; then
    echo "  fetched it into $APP_DIR/lib"
  else
    echo "  ⚠ Please install it with your package manager, e.g.:"
    echo "      sudo apt install libxcb-cursor0     # Debian/Ubuntu"
    echo "      sudo dnf install xcb-util-cursor    # Fedora"
    echo "      sudo pacman -S xcb-util-cursor      # Arch"
  fi
fi

cat > "$BIN" <<SH
#!/usr/bin/env bash
[ -d "$APP_DIR/lib" ] && export LD_LIBRARY_PATH="$APP_DIR/lib\${LD_LIBRARY_PATH:+:\$LD_LIBRARY_PATH}"
exec "$APP_DIR/venv/bin/python" -m kamera "\$@"
SH
chmod +x "$BIN"
cp "$SRC/kamera/icon.svg" "$ICON"

cat > "$DESKTOP" <<DESK
[Desktop Entry]
Type=Application
Name=Kamera
GenericName=Webcam
Comment=Take photos and videos with your webcam
Exec=$BIN
Icon=kamera
Terminal=false
Categories=AudioVideo;Video;Recorder;Graphics;Photography;
Keywords=camera;webcam;photo;video;selfie;record;
StartupWMClass=kamera
DESK
command -v update-desktop-database >/dev/null && update-desktop-database -q "$(dirname "$DESKTOP")" || true
echo "✓ Installed. Launch “Kamera” from your app menu or run: kamera"
