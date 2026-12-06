#!/usr/bin/env bash
# Build the x86_64 desktop preview against the installed GNOME 51 runtime.
set -euo pipefail
root="$(cd "$(dirname "$0")/.." && pwd)"
output="$(realpath -m "${1:?Supply a new .flatpak output path}")"
test ! -e "$output"
work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT
app=local.poe2.Multitool
runtime=org.gnome.Platform
flatpak build-init --arch=x86_64 "$work/build" "$app" "$runtime" "$runtime" 51
files="$work/build/files"
python3 "$root/packaging/release.py" "$files/lib/openexile"
python3 -m pip install --disable-pip-version-check --only-binary=:all: --no-compile --no-deps --require-hashes \
  --python-version 3.14 --platform manylinux_2_28_x86_64 --platform manylinux_2_27_x86_64 \
  --abi cp314 --target "$files/lib/python-wheels" -r "$root/packaging/flatpak-wheels.txt"
mkdir -p "$files/bin" "$files/share/applications" "$files/share/icons/hicolor/scalable/apps"
cat > "$files/bin/openexile" <<'LAUNCH'
#!/bin/sh
export PYTHONPATH=/app/lib/python-wheels
exec python3 /app/lib/openexile/multitool.py "$@"
LAUNCH
chmod +x "$files/bin/openexile"
sed 's|^Exec="@PYTHON@" .*|Exec=openexile|' "$root/packaging/$app.desktop" > "$files/share/applications/$app.desktop"
cp "$root/packaging/$app.svg" "$files/share/icons/hicolor/scalable/apps/"
flatpak build-finish --command=openexile --share=ipc --share=network --socket=wayland --socket=fallback-x11 "$work/build"
flatpak build-export "$work/repo" "$work/build"
flatpak build-bundle --runtime-repo=https://flathub.org/repo/flathub.flatpakrepo "$work/repo" "$output" "$app"
